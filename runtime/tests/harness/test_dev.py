# SPDX-License-Identifier: Apache-2.0
"""The dev-only helpers of `ach-agent run` on an Agent CR, on a really assembled control."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.config.canonical import compute_config_version
from ach_runtime.config.schema import parse_config
from ach_runtime.execution.wire import RunStatus
from ach_runtime.harness.admission import AdmissionTicket
from ach_runtime.harness.control import assemble
from ach_runtime.harness.dev import DevRuns, ShownDelivery, dev_app, force_one_session
from ach_runtime.manifest import TUI_CHANNEL, TUI_SESSION, TUI_WORKSPACE

FIXTURES = Path(__file__).parents[1] / "config" / "fixtures"
ENV = {"ACH_SANDBOX_KEY": "harness-key", "ACH_SECRET_HOOK": "hook-secret-1", "ACH_AGENT_MODEL_H0": "model-secret-1",
       "ACH_AGENT_MCP_SERPER_H0": "serper-secret-1"}
DELIVERY_URL = "https://receiver.example/results"


async def _control():
    wire = json.loads((FIXTURES / "standalone-runtime.json").read_text(encoding="utf-8"))
    wire["workspace"]["persistence"] = {"type": "none"}
    wire["artifacts"]["enabled"] = False
    wire["channels"] = [
        {"name": "hook", "type": "webhook", "source": "generic", "prompt": "go {{ payload | json }}",
         "routing": {"workspaceKey": "w:{{ payload.id }}", "sessionKey": "s:{{ payload.id }}"},
         "webhook": {"auth": {"type": "header_token", "env": "ACH_SECRET_HOOK", "header": "x-t"}},
         "delivery": {"url": DELIVERY_URL}},
        {"name": "morning", "type": "cron", "cron": {"schedule": "0 8 * * *"}},
        {"name": "jobs", "type": "queue", "queue": {"type": "redis", "key": "ach:jobs"},
         "routing": {"sessionKey": "main"}},
        {"name": TUI_CHANNEL, "type": "webhook", "source": "generic",
         "routing": {"workspaceKey": TUI_WORKSPACE, "sessionKey": TUI_SESSION},
         "webhook": {"auth": {"type": "header_token", "env": "ACH_SECRET_HOOK", "header": "x-t"}}},
    ]
    wire["configVersion"] = compute_config_version(wire)
    return await assemble(parse_config(wire), environ=ENV, memory_off=True)


def _fake_admit(control, seen: list[RoutedEvent]) -> None:
    """Admission's own `admit` would start a sandbox: stand in with a ticket nobody runs."""
    def admit(routed, *, rate_limited=True):
        seen.append(routed)
        loop = asyncio.get_running_loop()
        return AdmissionTicket(
            f"inv-{len(seen)}", "ach", "uid", "w" * 64, "session-ref", routed,
            datetime.now(UTC) + timedelta(seconds=30), loop.create_future(), loop.create_future(),
        )
    control.admission.admit = admit


def _status(ticket: AdmissionTicket, state: str, text: str | None = None) -> RunStatus:
    return RunStatus(
        invocationId=ticket.invocation_id, channel=ticket.routed_event.channel, workspaceRef=ticket.workspace_ref,
        sessionRef=ticket.session_ref, runId="run-1", configVersion="b" * 64, deadlineAt=ticket.deadline_at,
        state=state, result={"text": text} if text is not None else None,
    )


def _event(channel: str, payload: dict | None = None) -> RoutedEvent:
    event = Event(event_id=f"{channel}:1", channel=channel, type="webhook", source="generic", payload=payload or {})
    return RoutedEvent(event=event, workspace_key=f"w-{channel}", session_key=f"s-{channel}")


async def test_force_one_session_forces_the_keys_and_records_the_rendered_ones() -> None:
    control = await _control()
    try:
        seen: list[RoutedEvent] = []
        _fake_admit(control, seen)
        runs = DevRuns()
        force_one_session(control, runs)
        ticket = control.admission.admit(_event("hook"))
        assert (seen[0].workspace_key, seen[0].session_key) == (TUI_WORKSPACE, TUI_SESSION)
        run = runs[ticket.invocation_id]
        assert (run["channel"], run["workspaceKey"], run["sessionKey"]) == ("hook", "w-hook", "s-hook")
        assert run["state"] == "running"
        ticket.completed.set_result(_status(ticket, "completed", "done"))
        await asyncio.sleep(0)  # done callbacks run on the next loop turn
        assert (run["state"], run["text"], run["error"]) == ("completed", "done", None)
        # the TUI's own events pass through untouched and unrecorded
        control.admission.admit(_event(TUI_CHANNEL))
        assert (seen[1].workspace_key, seen[1].session_key) == ("w-tui", "s-tui")
        assert len(runs) == 1
    finally:
        await control.close()


async def test_shown_delivery_records_the_body_and_sends_nothing() -> None:
    control = await _control()
    try:
        seen: list[RoutedEvent] = []
        _fake_admit(control, seen)
        runs = DevRuns()
        force_one_session(control, runs)
        ticket = control.admission.admit(_event("hook"))
        shown = ShownDelivery({"hook": (DELIVERY_URL, {})}, runs)
        shown.send("hook", ticket.invocation_id, _status(ticket, "completed", "done"), None)
        await shown.close()
        assert runs[ticket.invocation_id]["delivery"] == {"url": DELIVERY_URL, "body": {
            "invocation_id": ticket.invocation_id, "channel": "hook", "state": "completed",
            "text": "done", "error": None}}
    finally:
        await control.close()


async def test_dev_app_fires_cron_and_queue_and_lists_runs() -> None:
    control = await _control()
    try:
        seen: list[RoutedEvent] = []
        _fake_admit(control, seen)
        runs = DevRuns()
        force_one_session(control, runs)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dev_app(control, runs)),
                                     base_url="http://dev") as client:
            cron = await client.post("/cron/morning")
            assert cron.status_code == 202
            queue = await client.post("/queue/jobs", json={"a": "1"})
            assert queue.status_code == 202
            assert [r.json()["invocation_id"] for r in (cron, queue)] == ["inv-1", "inv-2"]
            assert seen[1].event.payload == {"a": "1"} and seen[0].event.type == "cron"
            listed = (await client.get("/runs")).json()
            assert [r["channel"] for r in listed] == ["jobs", "morning"]
            assert (await client.get("/runs/inv-1")).json()["workspaceKey"] == "cron:morning"
            assert (await client.post("/queue/jobs", json=["x"])).status_code == 400
            assert (await client.post("/queue/jobs", content=b"nope")).status_code == 400
            assert (await client.post("/cron/nope")).status_code == 404
            assert (await client.post("/queue/morning", json={})).status_code == 404
            assert (await client.get("/runs/unknown")).status_code == 404
    finally:
        await control.close()


async def test_dev_app_answers_422_for_a_routing_error() -> None:
    control = await _control()
    try:
        runs = DevRuns()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dev_app(control, runs)),
                                     base_url="http://dev") as client:
            control.config.channels[2].routing.session_key = "{{ payload.missing }}"
            assert (await client.post("/queue/jobs", json={})).status_code == 422
    finally:
        await control.close()
