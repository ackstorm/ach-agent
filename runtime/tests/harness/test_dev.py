# SPDX-License-Identifier: Apache-2.0
"""The dev-only helpers of `ach-agent run` on an Agent CR, on a really assembled control."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.config.canonical import compute_config_version
from ach_runtime.config.schema import parse_config
from ach_runtime.execution.wire import RunStatus
from ach_runtime.harness.admission import (
    AdmissionClosedError,
    AdmissionQueueFullError,
    AdmissionRateLimitedError,
    AdmissionTicket,
)
from ach_runtime.harness.control import assemble
from ach_runtime.harness.dev import DevLog, DevRuns, ShownDelivery, _auth, dev_app, force_one_session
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
            cron = await client.post("/cron/morning", json={})
            assert cron.status_code == 202
            queue = await client.post("/queue/jobs", json={"a": "1"})
            assert queue.status_code == 202
            assert [r.json()["invocation_id"] for r in (cron, queue)] == ["inv-1", "inv-2"]
            assert seen[1].event.payload == {"a": "1"} and seen[0].event.type == "cron"
            listed = (await client.get("/runs")).json()
            assert [r["channel"] for r in listed] == ["jobs", "morning"]
            assert (await client.get("/runs/inv-1")).json()["workspaceKey"] == "cron:morning"
            assert (await client.post("/queue/jobs", json=["x"])).status_code == 400
            assert (await client.post("/queue/jobs", content=b"nope", headers={"content-type": "application/json"})).status_code == 400
            assert (await client.post("/cron/nope", json={})).status_code == 404
            assert (await client.post("/queue/morning", json={})).status_code == 404
            assert (await client.get("/runs/unknown")).status_code == 404
            # M6: a simple cross-site request (no JSON content type) is refused
            assert (await client.post("/cron/morning")).status_code == 415
            assert (await client.post("/queue/jobs", content=b"{}", headers={"content-type": "text/plain"})).status_code == 415
            assert (await client.post("/ingress/x", content=b"{}", headers={"content-type": "text/plain"})).status_code == 415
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


async def test_dev_app_answers_429_and_503_for_admission_errors() -> None:
    control = await _control()
    try:
        runs = DevRuns()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dev_app(control, runs)),
                                     base_url="http://dev") as client:
            for exc, status in ((AdmissionRateLimitedError("slow down"), 429), (AdmissionQueueFullError("full"), 503),
                                (AdmissionClosedError("closed"), 503)):
                async def accept(routed, exc=exc):
                    raise exc
                control.admission.accept = accept
                assert (await client.post("/queue/jobs", json={})).status_code == status
    finally:
        await control.close()


async def test_channels_show_a_generated_value_and_hide_a_supplied_one() -> None:
    control = await _control()
    try:
        runs = DevRuns()
        hook = {"name": "hook", "type": "webhook", "source": "generic", "authHeader": "x-t", "authScheme": "", "sign": False}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dev_app(control, runs)),
                                     base_url="http://dev") as client:
            supplied = (await client.get("/channels")).json()
        assert {"authValue": "", **hook} in supplied
        assert [c["name"] for c in supplied] == ["hook", "morning", "jobs"]  # the TUI's channel is not offered
        generated = {"ACH_SECRET_HOOK": "made-up-for-test"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dev_app(control, runs, generated=generated)),
                                     base_url="http://dev") as client:
            shown = (await client.get("/channels")).json()
        assert {"authValue": "made-up-for-test", **hook} in shown
    finally:
        await control.close()


def test_auth_scheme_is_returned_apart_from_the_value() -> None:
    from types import SimpleNamespace as NS

    chat = NS(type="openai", openai=NS(auth=NS(env="ACH_SECRET_CHAT")))
    assert _auth(chat, {}) == ("authorization", "Bearer", "", False)
    assert _auth(chat, {"ACH_SECRET_CHAT": "made-up-for-test"}) == ("authorization", "Bearer", "made-up-for-test", False)
    sig = NS(type="webhook", webhook=NS(auth=NS(type="hmac", env="ACH_SECRET_SIG", header=None)))
    assert _auth(sig, {"ACH_SECRET_SIG": "s"}) == ("x-hub-signature-256", "", "s", True)


async def test_ingress_forwards_method_body_and_headers_to_the_control() -> None:
    control = await _control()
    try:
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"ok": True})

        app = dev_app(control, DevRuns(), transport=httpx.MockTransport(answer))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dev") as client:
            sent = await client.post("/ingress/channels/hook/events?x=1", content=b'{"a":1}',
                                     headers={"x-t": "tok", "idempotency-key": "k1", "content-type": "application/json"})
        assert (sent.status_code, sent.json()) == (202, {"ok": True})
        got = seen[0]
        assert (got.method, got.url) == ("POST", httpx.URL("http://127.0.0.1:8080/channels/hook/events?x=1"))
        assert got.content == b'{"a":1}' and got.headers["x-t"] == "tok" and got.headers["idempotency-key"] == "k1"
    finally:
        await control.close()


async def test_the_page_is_served_only_with_ui() -> None:
    control = await _control()
    try:
        for ui, status in ((False, 404), (True, 200)):
            app = dev_app(control, DevRuns(), ui=ui)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dev") as client:
                page = await client.get("/")
            assert page.status_code == status
            if ui:
                assert page.headers["content-type"].startswith("text/html") and "<title>ach-agent dev page" in page.text
    finally:
        await control.close()


def _record(message: str, **extra) -> logging.LogRecord:
    record = logging.LogRecord("ach_runtime.x", logging.INFO, __file__, 1, message, (), None)
    record.__dict__.update(extra)
    return record


def test_devlog_keeps_run_records_copies_totals_and_caps_the_ring() -> None:
    runs = DevRuns()
    runs["inv-1"] = {"invocation_id": "inv-1", "state": "running"}
    handler = DevLog(runs)
    handler.handle(_record("run step", invocation_id="inv-1", duration_ms=5, usage_input=7))
    handler.handle(_record("something else", invocation_id="inv-1"))
    handler.handle(_record("run step", invocation_id="other", duration_ms=1))
    handler.handle(_record("invocation completed", invocation_id="inv-1", duration_ms=90, usage_input=7,
                           usage_output=2, usage_cache_read=3, usage_cost_usd=0.5))
    assert [e["message"] for e in handler.trace["inv-1"]] == ["run step", "invocation completed"]
    assert handler.trace["inv-1"][0]["usage_input"] == 7 and "time" in handler.trace["inv-1"][0]
    assert "other" in handler.trace
    assert runs["inv-1"]["duration_ms"] == 90 and runs["inv-1"]["usage_cache_read"] == 3
    assert runs["inv-1"]["usage_cost_usd"] == 0.5 and "usage_output" in runs["inv-1"]
    assert [n for n, _ in handler.lines] == [1, 2, 3, 4]
    for _ in range(2100):
        handler.handle(_record("noise"))
    assert len(handler.lines) == 2000 and handler.lines[-1][0] == 2104
    for _ in range(600):
        handler.handle(_record("run tool", invocation_id="inv-2", tool="t", outcome="success", duration_ms=1))
    assert len(handler.trace["inv-2"]) == 500


async def test_trace_logs_and_metrics_routes() -> None:
    control = await _control()
    try:
        runs = DevRuns()
        runs["inv-1"] = {"invocation_id": "inv-1"}
        runs["inv-2"] = {"invocation_id": "inv-2"}
        handler = DevLog(runs)
        for n in range(3):
            handler.handle(_record("run step", invocation_id="inv-1", duration_ms=n))
        app = dev_app(control, runs, devlog=handler)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dev") as client:
            assert len((await client.get("/runs/inv-1/trace")).json()) == 3
            assert (await client.get("/runs/inv-2/trace")).json() == []
            assert (await client.get("/runs/nope/trace")).status_code == 404
            assert [x["seq"] for x in (await client.get("/logs")).json()["lines"]] == [1, 2, 3]
            newer = (await client.get("/logs", params={"after": 1})).json()
            assert [x["seq"] for x in newer["lines"]] == [2, 3] and newer["next"] == 3
            assert (await client.get("/logs", params={"after": 3})).json() == {"lines": [], "next": 3}
            metrics = await client.get("/metrics")
            assert metrics.headers["content-type"].startswith("text/plain") and "ach_agent_" in metrics.text
    finally:
        await control.close()
