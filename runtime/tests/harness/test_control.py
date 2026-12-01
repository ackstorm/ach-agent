from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ach_runtime.config.canonical import compute_config_version
from ach_runtime.config.public import PublicConfig
from ach_runtime.config.schema import ScriptBlock, parse_config
from ach_runtime.execution.wire import RunStatus, StartRequest, Started
from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.channels.routing import route
from ach_runtime.harness.admission import AdmissionTicket, ScriptAdmissionTicket
from ach_runtime import __version__
from ach_runtime.harness.control import Control, _render_prompt, assemble
from ach_runtime.harness.delivery import Delivery
from ach_runtime.harness.tokens import FACADE_TOKEN_HEADER, facade_token, host_token
from ach_runtime.harness.workspaces import (
    ReleaseMismatch, WorkspaceAssemblyUnavailable, WorkspaceEndpoint, WorkspaceRef,
)
from fake_host import FakeHost


def _config(*, hooks: dict | None = None, persistence: bool = False, retry_lost_runs: bool = True):
    wire = json.loads((Path(__file__).parents[1] / "config/fixtures/pr-review-runtime.json").read_text())
    wire["workspace"]["persistence"] = {"type": "s3", "retentionDays": 90} if persistence else {"type": "none"}
    wire["artifacts"]["enabled"] = False
    channel = wire["channels"][0]
    channel["prompt"] = "Review {{ payload.title | default(\"untitled\") }} for {{ internal.agent.name }}"
    if not retry_lost_runs:
        channel["retryLostRuns"] = False
    channel.pop("hooks", None)
    if hooks:
        wire["hooks"].update(hooks)
    wire["configVersion"] = compute_config_version(wire)
    return parse_config(wire)


def _hook_config(run_start: dict, **channel):
    """The fixture Agent whose channel has `hooks.runStart = run_start`; `channel` overrides its fields."""
    wire = json.loads((Path(__file__).parents[1] / "config/fixtures/pr-review-runtime.json").read_text())
    wire["workspace"]["persistence"] = {"type": "none"}
    wire["artifacts"]["enabled"] = False
    configured = wire["channels"][0]
    configured.pop("handoff", None)
    configured["prompt"] = "Review {{ payload.title | default(\"untitled\") }}"
    configured["hooks"] = {"runStart": run_start}
    configured.update(channel)
    if "control" in run_start:
        wire["controlEnv"] = {"env": {"GREETING": "hello"},
                              "secretEnv": {"HOOK_TOKEN": {"env": "ACH_SECRET_HOOK_TOKEN"}}}
    wire["configVersion"] = compute_config_version(wire)
    return parse_config(wire)


def _a2a_config():
    wire = json.loads((Path(__file__).parents[1] / "config/fixtures/pr-review-runtime.json").read_text())
    wire["workspace"]["persistence"] = {"type": "none"}
    wire["artifacts"]["enabled"] = False
    wire["channels"] = [{
        "name": "a2a-review", "type": "a2a", "a2a": {"auth": {"env": "A2A_TOKEN"}},
    }]
    wire["configVersion"] = compute_config_version(wire)
    return parse_config(wire)


def _catalog_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/platform/hydrate":
        return httpx.Response(200, json={
            "environment": "engineering-prod",
            "runtime": {"models": [{"id": "gemini.gemini-flash-latest", "endpoint": "https://model.example/v1"}],
                        "mcpServers": [], "a2aAgents": []},
            "context": {"skills": [], "prompts": [], "artifacts": []},
        })
    if request.url.path == "/v2/model/info":
        return httpx.Response(200, json={"data": []})
    raise AssertionError(request.url)


def _publish(control, endpoint: WorkspaceEndpoint) -> None:
    """White-box: serve `endpoint` as the Workspace's published owner without an activation."""
    control.manager._active[endpoint.ref.workspace_ref] = endpoint


def _unpublish(control, workspace_ref: str) -> None:
    control.manager._active.pop(workspace_ref, None)


def _healthy(instance_id: str = "pod-1", **headers) -> httpx.Response:
    """What a unit of this release answers on /healthz."""
    return httpx.Response(
        200, headers={"X-ACH-Instance-Id": instance_id, **headers}, json={"status": "ok", "release": __version__}
    )


async def _start_host(control, unit_url: str = "http://mini") -> tuple[FakeHost, asyncio.Task]:
    """A host that starts every unit at `unit_url` (the test's mini transport answers there)."""
    async def start(name: str, launch: dict) -> str:
        return unit_url

    async def stop(name: str) -> None:
        return None

    host = FakeHost(control.source, host_token(control.key, control.config.agent.uid), start, stop)
    task = asyncio.create_task(host.run())
    async with asyncio.timeout(5):
        await control.manager.adopt()
    return host, task


async def _stop_host(host: FakeHost, task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await host.aclose()


async def test_prompt_renderer_preserves_legacy_filters_and_rejects_template_helpers() -> None:
    context = {"payload": {"items": ["a", "b"]}, "internal": {"agent": {"name": "reviewer"}}}
    assert _render_prompt(
        '{{ payload.items | json }} {{ payload.missing | default("none") }} {{ internal.agent.name }}', context
    ) == '["a", "b"] none reviewer'
    with pytest.raises(WorkspaceAssemblyUnavailable, match="unsupported prompt template"):
        _render_prompt("{{ payload.value | upper }}", context)


@pytest.mark.parametrize("source", ["opencode", "pi"])
def test_harness_completion_record_keeps_the_engine_usage_source(monkeypatch, source) -> None:
    import ach_runtime.observability as observability
    from ach_runtime.config.public import public_config
    from ach_runtime.execution.wire import RunStatus

    config = _config()
    control = Control.__new__(Control)
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control.config = config
    control.public = public_config(config, config.engine.env)
    records = []
    monkeypatch.setattr(observability, "record_run", records.append)
    status = RunStatus(
        invocationId="inv-opaque", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-opaque", configVersion=config.config_version,
        deadlineAt=datetime.now(timezone.utc), state="completed", result={"reporting": {
            "duration_ms": 12.0,
            "usage": {"source": source, "basis": "engine_estimate", "input": 1,
                      "output": 2, "reasoning": None, "cache_read": 0, "cache_write": 0,
                      "cost_usd": 0.25, "steps": 1},
        }},
    )
    control._record_run(status, status, status.run_id, None)
    assert records[0].usage.source == source


def test_harness_completion_record_carries_normal_and_recovered_correlation(monkeypatch) -> None:
    import ach_runtime.observability as observability
    from ach_runtime.config.public import public_config
    from ach_runtime.execution.wire import RunStatus

    config = _config()
    control = Control.__new__(Control)
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control.config = config
    control.public = public_config(config, config.engine.env)
    records = []
    monkeypatch.setattr(observability, "record_run", records.append)
    status = RunStatus(
        invocationId="inv-opaque", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-opaque", configVersion=config.config_version,
        deadlineAt=datetime.now(timezone.utc), state="completed", result={"reporting": {
            "duration_ms": 12.0,
            "usage": {"source": "opencode", "basis": "engine_estimate", "input": 0,
                      "output": 2, "reasoning": 1, "cache_read": 0, "cache_write": 0,
                      "cost_usd": 0.25, "steps": 1},
        }},
    )
    event = Event(event_id="evt-opaque", channel=status.channel, type="merge_request",
                  source="gitlab", actor="actor-opaque")
    control._record_run(status, status, status.run_id, event)
    control._record_run(status, status, None, None)
    normal, recovered = records
    assert normal.actor == "actor-opaque" and normal.event_id == "evt-opaque"
    assert recovered.actor is None and recovered.event_id is None
    assert normal.usage.to_dict()["cost_usd"] == 0.25


async def test_prepare_requires_real_configure_receipt_before_returning_start_request() -> None:
    seen: list[tuple[str, dict | None]] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        payload = json.loads(request.content) if request.content else None
        seen.append((request.url.path, payload))
        assert request.headers["authorization"].startswith("Bearer ")
        assert request.headers["x-ach-instance-id"] == "pod-1"
        if request.url.path == "/configure":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": payload["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"ready": True})
        raise AssertionError(f"unexpected mini request {request.url}")

    control = await assemble(
        _config(), environ={"ACH_SANDBOX_KEY": "utf8-secret", "ACH_SECRET_IDENTITY": "ek-value"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    routed = RoutedEvent(Event(event_id="delivery-1", channel="gitlab-mr-review", type="merge_request",
                               source="gitlab", payload={"title": "fix"}), "gitlab:project:1", "mr:4")
    ticket = AdmissionTicket(
        "inv-1", control.config.agent.namespace, control.config.agent.uid, "a" * 64, "b" * 64,
        routed, datetime.now(timezone.utc), asyncio.get_running_loop().create_future(),
        asyncio.get_running_loop().create_future(),
    )
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(control.config.agent.namespace, control.config.agent.uid, "a" * 64),
        "ach-workspace", "pod-1", "http://mini",
    )
    try:
        request = await control.prepare(ticket, endpoint)
        assert request.config_version == control.public.config_version
        assert request.prompt == (
            "Review fix for gitlab-reviewer\n\n## Memory\n\nUnavailable (no endpoint)."
        )
        assert request.memory_available is False
        assert "<output_format>" not in request.prompt
        assert [path for path, _ in seen] == ["/configure", "/readyz"]
        expected_token = facade_token(control.key, endpoint.name)
        assert seen[0][1]["catalog"]["providers"]["gemini"]["baseURL"] == (
            f"{control.public.infrastructure.facade_endpoint}/model"
        )
        catalog = seen[0][1]["catalog"]
        assert catalog["providers"]["gemini"]["headers"] == {FACADE_TOKEN_HEADER: expected_token}
        urls = [catalog["providers"]["gemini"]["baseURL"], *(e["url"] for e in catalog["mcp"].values())]
        assert not any(expected_token in url for url in urls)
    finally:
        await control.close()


@pytest.mark.parametrize("state", ["completed", "skipped"])
async def test_observe_run_returns_the_validated_terminal_status(state: str) -> None:
    config = _config()

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path in {"/readyz", "/runs"}:
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=[])
        raise AssertionError(f"unexpected mini request {request.url}")

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    deadline = datetime.now(timezone.utc) + timedelta(minutes=1)
    terminal = RunStatus(
        invocationId="observe-result", channel="gitlab-mr-review",
        workspaceRef="a" * 64, sessionRef="b" * 64, runId="run-1",
        configVersion=control.public.config_version, deadlineAt=deadline, state=state,
        result={"text": '{"action":"a2a_reply","text":"hello"}'},
    )
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
        "workspace", "pod-1", "http://mini",
    )
    _publish(control, endpoint)
    control.delivery.status = lambda *_args, **_kwargs: _return_status(terminal)
    try:
        assert await control._observe_run(endpoint, terminal) is terminal
    finally:
        await control.close()


def _observed_run(control, *, state: str = "running", invocation_id: str = "observe-run") -> RunStatus:
    return RunStatus(
        invocationId=invocation_id, channel="gitlab-mr-review",
        workspaceRef="a" * 64, sessionRef="b" * 64, runId="run-1",
        configVersion=control.public.config_version,
        deadlineAt=datetime.now(timezone.utc) + timedelta(minutes=1), state=state,
    )


async def test_t08_run_on_a_lost_instance_ends_unknown_and_is_never_started_again(monkeypatch) -> None:
    import ach_runtime.observability as observability
    from ach_runtime.harness.admission import WorkspaceOwnerLost

    config = _config()
    requests: list[str] = []

    def mini(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(503)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    records = []
    monkeypatch.setattr(observability, "record_run", records.append)
    running = _observed_run(control)
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
        "workspace", "pod-1", "http://mini",
    )
    # Recovery found the instance lost: whether or not the Workspace was published again,
    # loss of access is not evidence that the run failed.
    monkeypatch.setattr(control.manager, "is_lost", lambda instance_id: instance_id == endpoint.instance_id)
    try:
        with pytest.raises(WorkspaceOwnerLost, match="lost"):
            await asyncio.wait_for(control._observe_run(endpoint, running), timeout=2)
        assert [record.outcome for record in records] == ["unknown"]
        assert "/start" not in requests
    finally:
        await control.close()


async def test_a_replacement_instance_also_ends_the_run_unknown(monkeypatch) -> None:
    import ach_runtime.observability as observability
    from ach_runtime.harness.admission import WorkspaceOwnerLost

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    records = []
    monkeypatch.setattr(observability, "record_run", records.append)
    ref = WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64)
    old = WorkspaceEndpoint(ref, "workspace", "pod-1", "http://mini")
    _publish(control, WorkspaceEndpoint(ref, "workspace", "pod-2", "http://mini"))
    try:
        with pytest.raises(WorkspaceOwnerLost):
            await asyncio.wait_for(control._observe_run(old, _observed_run(control)), timeout=2)
        assert [record.outcome for record in records] == ["unknown"]
    finally:
        await control.close()


async def test_t09_terminal_status_from_the_instance_is_kept_when_it_is_lost_in_the_same_iteration(
    monkeypatch,
) -> None:
    import ach_runtime.observability as observability

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    records = []
    monkeypatch.setattr(observability, "record_run", records.append)
    terminal = _observed_run(control, state="completed")
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
        "workspace", "pod-1", "http://mini",
    )
    _publish(control, endpoint)
    lost: set[str] = set()
    monkeypatch.setattr(control.manager, "is_lost", lambda instance_id: instance_id in lost)

    async def status(_endpoint, _invocation_id, **_kwargs):
        # The response was verified against the instance's own ID, then the loss lands.
        lost.add(endpoint.instance_id)
        return terminal

    control.delivery.status = status
    try:
        assert await asyncio.wait_for(control._observe_run(endpoint, terminal), timeout=2) is terminal
        assert [record.outcome for record in records] == ["completed"]
    finally:
        await control.close()


@pytest.mark.parametrize("error", ["sessionStart exited 1: refused", "Workspace start returned HTTP 409"])
async def test_a_failed_terminal_status_still_records_failed(error, monkeypatch) -> None:
    import ach_runtime.observability as observability

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    records = []
    monkeypatch.setattr(observability, "record_run", records.append)
    failed = _observed_run(control, state="failed").model_copy(update={"error": error})
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
        "workspace", "pod-1", "http://mini",
    )
    _publish(control, endpoint)
    control.delivery.status = lambda *_args, **_kwargs: _return_status(failed)
    try:
        assert await control._observe_run(endpoint, failed) is failed
        assert [record.outcome for record in records] == ["failed"]
    finally:
        await control.close()


async def test_owned_live_answers_from_the_manager_without_any_request(monkeypatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"ownership must not do I/O: {request.method} {request.url}")

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(refuse), facade_transport=httpx.MockTransport(refuse),
    )

    def unit(ref: str, name: str, instance_id: str) -> WorkspaceEndpoint:
        return WorkspaceEndpoint(
            WorkspaceRef(config.agent.namespace, config.agent.uid, ref * 64), name, instance_id, "http://mini"
        )

    active, hook, lost = unit("a", "ws-active", "i-1"), unit("b", "ws-hook", "i-2"), unit("c", "ws-lost", "i-3")
    try:
        assert not hasattr(control, "kubernetes"), "Control owns no Kubernetes client"
        _publish(control, active)
        _publish(control, lost)
        control._hook_endpoints[hook.ref.workspace_ref] = hook
        monkeypatch.setattr(control.manager, "is_lost", lambda instance_id: instance_id == "i-3")
        assert await control._owned_live("ws-active")
        assert await control._owned_live("ws-hook"), "a Workspace in its hook phase is owned"
        assert not await control._owned_live("ws-lost")
        assert not await control._owned_live("ws-unknown")
    finally:
        await control.close()


async def test_owned_live_waits_for_adoption_to_publish_the_unit(monkeypatch) -> None:
    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
    )
    unit = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64), "ws-adopting", "i-1", "http://mini"
    )

    async def adopt_meanwhile(timeout: float) -> None:
        _publish(control, unit)

    try:
        monkeypatch.setattr(control.manager, "wait_adopted", adopt_meanwhile)
        assert await control._owned_live("ws-adopting"), "a call racing adoption is not refused"
    finally:
        await control.close()


async def test_a_response_from_another_instance_reports_the_loss_and_raises() -> None:
    config = _config()

    def mini(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "restarted"}, json={})

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64), "workspace", "pod-1", "http://mini",
    )
    reported: list[WorkspaceEndpoint] = []
    control.manager.report_lost = reported.append
    try:
        with pytest.raises(WorkspaceAssemblyUnavailable, match="instance ID"):
            await control._mini_json(endpoint, "GET", "/readyz")
        assert reported == [endpoint]
    finally:
        await control.close()


async def test_a_response_without_an_instance_id_is_an_error_not_a_loss() -> None:
    config = _config()

    def mini(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={})

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64), "workspace", "pod-1", "http://mini",
    )
    reported: list[WorkspaceEndpoint] = []
    control.manager.report_lost = reported.append
    try:
        with pytest.raises(WorkspaceAssemblyUnavailable, match="instance ID"):
            await control._mini_json(endpoint, "GET", "/status")
        assert reported == []
    finally:
        await control.close()


async def test_one_restore_per_activation_and_none_from_reconnect(monkeypatch) -> None:
    """Task 2's `_start` restores a fresh instance; reconnect then finds the storage writer is
    this instance and must not restore a second time."""
    from types import SimpleNamespace

    config = _config()
    monkeypatch.setattr("ach_runtime.harness.control.storage_from_env", lambda *_args: None)

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/healthz":
            return _healthy()
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/runs":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=[])
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    writer: list[str] = []
    restored: list[WorkspaceEndpoint] = []

    async def restore_workspace(endpoint) -> None:
        restored.append(endpoint)
        writer.append(endpoint.instance_id)  # what acquire_writer records

    async def current_writer(ref):
        return writer[-1] if writer else None

    control.config = _config(persistence=True)
    control.storage = SimpleNamespace(current_writer=current_writer)
    control.lifecycle = SimpleNamespace(
        workspace_state_ref=lambda endpoint: ("workspace", endpoint.ref.workspace_ref),
        restore_workspace=restore_workspace,
    )
    control.manager.bind_callbacks(restore=restore_workspace)
    host, task = await _start_host(control)
    try:
        endpoint = await control.manager.ensure(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64))
        assert restored == [endpoint]
    finally:
        await _stop_host(host, task)
        control.lifecycle = None
        await control.close()


async def test_a2a_prepare_adds_legacy_directive_only_to_a2a_prompt() -> None:
    from ach_runtime.channels.a2a import A2A_FAILURE_INSTRUCTIONS, A2A_OUTPUT_INSTRUCTIONS, A2A_PROGRESS_INSTRUCTIONS

    config = _a2a_config()

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"ready": True})
        raise AssertionError(f"unexpected mini request {request.url}")

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    event = Event(
        event_id="a2a:task-1", channel="a2a-review", type="a2a", source="a2a",
        payload={"text": "hello"}, context={"a2a": {"taskId": "task-1", "contextId": "ctx"}},
    )
    routed = route(event, config.channels[0])
    ticket = AdmissionTicket(
        "inv-a2a", config.agent.namespace, config.agent.uid, "a" * 64, "b" * 64, routed,
        datetime.now(timezone.utc) + timedelta(minutes=1),
        asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future(),
    )
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
        "workspace", "pod-1", "http://mini",
    )
    try:
        request = await control.prepare(ticket, endpoint)
        assert request.prompt == (
            "hello\n\n## Memory\n\nUnavailable (no endpoint).\n\n"
            + A2A_PROGRESS_INSTRUCTIONS + "\n\n" + A2A_FAILURE_INSTRUCTIONS + "\n\n" + A2A_OUTPUT_INSTRUCTIONS
        )
        assert request.inform_user is True
    finally:
        await control.close()


async def test_inform_user_reaches_only_the_owning_workspace_runs_listeners() -> None:
    from ach_runtime.harness.tokens import WorkspaceAuthenticationFailed
    from types import SimpleNamespace

    config = _a2a_config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    try:
        assert control.progress_facade is not None
        endpoint = WorkspaceEndpoint(
            WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
            "workspace", "pod-1", "http://mini",
        )
        control._hook_endpoints["workspace"] = endpoint  # owned-live without a running unit
        control._prepared["inv-1"] = (endpoint, SimpleNamespace(session_ref="session-1"))
        received: list[str] = []

        async def emit(message: str) -> None:
            received.append(message)

        token = facade_token(control.key, "workspace")
        assert await control.inform_user(token, "session-1", "no listener yet") is False
        control.progress["inv-1"] = [emit]
        assert await control.inform_user(token, "session-1", "working on it") is True
        assert received == ["working on it"]
        assert await control.inform_user(token, "session-unknown", "x") is False

        control._hook_endpoints["other"] = WorkspaceEndpoint(
            WorkspaceRef(config.agent.namespace, config.agent.uid, "c" * 64), "other", "pod-2", "http://mini",
        )
        with pytest.raises(WorkspaceAuthenticationFailed):
            await control.inform_user(facade_token(control.key, "other"), "session-1", "foreign")
        assert received == ["working on it"]
        assert "progress" in control._catalog_for(endpoint)["mcp"]
    finally:
        await control.close()


async def test_real_admission_and_control_run_forward_terminal_status(caplog) -> None:
    config = _a2a_config()

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path in {"/configure", "/readyz", "/runs"}:
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=[])
        raise AssertionError(f"unexpected mini request {request.url}")

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    config_version = control.public.config_version
    terminal_result = {"text": '{"action":"a2a_reply","text":"through-control"}'}

    async def start(ticket):
        endpoint = WorkspaceEndpoint(
            WorkspaceRef(config.agent.namespace, config.agent.uid, ticket.workspace_ref),
            "workspace", "pod-1", "http://mini",
        )
        _publish(control, endpoint)
        request = StartRequest(
            workspaceKey="wk", sessionKey="sk",
            invocationId=ticket.invocation_id, channel=ticket.routed_event.channel,
            workspaceRef=ticket.workspace_ref, sessionRef=ticket.session_ref,
            configVersion=config_version, prompt="a2a prompt", deadlineAt=ticket.deadline_at,
        )
        control._prepared[ticket.invocation_id] = (endpoint, request)
        return Started(
            invocationId=ticket.invocation_id, sessionRef=ticket.session_ref,
            runId="run-a2a", configVersion=config_version,
        )

    async def status(_endpoint, invocation_id, **_kwargs):
        request = control._prepared[invocation_id][1]
        return RunStatus(
            invocationId=invocation_id, channel=request.channel,
            workspaceRef=request.workspace_ref, sessionRef=request.session_ref,
            runId="run-a2a", configVersion=config_version,
            deadlineAt=request.deadline_at, state="completed", result=terminal_result,
        )

    control.delivery.start = start
    control.delivery.status = status
    event = Event(
        event_id="a2a:control-task", channel="a2a-review", type="a2a", source="a2a",
        payload={"text": "hello"}, context={"a2a": {"taskId": "control-task", "contextId": "ctx"}},
    )
    ticket = control.admission.admit(route(event, config.channels[0]))
    try:
        with caplog.at_level("INFO", logger="ach_runtime.observability.runs"):
            await ticket.started
            assert await ticket.completed is not None
        assert ticket.completed.result().result == terminal_result
        [started] = [r for r in caplog.records if r.getMessage() == "run started"]
        assert started.invocation_id == ticket.invocation_id and started.duration_ms >= 0
    finally:
        await control.close()


async def _return_status(status: RunStatus) -> RunStatus:
    return status


async def test_recovered_control_real_mini_handshake(tmp_path: Path) -> None:
    from ach_runtime.execution.auth import create_authenticated_app
    from ach_runtime.execution.service import ExecutionService
    from ach_runtime.execution.sessions import SessionRegistry

    class NeverStartedEngine:
        def __init__(self):
            self.start_calls: list[str] = []

        async def start(self, invocation, *, home, scratch, password=None):
            self.start_calls.append(invocation.invocation_id)
            raise AssertionError("configure and public probes must not start the engine")

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    engine = NeverStartedEngine()
    service = ExecutionService(
        engine=engine, sessions=SessionRegistry(tmp_path / "sessions"),
        workspace_dir=tmp_path / "workspace", workspace_ref=endpoint.ref.workspace_ref,
    )
    mini_app = create_authenticated_app(
        service, verify_key=control.verify_key, workspace_name=endpoint.name, instance_id=endpoint.instance_id,
    )
    old_client = control.mini_client
    control.mini_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mini_app), base_url=endpoint.base_url,
    )
    try:
        await control.configure_workspace(endpoint)
        health = await control.mini_client.get("/healthz")
        ready = await control.mini_client.get("/readyz")
        assert health.status_code == 200
        assert ready.status_code == 200
        assert health.headers["x-ach-instance-id"] == endpoint.instance_id
        assert ready.headers["x-ach-instance-id"] == endpoint.instance_id
        assert not engine.start_calls
    finally:
        await old_client.aclose()
        await control.close()
        await service.close()


async def test_unit_waits_for_its_health_then_activation_proceeds_to_configure() -> None:
    """I4: the actual bound Control.wait_mini_health retries a connection failure and a 503,
    then once /healthz answers with an instance ID does activation proceed to
    restore (a noop here)/reconnect's configure->readyz->runs. The ID is the unit's own."""
    config = _config()
    seen: list[str] = []
    health_attempts = {"n": 0}

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        seen.append(request.url.path)
        if request.url.path == "/healthz":
            health_attempts["n"] += 1
            if health_attempts["n"] == 1:
                raise httpx.ConnectError("connection refused")
            if health_attempts["n"] == 2:
                return httpx.Response(503, headers={"X-ACH-Instance-Id": "pod-1"})
            return _healthy()
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"ready": True})
        if request.url.path == "/runs":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=[])
        raise AssertionError(f"unexpected mini request {request.url}")

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    host, task = await _start_host(control)
    try:
        ref = WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64)
        endpoint = await control.manager.ensure(ref)
        assert endpoint.instance_id == "pod-1"
        assert health_attempts["n"] == 3
        mini_paths = [p for p in seen if p in {"/healthz", "/configure", "/readyz", "/runs"}]
        assert mini_paths[:5] == ["/healthz", "/healthz", "/healthz", "/configure", "/readyz"]
        assert "/start" not in seen
    finally:
        await _stop_host(host, task)
        await control.close()


async def _control_answering(handler) -> Control:
    return await assemble(
        _config(), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(handler),
    )


async def test_wait_mini_health_returns_the_instance_id_the_unit_reports() -> None:
    seen: list[httpx.Request] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        seen.append(request)
        return _healthy("unit-instance-7")

    control = await _control_answering(mini)
    try:
        assert await control.wait_mini_health("http://unit:8080/", "ws", time.monotonic() + 5) == "unit-instance-7"
        assert str(seen[0].url) == "http://unit:8080/healthz"
    finally:
        await control.close()


async def test_wait_mini_health_records_the_boot_time_the_unit_reports() -> None:
    from prometheus_client import REGISTRY

    def boot() -> tuple[float, float]:
        labels = {"phase": "boot"}
        return (REGISTRY.get_sample_value("ach_agent_workspace_start_seconds_count", labels) or 0.0,
                REGISTRY.get_sample_value("ach_agent_workspace_start_seconds_sum", labels) or 0.0)

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "unit"},
                              json={"status": "ok", "release": __version__, "bootSeconds": 1.25})

    count, total = boot()
    control = await _control_answering(mini)
    try:
        await control.wait_mini_health("http://unit", "ws", time.monotonic() + 5)
        assert boot() == (count + 1, total + 1.25)
    finally:
        await control.close()


async def test_wait_mini_health_refuses_a_unit_of_another_release(monkeypatch) -> None:
    import ach_runtime.observability as observability

    anomalies: list[str] = []
    monkeypatch.setattr(observability, "alarm", lambda kind, **_refs: anomalies.append(kind))

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "unit"}, json={"status": "ok", "release": "0.0.1-old"})

    control = await _control_answering(mini)
    try:
        with pytest.raises(ReleaseMismatch) as raised:
            await control.wait_mini_health("http://unit", "ws", time.monotonic() + 5)
        assert "0.0.1-old" in str(raised.value) and __version__ in str(raised.value)
        assert raised.value.instance_id == "unit"
        assert anomalies == []  # the caller decides what a mismatch means
    finally:
        await control.close()


async def test_wait_mini_health_retries_until_the_original_deadline() -> None:
    """Only connection failures and 408/429/500/502/503/504 repeat (every 0.1 s), bounded by
    the one monotonic deadline: a unit that never gets ready times out instead of hanging."""
    calls = {"n": 0}

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        calls["n"] += 1
        if calls["n"] % 2:
            raise httpx.ConnectError("refused")
        return httpx.Response(503, headers={"X-ACH-Instance-Id": "unit"})

    control = await _control_answering(mini)
    try:
        started = time.monotonic()
        with pytest.raises(WorkspaceAssemblyUnavailable, match="timed out"):
            await control.wait_mini_health("http://unit", "ws", time.monotonic() + 0.45)
        assert 0.4 <= time.monotonic() - started < 2
        assert 3 <= calls["n"] <= 6
    finally:
        await control.close()


@pytest.mark.parametrize("failure", ["unauthorized", "forbidden", "no-instance-id", "invalid-json", "no-release"])
async def test_wait_mini_health_fails_at_once_on_anything_else(failure) -> None:
    responses = {
        "unauthorized": httpx.Response(401, headers={"X-ACH-Instance-Id": "unit"}),
        "forbidden": httpx.Response(403, headers={"X-ACH-Instance-Id": "unit"}),
        "no-instance-id": httpx.Response(200, json={"status": "ok", "release": __version__}),
        "invalid-json": httpx.Response(200, headers={"X-ACH-Instance-Id": "unit"}, content=b"not json"),
        "no-release": httpx.Response(200, headers={"X-ACH-Instance-Id": "unit"}, json={"status": "ok"}),
    }
    calls = {"n": 0}

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        calls["n"] += 1
        return responses[failure]

    control = await _control_answering(mini)
    try:
        with pytest.raises(WorkspaceAssemblyUnavailable):
            await control.wait_mini_health("http://unit", "ws", time.monotonic() + 5)
        assert calls["n"] == 1, f"{failure} must fail explicitly, never retry"
    finally:
        await control.close()


async def test_prepare_workspace_exclusion_is_scoped(monkeypatch) -> None:
    entered_a = asyncio.Event()
    release_a = asyncio.Event()
    calls_a = 0

    async def hold_a(self, endpoint):
        nonlocal calls_a
        if endpoint.ref.workspace_ref == "a" * 64:
            calls_a += 1
            if calls_a == 1:
                entered_a.set()
                await release_a.wait()

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/configure":
            payload = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers["x-ach-instance-id"]},
                                  json={"configVersion": payload["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers["x-ach-instance-id"]},
                                  json={"ready": True})
        raise AssertionError(request.url)

    control = await assemble(
        _config(), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    monkeypatch.setattr("ach_runtime.harness.control.Control.configure_workspace", hold_a)
    deadline = datetime.now(timezone.utc) + timedelta(seconds=30)

    def inputs(key: str, pod: str):
        routed = RoutedEvent(Event("event-" + key[0], "gitlab-mr-review", "merge_request", "gitlab"), "wk", "sk")
        ticket = AdmissionTicket(key[0], control.config.agent.namespace, control.config.agent.uid,
                                 key, "b" * 64, routed, deadline,
                                 asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future())
        endpoint = WorkspaceEndpoint(WorkspaceRef(control.config.agent.namespace, control.config.agent.uid, key),
                                     "workspace-" + pod, pod, "http://mini")
        return ticket, endpoint

    async def prepare(key: str, pod: str):
        ticket, endpoint = inputs(key, pod)
        return await control.prepare(ticket, endpoint), ticket

    try:
        first_a = asyncio.create_task(prepare("a" * 64, "pod-a"))
        await asyncio.wait_for(entered_a.wait(), timeout=2)
        others = [asyncio.create_task(prepare(key * 64, "pod-" + key)) for key in "bcd"]
        completed = await asyncio.wait_for(asyncio.gather(*others), timeout=2)
        assert all(item[1].deadline_at is deadline for item in completed)
        second_a = asyncio.create_task(prepare("a" * 64, "pod-a"))
        await asyncio.sleep(0)
        assert not second_a.done()
        release_a.set()
        first, second = await asyncio.wait_for(asyncio.gather(first_a, second_a), timeout=2)
        assert first[1].deadline_at is deadline and second[1].deadline_at is deadline
    finally:
        release_a.set()
        await asyncio.gather(*(task for task in (locals().get("first_a"), locals().get("second_a")) if task),
                             return_exceptions=True)
        await control.close()


async def test_a_control_hook_continue_ships_its_staged_files_as_the_handoff(monkeypatch) -> None:
    import gzip
    import io
    import tarfile

    seen: list[httpx.Request] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=[])
        seen.append(request)
        if request.url.path == "/configure":
            data = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": data["public"]["configVersion"]})
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"status": "imported"})

    config = _hook_config({"control": {"script": 'printf checkout > "$ACH_HANDOFF_DIR/payload.txt"',
                                       "files": "handoff"}})
    control = await assemble(config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
                             ach_transport=httpx.MockTransport(_catalog_handler),
                             mini_transport=httpx.MockTransport(mini))
    ticket = _memory_ticket(control.config, "inv-handoff")
    endpoint = _memory_endpoint(control.config)
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)
    staged: list[Path] = []

    async def start(ticket):
        staged.append(control._hook_inputs[ticket.invocation_id][1])
        await control.prepare(ticket, endpoint)
        return Started(invocationId=ticket.invocation_id, sessionRef=ticket.session_ref, runId="run-1",
                       configVersion=control.public.config_version)

    async def observe(self, endpoint, expected, **_kwargs):
        return completed

    monkeypatch.setattr(control.delivery, "start", start)
    monkeypatch.setattr(Control, "_observe_run", observe)
    try:
        assert await control.run(ticket.routed_event, ticket) is completed
        handoff = next(req for req in seen if req.url.path == "/execution/v1/workspace/handoff")
        assert dict(handoff.url.params) == {"destination": "handoff"}
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(handoff.content)), mode="r:") as archive:
            assert archive.extractfile("./payload.txt").read() == b"checkout"
        assert not staged[0].exists() and ticket.invocation_id not in control._hook_inputs
    finally:
        await control.close()


async def test_a_control_hook_answer_ends_the_run_in_control(monkeypatch) -> None:
    control = await _control(_hook_config({"control": {"script": 'printf "done %s" "$ACH_EVENT_ID"',
                                                       "on": {"0": "answer"}}}))
    control.result_delivery = _RecordingDelivery()
    ticket = _memory_ticket(control.config, "inv-answer")

    async def no_sandbox(_ticket):
        raise AssertionError("an answered run never starts a sandbox")

    monkeypatch.setattr(control.delivery, "start", no_sandbox)
    try:
        status = await control.run_and_deliver(ticket.routed_event, ticket)
        assert (status.state, status.result, status.run_id, status.observed) == (
            "completed", {"text": "done inv-answer", "source": "hook"}, None, True)
        assert ticket.started.result() is None and ticket.completed.result() is status
        assert control.result_delivery.sends == [("gitlab-mr-review", "inv-answer", status, None)]
    finally:
        await control.close()


@pytest.mark.parametrize("script, on, state", [
    ("exit 78", {"0": "continue", "78": "skip"}, "skipped"),
    ('echo "no access with $HOOK_TOKEN" >&2; exit 3', {"0": "continue"}, "failed"),
])
async def test_a_control_hook_skip_or_fail_settles_both_futures_without_a_sandbox(
    script, on, state, monkeypatch
) -> None:
    control = await _control(_hook_config({"control": {"script": script, "on": on}}))
    control._private_env["ACH_SECRET_HOOK_TOKEN"] = "fake-control-secret-value"
    ticket = _memory_ticket(control.config, f"inv-{state}")

    async def no_sandbox(_ticket):
        raise AssertionError("a hook-ended run never starts a sandbox")

    monkeypatch.setattr(control.delivery, "start", no_sandbox)
    try:
        status = await control.run(ticket.routed_event, ticket)
        assert status.state == state and status.result is None
        # A rejected `started` would leave a queue message pending for redelivery.
        assert ticket.started.result() is None and ticket.completed.result() is status
        if state == "failed":
            assert "exited 3" in status.error and "no access with [redacted]" in status.error
            assert "fake-control-secret-value" not in status.error
        else:
            assert status.error is None
    finally:
        await control.close()


async def test_a_recorded_result_answers_the_same_event_without_running_the_hook(monkeypatch) -> None:
    control = await _control(_hook_config({"control": {"script": "exit 9", "on": {"0": "answer"}}}))
    ticket = _memory_ticket(control.config, "inv-recorded")
    recorded = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)

    class Journal:
        async def result(self, invocation_id):
            return recorded if invocation_id == ticket.invocation_id else None

    async def no_hook(*_args, **_kwargs):
        raise AssertionError("a recorded event never runs its hook again")

    monkeypatch.setattr(control, "journal", Journal())
    monkeypatch.setattr("ach_runtime.harness.control.run_control_hook", no_hook)
    try:
        assert await control.run(ticket.routed_event, ticket) is recorded
        assert ticket.started.result() is None and ticket.completed.result() is recorded
    finally:
        await control.close()


async def test_a_caller_cancel_stops_a_running_control_hook(monkeypatch) -> None:
    control = await _control(_hook_config({"control": {"script": "sleep 30"}}))
    ticket = _memory_ticket(control.config, "inv-cancel-hook")

    async def no_sandbox(_ticket):
        raise AssertionError("a cancelled run never starts a sandbox")

    monkeypatch.setattr(control.delivery, "start", no_sandbox)
    try:
        run = asyncio.create_task(control.run(ticket.routed_event, ticket))
        await asyncio.sleep(0.3)
        control.cancel_requested.add(ticket.invocation_id)
        with pytest.raises(RuntimeError, match="cancelled by the caller"):
            await asyncio.wait_for(run, timeout=5)
        assert ticket.invocation_id not in control.cancel_requested
    finally:
        await control.close()


async def test_a_lost_run_retry_runs_the_control_hook_again(monkeypatch) -> None:
    from ach_runtime.harness.admission import WorkspaceOwnerLost
    from ach_runtime.harness.runstart import ControlOutcome

    control = await _control(_hook_config({"control": {"script": "true"}}))
    hooks: list[str] = []

    async def hook(cfg, *, prompt, **_kwargs):
        hooks.append(prompt)
        return ControlOutcome("continue", None, None, None)

    monkeypatch.setattr("ach_runtime.harness.control.run_control_hook", hook)
    ticket = _memory_ticket(control.config, "inv-hook-retry")
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)
    prompts = _retry_harness(control, monkeypatch, [WorkspaceOwnerLost("lost"), completed])
    try:
        assert await control.run(ticket.routed_event, ticket) is completed
        assert hooks == ["Review fix", "Review fix"]
        assert [recovery_of for _, recovery_of in prompts] == [None, ticket.invocation_id]
    finally:
        await control.close()


async def test_start_request_carries_run_start_only_for_a_sandbox_hook_and_never_on_a_resume() -> None:
    from dataclasses import replace

    control = await _control(_hook_config({"sandbox": {"script": "true"}}))
    plain = await _control(_config())
    endpoint = _memory_endpoint(control.config)
    ticket = _memory_ticket(control.config, "inv-run-start")
    event = replace(ticket.routed_event.event, context={"gitlab": {"projectId": "42"}})
    ticket = replace(ticket, routed_event=replace(ticket.routed_event, event=event))
    try:
        request = await control._prepare(ticket, endpoint)
        assert request.run_start.prompt == "Review fix" and request.prompt.startswith("Review fix")
        assert request.run_start.event_id == "inv-run-start"
        assert request.run_start.event_env == {"ACH_EVENT_PROJECT_ID": "42", "ACH_EVENT_KIND": "merge_request"}
        assert (await control._prepare(_resume_ticket(control.config), endpoint)).run_start is None
        assert (await plain._prepare(_memory_ticket(plain.config, "inv-plain"), endpoint)).run_start is None
    finally:
        await control.close()
        await plain.close()


@pytest.mark.parametrize("state", ["queued", "preparing", "sending", "running", "unknown"])
async def test_recovered_control_inventory_and_no_replay(state: str) -> None:
    seen: list[str] = []
    config = _config()
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    inventory = RunStatus(
        invocationId="running-invocation", channel="gitlab-mr-review",
        workspaceRef="a" * 64, sessionRef="b" * 64, runId="run-1",
        configVersion="f" * 64, deadlineAt=deadline, state=state,
    )

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        seen.append(request.url.path)
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
        if request.url.path == "/runs":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json=[inventory.model_dump(by_alias=True, mode="json")])
        if request.url.path == "/status/running-invocation":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json=inventory.model_dump(by_alias=True, mode="json"))
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                              json={})

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        _publish(control, endpoint)
        await control.reconnect_workspace(endpoint)
        recovered = control.admission.recovered_run(inventory.invocation_id)
        assert recovered is not None
        assert recovered.channel == inventory.channel
        assert recovered.workspace_ref == inventory.workspace_ref
        assert recovered.session_ref == inventory.session_ref
        assert recovered.config_version == inventory.config_version
        assert recovered.deadline_at == inventory.deadline_at
        assert recovered.instance_id == endpoint.instance_id
        assert recovered.run_id == inventory.run_id
        assert control.admission.queued_total == 1
        assert control.admission.has_work(inventory.workspace_ref, inventory.session_ref)
        assert recovered.started.done()
        assert isinstance(recovered.started.exception(), RuntimeError)
        await asyncio.sleep(0)
        assert seen == ["/configure", "/readyz", "/runs", "/status/running-invocation"]
        assert "/start" not in seen
        assert "/cancel" not in seen
        observer_task = control.admission._recovery_tasks[inventory.invocation_id]
        await control.reconnect_workspace(endpoint)
        assert control.admission._recovery_tasks[inventory.invocation_id] is observer_task
        assert control.admission.queued_total == 1
    finally:
        await control.close()


@pytest.mark.parametrize("already_expired", [False, True])
@pytest.mark.parametrize("cancel_fails", [False, True])
async def test_recovered_control_deadline_and_terminal_release(already_expired, cancel_fails, monkeypatch):
    config = _config()
    base = datetime(2030, 1, 1, tzinfo=timezone.utc)
    deadline = base + timedelta(seconds=30)
    now = [deadline if already_expired else base]
    cancel_payloads: list[dict] = []
    status_started = asyncio.Event()
    terminal_gate = asyncio.Event()
    control_module = __import__("ach_runtime.harness.control", fromlist=["_clock"])
    import ach_runtime.observability as observability

    anomaly_kinds: list[str] = []
    monkeypatch.setattr(observability, "alarm", lambda kind, **_refs: anomaly_kinds.append(kind))
    monkeypatch.setattr(control_module, "_clock", lambda: now[0])

    inventory = RunStatus(
        invocationId="deadline-run", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-1", configVersion="f" * 64,
        deadlineAt=deadline, state="running",
    )

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/cancel":
            cancel_payloads.append(json.loads(request.content))
            return httpx.Response(503 if cancel_fails else 200,
                                  headers={"X-ACH-Instance-Id": "pod-1"}, json={})
        if request.url.path == "/status/deadline-run":
            status_started.set()
            if cancel_payloads:
                await terminal_gate.wait()
                body = inventory.model_copy(update={"state": "completed"})
            else:
                body = inventory
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json=body.model_dump(by_alias=True, mode="json"))
        raise AssertionError(request.url)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        _publish(control, endpoint)
        owner = control.admission.recover(
            invocation_id=inventory.invocation_id, channel=inventory.channel,
            workspace_ref=inventory.workspace_ref, session_ref=inventory.session_ref,
            config_version=inventory.config_version, deadline_at=inventory.deadline_at,
            instance_id=endpoint.instance_id, run_id=inventory.run_id,
            observer=lambda: control._observe_run(endpoint, inventory),
        )
        await status_started.wait()
        if not already_expired:
            assert not cancel_payloads
            _unpublish(control, endpoint.ref.workspace_ref)
            now[0] = deadline
        for _ in range(100):
            if cancel_payloads:
                break
            await asyncio.sleep(0.01)
        assert cancel_payloads == [{"invocationId": inventory.invocation_id,
                                    "reason": "invocation deadline exceeded"}]
        assert anomaly_kinds.count("limit_reached") == 1
        assert control.admission.queued_total == 1
        assert control.admission.recovered_run(inventory.invocation_id) is owner
        _publish(control, endpoint)
        terminal_gate.set()
        for _ in range(100):
            if control.admission.queued_total == 0:
                break
            await asyncio.sleep(0.01)
        assert control.admission.queued_total == 0
        assert control.admission.recovered_run(inventory.invocation_id) is None
    finally:
        terminal_gate.set()
        await control.close()


async def test_a_caller_cancel_stops_the_run_in_its_workspace(monkeypatch):
    config = _config()
    deadline = datetime(2030, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=10)
    cancel_payloads: list[dict] = []
    status_seen = asyncio.Event()
    control_module = __import__("ach_runtime.harness.control", fromlist=["_clock"])
    import ach_runtime.observability as observability

    anomaly_kinds: list[str] = []
    monkeypatch.setattr(observability, "alarm", lambda kind, **_refs: anomaly_kinds.append(kind))
    monkeypatch.setattr(control_module, "_clock", lambda: datetime(2030, 1, 1, tzinfo=timezone.utc))
    inventory = RunStatus(
        invocationId="cancelled-run", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-1", configVersion="f" * 64,
        deadlineAt=deadline, state="running",
    )

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/cancel":
            cancel_payloads.append(json.loads(request.content))
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
        if request.url.path == "/status/cancelled-run":
            status_seen.set()
            state = "cancelled" if cancel_payloads else "running"
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json=inventory.model_copy(update={"state": state}).model_dump(by_alias=True, mode="json"))
        raise AssertionError(request.url)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        _publish(control, endpoint)
        observed = asyncio.create_task(control._observe_run(endpoint, inventory))
        await status_seen.wait()
        assert not cancel_payloads
        control.cancel_requested.add(inventory.invocation_id)
        status = await asyncio.wait_for(observed, timeout=5)
        assert status.state == "cancelled"
        assert cancel_payloads == [{"invocationId": "cancelled-run", "reason": "cancelled by the caller"}]
        assert "limit_reached" not in anomaly_kinds
        assert inventory.invocation_id not in control.cancel_requested
    finally:
        await control.close()


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("recovered run observation failed: archive endpoint expired", "run_outcome_unknown"),
        ("recovered run observation failed: start was unhealthy", "run_outcome_unknown"),
        ("Harness session persistence failed", "persistence_failed"),
        ("run start failed", "start_failed"),
        ("Harness lifecycle tick failed", "lifecycle_tick_failed"),
        ("not a known reason: archive start unhealthy expired", "run_outcome_unknown"),
    ],
)
def test_alarm_uses_exact_known_reasons_and_ignores_recovery_exception_suffix(
    reason, expected, monkeypatch
):
    import ach_runtime.observability as observability

    kinds: list[str] = []
    monkeypatch.setattr(observability, "alarm", lambda kind, **_refs: kinds.append(kind))
    control_module = __import__("ach_runtime.harness.control", fromlist=["_alarm"])

    control_module._alarm(reason)

    assert kinds == [expected]


@pytest.mark.parametrize("expired", [False, True])
async def test_start_timeout_is_limit_only_after_original_deadline(expired, monkeypatch):
    from types import SimpleNamespace

    from ach_runtime.harness import control as control_module

    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(control_module, "_clock", lambda: now)
    kinds: list[str] = []
    monkeypatch.setattr(control_module, "_alarm", lambda reason, _ticket=None: kinds.append(reason))

    class TimedOutDelivery:
        async def start(self, _ticket):
            raise TimeoutError("transport timed out")

    control = Control.__new__(Control)
    control.config = SimpleNamespace(channels=[])
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control.delivery = TimedOutDelivery()
    control._prepared = {"inv-timeout": None}
    control.cancel_requested = set()
    deadline = now - timedelta(seconds=1) if expired else now + timedelta(seconds=1)
    ticket = SimpleNamespace(invocation_id="inv-timeout", deadline_at=deadline)
    event = RoutedEvent(Event("evt-timeout", "channel", "kind", "source"), "workspace", "session")

    with pytest.raises(TimeoutError, match="transport timed out"):
        await control.run(event, ticket)

    assert kinds == ["invocation deadline exceeded" if expired else "run start failed"]


async def test_gateway_unavailable_start_failure_raises_the_gateway_alarm(monkeypatch):
    from types import SimpleNamespace

    from ach_runtime.harness import control as control_module
    from ach_runtime.harness.delivery import GatewayUnavailable
    import ach_runtime.observability as observability

    kinds: list[str] = []
    monkeypatch.setattr(observability, "alarm", lambda kind, **_refs: kinds.append(kind))

    class DownDelivery:
        async def start(self, _ticket):
            raise GatewayUnavailable("gateway_unavailable")

    control = Control.__new__(Control)
    control.config = SimpleNamespace(channels=[])
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control.delivery = DownDelivery()
    control._prepared = {"inv-gw": None}
    control.cancel_requested = set()
    ticket = SimpleNamespace(
        invocation_id="inv-gw", workspace_ref="a" * 64, session_ref="s",
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=30),
    )
    event = RoutedEvent(Event("evt-gw", "channel", "kind", "source"), "workspace", "session")

    with pytest.raises(GatewayUnavailable):
        await control.run(event, ticket)

    assert kinds == ["gateway_unavailable"]
    assert "inv-gw" not in control._prepared


@pytest.mark.parametrize("fault", [
    "401", "404", "pod", "unknown", "invocation_id", "channel", "workspace_ref",
    "session_ref", "config_version", "deadline_at", "run_id",
])
async def test_recovered_control_invalid_observation_holds_ownership(fault, monkeypatch):
    config = _config()
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    inventory = RunStatus(
        invocationId="invalid-run", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-1", configVersion="f" * 64,
        deadlineAt=deadline, state="running",
    )
    invalid_seen = asyncio.Event()
    allow_terminal = asyncio.Event()
    valid = False
    alarms: list[str] = []
    control_module = __import__("ach_runtime.harness.control", fromlist=["_alarm"])
    monkeypatch.setattr(control_module, "_alarm", lambda reason, _owner=None: alarms.append(reason))

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        nonlocal valid
        if request.url.path == "/status/invalid-run":
            if valid:
                await allow_terminal.wait()
                result = inventory.model_copy(update={"state": "completed"})
                return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                      json=result.model_dump(by_alias=True, mode="json"))
            invalid_seen.set()
            if fault in {"401", "404"}:
                return httpx.Response(int(fault), headers={"X-ACH-Instance-Id": "pod-1"}, json={})
            if fault == "pod":
                return httpx.Response(200, headers={"X-ACH-Instance-Id": "wrong-pod"},
                                      json=inventory.model_dump(by_alias=True, mode="json"))
            if fault == "unknown":
                bad = inventory.model_copy(update={"state": "unknown"})
            elif fault == "run_id":
                bad = inventory.model_copy(update={"run_id": "other-run"})
            elif fault == "deadline_at":
                bad = inventory.model_copy(update={"deadline_at": deadline + timedelta(seconds=1)})
            else:
                bad = inventory.model_copy(update={fault: "other"})
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json=bad.model_dump(by_alias=True, mode="json"))
        raise AssertionError(request.url)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        _publish(control, endpoint)
        owner = control.admission.recover(
            invocation_id=inventory.invocation_id, channel=inventory.channel,
            workspace_ref=inventory.workspace_ref, session_ref=inventory.session_ref,
            config_version=inventory.config_version, deadline_at=inventory.deadline_at,
            instance_id=endpoint.instance_id, run_id=inventory.run_id,
            observer=lambda: control._observe_run(endpoint, inventory),
        )
        await invalid_seen.wait()
        for _ in range(100):
            if alarms:
                break
            await asyncio.sleep(0.01)
        assert alarms
        assert control.admission.queued_total == 1
        assert control.admission.recovered_run(inventory.invocation_id) is owner
        valid = True
        allow_terminal.set()
        for _ in range(100):
            if control.admission.queued_total == 0:
                break
            await asyncio.sleep(0.01)
        assert control.admission.queued_total == 0
    finally:
        allow_terminal.set()
        await control.close()


async def test_run_still_unknown_after_its_deadline_is_released_as_failed():
    """A unit that cannot say how a run ended keeps answering `unknown`. Once the deadline's
    cancel is sent nothing will change that answer, so the run ends `failed` and gives its
    capacity back."""
    config = _config()
    inventory = RunStatus(
        invocationId="unknown-run", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-1", configVersion="f" * 64,
        deadlineAt=datetime.now(timezone.utc) + timedelta(seconds=0.3), state="unknown",
        error="settlement lost: event stream lost",
    )
    cancels: list[dict] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        headers = {"X-ACH-Instance-Id": "pod-1"}
        if request.url.path == "/status/unknown-run":
            return httpx.Response(200, headers=headers, json=inventory.model_dump(by_alias=True, mode="json"))
        if request.url.path == "/cancel":
            cancels.append(json.loads(request.content))
            return httpx.Response(200, headers=headers, json={})
        return httpx.Response(200, headers=headers, json=[])

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        _publish(control, endpoint)
        control.admission.recover(
            invocation_id=inventory.invocation_id, channel=inventory.channel,
            workspace_ref=inventory.workspace_ref, session_ref=inventory.session_ref,
            config_version=inventory.config_version, deadline_at=inventory.deadline_at,
            instance_id=endpoint.instance_id, run_id=inventory.run_id,
            observer=lambda: control._observe_and_keep(endpoint, inventory),
        )
        for _ in range(300):
            if control.admission.queued_total == 0:
                break
            await asyncio.sleep(0.01)
        assert control.admission.queued_total == 0
        assert len(cancels) == 1
        finished = control.finished_runs["unknown-run"]
        assert finished.state == "failed"
        assert finished.error == "settlement lost: event stream lost"
    finally:
        await control.close()


async def test_recovered_control_redelivery_unknown_and_idempotent_discovery(monkeypatch):
    from ach_runtime.harness.app import create_app
    from ach_runtime.harness.refs import invocation_digest

    config = _config()
    event_id = "recovered-delivery"
    invocation_id = invocation_digest(config.agent.uid, "gitlab-mr-review", event_id)
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    inventory = RunStatus(
        invocationId=invocation_id, channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-1", configVersion="f" * 64,
        deadlineAt=deadline, state="running",
    )
    finish = asyncio.Event()
    status_seen = asyncio.Event()
    paths: list[str] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        paths.append(request.url.path)
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
        if request.url.path == "/runs":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json=[inventory.model_dump(by_alias=True, mode="json")])
        if request.url.path == f"/status/{invocation_id}":
            status_seen.set()
            await finish.wait()
            terminal = inventory.model_copy(update={"state": "completed"})
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json=terminal.model_dump(by_alias=True, mode="json"))
        raise AssertionError(request.url)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    monkeypatch.setenv("ACH_SECRET_GITLAB_WEBHOOK", "hook-secret")
    alarms = []
    control.admission._alarm = lambda *args: alarms.append(args)
    _publish(control, endpoint)
    await control.reconnect_workspace(endpoint)
    await status_seen.wait()
    owner = control.admission.recovered_run(invocation_id)
    assert owner is not None
    observer = control.admission._recovery_tasks[invocation_id]
    await control.reconnect_workspace(endpoint)
    assert control.admission.recovered_run(invocation_id) is owner
    assert control.admission._recovery_tasks[invocation_id] is observer

    app = create_app(control)
    app.state.ready = True
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://control")
    payload = {
        "object_kind": "merge_request", "project": {"id": 77, "path_with_namespace": "team/project"},
        "user": {"username": "juancarlos.moreno"}, "object_attributes": {"iid": 4, "title": "recovered"},
        "title": "recovered",
    }
    headers = {"X-Gitlab-Event-UUID": event_id, "X-Gitlab-Token": "hook-secret"}
    try:
        first = await client.post("/channels/gitlab-mr-review/events", headers=headers, json=payload)
        assert first.status_code == 202
        assert control.admission.queued_total == 1
        assert "/start" not in paths
        finish.set()
        for _ in range(100):
            if control.admission.queued_total == 0:
                break
            await asyncio.sleep(0.01)
        assert control.admission.queued_total == 0
        duplicate = await client.post("/channels/gitlab-mr-review/events", headers=headers, json=payload)
        assert duplicate.status_code == 202
        assert control.admission.queued_total == 0
        assert "/start" not in paths
        assert len(alarms) >= 2
    finally:
        finish.set()
        await client.aclose()
        await control.close()


@pytest.mark.parametrize("started_before_loss", [False, True])
async def test_owner_loss_ordinary_waits_for_published_replacement(started_before_loss, monkeypatch):
    from ach_runtime.execution.wire import StartRequest, Started
    from ach_runtime.harness.delivery import StartOutcomeUnknown

    control = await assemble(
        _config(retry_lost_runs=False), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
    )
    routed = RoutedEvent(Event("owner-loss-ordinary", "gitlab-mr-review", "merge_request", "gitlab"),
                         "owner-loss-ws", "main")
    endpoint = None
    request = None

    async def start(ticket):
        start_calls.append(ticket.invocation_id)
        if not started_before_loss:
            raise StartOutcomeUnknown("the one Start request may have reached the old owner")
        return Started(
            invocationId=ticket.invocation_id, sessionRef=ticket.session_ref,
            runId="run-old", configVersion=control.public.config_version,
        )

    control.delivery.start = start
    control.admission._runner = control.run

    ticket = control.admission.admit(routed)
    original_deadline = ticket.deadline_at
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(control.config.agent.namespace, control.config.agent.uid, ticket.workspace_ref),
        "workspace", "pod-old", "http://mini",
    )
    replacement = WorkspaceEndpoint(endpoint.ref, "workspace", "pod-new", "http://mini")
    request = StartRequest(
        workspaceKey="wk", sessionKey="sk",
        invocationId=ticket.invocation_id, channel=routed.event.channel,
        workspaceRef=ticket.workspace_ref, sessionRef=ticket.session_ref,
        configVersion=control.public.config_version, prompt="already sent once",
        deadlineAt=ticket.deadline_at,
    )
    _publish(control, endpoint)
    control._prepared[ticket.invocation_id] = (endpoint, request)
    start_calls = []
    status_seen = asyncio.Event()
    release_stale_status = asyncio.Event()
    status_calls = []
    lost_alarms = []
    control_module = __import__("ach_runtime.harness.control", fromlist=["_alarm"])
    monkeypatch.setattr(control_module, "_alarm", lambda reason, _owner=None: lost_alarms.append(reason))

    async def stale_terminal(observed, invocation_id, **_kwargs):
        status_calls.append((observed.instance_id, invocation_id))
        status_seen.set()
        await release_stale_status.wait()
        return RunStatus(
            invocationId=ticket.invocation_id, channel=routed.event.channel,
            workspaceRef=ticket.workspace_ref, sessionRef=ticket.session_ref,
            runId="run-old", configVersion=control.public.config_version,
            deadlineAt=original_deadline, state="running",
        )

    control.delivery.status = stale_terminal
    try:
        await asyncio.wait_for(status_seen.wait(), timeout=2)
        _unpublish(control, ticket.workspace_ref)
        release_stale_status.set()
        await asyncio.sleep(0.3)
        assert control.admission.queued_total == 1
        assert control.admission.has_work(ticket.workspace_ref, ticket.session_ref)
        assert not ticket.completed.done()
        assert len(status_calls) == 1
        assert control.admission.admit(routed) is ticket
        assert ticket.deadline_at is original_deadline
        assert start_calls == [ticket.invocation_id]

        _publish(control, replacement)
        with pytest.raises(RuntimeError) as lost:
            await asyncio.wait_for(asyncio.shield(ticket.completed), timeout=2)
        assert type(lost.value).__name__ == "WorkspaceOwnerLost"
        assert "unknown" in str(lost.value).lower() or "lost" in str(lost.value).lower()
        assert control.admission.queued_total == 0
        assert not control.admission.has_work(ticket.workspace_ref, ticket.session_ref)
        assert control.admission._dedup_key(control.config.agent.uid, routed) in control.admission._released
        assert ticket.deadline_at is original_deadline
        if started_before_loss:
            assert ticket.started.result() is None
        else:
            assert isinstance(ticket.started.exception(), RuntimeError)
            assert "WorkspaceOwnerLost" in type(ticket.started.exception()).__name__ or "owner" in str(ticket.started.exception()).lower()
        assert start_calls == [ticket.invocation_id]
        assert any("owner" in alarm.lower() or "lost" in alarm.lower() for alarm in lost_alarms)
    finally:
        release_stale_status.set()
        await control.close()


async def test_owner_loss_recovered_waits_for_published_replacement(monkeypatch):
    control = await assemble(
        _config(), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
    )
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    inventory = RunStatus(
        invocationId="owner-loss-recovered", channel="gitlab-mr-review",
        workspaceRef="a" * 64, sessionRef="b" * 64, runId="run-old",
        configVersion="f" * 64, deadlineAt=deadline, state="running",
    )
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(control.config.agent.namespace, control.config.agent.uid, inventory.workspace_ref),
        "workspace", "pod-old", "http://mini",
    )
    replacement = WorkspaceEndpoint(endpoint.ref, "workspace", "pod-new", "http://mini")
    _publish(control, endpoint)
    status_seen = asyncio.Event()
    release_stale_status = asyncio.Event()
    status_calls = []
    alarms = []
    control.admission._alarm = lambda reason, owner: alarms.append(reason)
    control_module = __import__("ach_runtime.harness.control", fromlist=["_alarm"])
    monkeypatch.setattr(control_module, "_alarm", lambda reason, _owner=None: alarms.append(reason))

    async def stale_terminal(observed, invocation_id, **_kwargs):
        status_calls.append((observed.instance_id, invocation_id))
        status_seen.set()
        await release_stale_status.wait()
        return inventory  # still running: only a terminal status survives the owner's loss (T09)

    control.delivery.status = stale_terminal
    try:
        owner = control.admission.recover(
            invocation_id=inventory.invocation_id, channel=inventory.channel,
            workspace_ref=inventory.workspace_ref, session_ref=inventory.session_ref,
            config_version=inventory.config_version, deadline_at=deadline,
            instance_id=endpoint.instance_id, run_id=inventory.run_id,
            observer=lambda: control._observe_run(endpoint, inventory),
        )
        await asyncio.wait_for(status_seen.wait(), timeout=2)
        _unpublish(control, inventory.workspace_ref)
        release_stale_status.set()
        await asyncio.sleep(0.3)
        assert control.admission.queued_total == 1
        assert control.admission.has_work(inventory.workspace_ref, inventory.session_ref)
        assert not owner.completed.done()
        assert control.admission.recovered_run(inventory.invocation_id) is owner
        assert len(status_calls) == 1

        _publish(control, replacement)
        with pytest.raises(RuntimeError) as lost:
            await asyncio.wait_for(asyncio.shield(owner.completed), timeout=2)
        assert type(lost.value).__name__ == "WorkspaceOwnerLost"
        assert "unknown" in str(lost.value).lower() or "lost" in str(lost.value).lower()
        assert control.admission.queued_total == 0
        assert not control.admission.has_work(inventory.workspace_ref, inventory.session_ref)
        assert control.admission.recovered_run(inventory.invocation_id) is None
        assert control.admission.recover(
            invocation_id=inventory.invocation_id, channel=inventory.channel,
            workspace_ref=inventory.workspace_ref, session_ref=inventory.session_ref,
            config_version=inventory.config_version, deadline_at=deadline,
            instance_id=endpoint.instance_id, run_id=inventory.run_id,
            observer=lambda: control._observe_run(endpoint, inventory),
        ) is owner
        assert owner.started.done() and isinstance(owner.started.exception(), RuntimeError)
        assert control.admission.queued_total == 0
    finally:
        release_stale_status.set()
        await control.close()


@pytest.mark.parametrize("invalid_inventory", ["malformed", "wrong_owner", "duplicate"])
async def test_recovered_control_invalid_inventory_fails_before_registration(invalid_inventory):
    config = _config()
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    valid = RunStatus(
        invocationId="first-run", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-1", configVersion="f" * 64,
        deadlineAt=deadline, state="running",
    )
    if invalid_inventory == "malformed":
        inventory = [valid.model_dump(by_alias=True, mode="json"), {"not": "a run"}]
    elif invalid_inventory == "wrong_owner":
        other = valid.model_copy(update={"invocation_id": "second-run", "workspace_ref": "c" * 64})
        inventory = [valid.model_dump(by_alias=True, mode="json"), other.model_dump(by_alias=True, mode="json")]
    else:
        inventory = [valid.model_dump(by_alias=True, mode="json"), valid.model_dump(by_alias=True, mode="json")]

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
        if request.url.path == "/runs":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=inventory)
        raise AssertionError(request.url)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        with pytest.raises(WorkspaceAssemblyUnavailable):
            await control.reconnect_workspace(endpoint)
        assert control.admission.queued_total == 0
        assert not control.admission._recovered
    finally:
        await control.close()


async def test_reconnect_accepts_terminal_history_from_an_older_config_version() -> None:
    config = _config()

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
        records = [RunStatus(
            invocationId=f"historical-{state}", channel="gitlab-mr-review",
            workspaceRef="a" * 64, sessionRef="b" * 64, runId=f"run-{state}",
            configVersion="f" * 64, deadlineAt=datetime.now(timezone.utc), state=state,
        ).model_dump(by_alias=True, mode="json") for state in ("completed", "failed", "cancelled", "skipped")]
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=records)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        await control.reconnect_workspace(endpoint)
        assert control.admission.queued_total == 0
        assert set(control.finished_runs) == {
            "historical-completed", "historical-failed", "historical-cancelled", "historical-skipped",
        }
        assert control.admission.recovered_run("historical-completed") is None
    finally:
        await control.close()


async def test_assembled_facade_clients_preserve_streaming_timeout_policy() -> None:
    control = await assemble(
        _config(), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
    )
    try:
        for client in (control.model_facade._client, control.mcp_facade._client):
            timeout = client.timeout
            assert timeout.connect == 30.0
            assert timeout.read is None
            assert timeout.write is None
            assert timeout.pool is None
    finally:
        await control.close()


async def test_real_admission_delivery_acks_admission_and_holds_workspace_permit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    started_gate = asyncio.Event()
    start_entered = asyncio.Event()
    first_status_seen = asyncio.Event()
    finish_first = asyncio.Event()
    starts: list[dict] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        path = request.url.path
        if path == "/healthz":
            return _healthy()
        if path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
        if path == "/runs":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=[])
        if path == "/start":
            body = json.loads(request.content)
            starts.append(body)
            if len(starts) == 1:
                start_entered.set()
                await started_gate.wait()
            return httpx.Response(202, headers={"X-ACH-Instance-Id": "pod-1"}, json={
                "invocationId": body["invocationId"], "sessionRef": body["sessionRef"],
                "runId": f"run-{len(starts)}", "configVersion": body["configVersion"],
            })
        if path.startswith("/status/"):
            invocation_id = path.rsplit("/", 1)[1]
            body = next(item for item in starts if item["invocationId"] == invocation_id)
            run_number = starts.index(body) + 1
            if run_number == 1:
                first_status_seen.set()
                state = "completed" if finish_first.is_set() else "running"
            else:
                state = "completed"
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={
                "invocationId": body["invocationId"], "channel": body["channel"],
                "workspaceRef": body["workspaceRef"], "sessionRef": body["sessionRef"],
                "runId": f"run-{run_number}", "configVersion": body["configVersion"],
                "deadlineAt": body["deadlineAt"], "state": state,
            })
        raise AssertionError(f"unexpected mini request {request.url}")

    control = await assemble(
        config,
        environ={"ACH_SANDBOX_KEY": "harness-key", "ACH_SECRET_IDENTITY": "ek-secret",
                 "ACH_SECRET_GITLAB_WEBHOOK": "hook-secret"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    monkeypatch.setenv("ACH_SECRET_GITLAB_WEBHOOK", "hook-secret")
    host, host_task = await _start_host(control)

    from ach_runtime.harness.app import create_app
    app = create_app(control)
    app.state.ready = True
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://control")

    def payload(iid: int, title: str, *, note: bool = False) -> dict:
        body = {
            "object_kind": "note" if note else "merge_request",
        "project": {"id": 77, "path_with_namespace": "team/project"},
        "user": {"username": "juancarlos.moreno"},
            "object_attributes": {"iid": iid, "title": title},
            "title": title,
        }
        if note:
            body["object_attributes"].update({"noteable_type": "MergeRequest", "note": title})
            body["merge_request"] = {"iid": iid}
        return body

    async def post(event_id: str, body: dict) -> httpx.Response:
        return await client.post(
            "/channels/gitlab-mr-review/events",
            headers={"X-Gitlab-Event-UUID": event_id, "X-Gitlab-Token": "hook-secret"}, json=body,
        )

    try:
        first = asyncio.create_task(post("delivery-1", payload(4, "first")))
        try:
            await asyncio.wait_for(start_entered.wait(), timeout=10)
        except TimeoutError:
            if first.done():
                response = first.result()
                pytest.fail(f"ingress returned before Start: {response.status_code} {response.text}")
            pytest.fail(
                f"Start was not reached: queued={control.admission.queued_total}, "
                f"tickets={len(control.admission._tickets)}, active={control.manager._active}, "
                f"errors={control.manager._errors}"
            )
        first_response = await asyncio.wait_for(first, 1)
        assert first_response.status_code == 202
        assert not next(iter(control.admission._tickets.values())).started.done()
        started_gate.set()
        await first_status_seen.wait()

        duplicate = await post("delivery-1", payload(4, "first"))
        assert duplicate.status_code == 202
        successor = asyncio.create_task(post("delivery-2", payload(4, "successor", note=True)))
        competitor = asyncio.create_task(post("delivery-3", payload(5, "competitor")))
        await asyncio.sleep(0.05)
        assert (await asyncio.wait_for(successor, 1)).status_code == 202
        assert (await asyncio.wait_for(competitor, 1)).status_code == 202
        assert len(starts) == 1

        finish_first.set()
        assert (await successor).status_code == 202
        assert (await competitor).status_code == 202
        tickets = list(control.admission._tickets.values())
        await asyncio.wait_for(asyncio.gather(*(ticket.started for ticket in tickets)), 5)
        assert len(starts) == 3
        assert starts[0]["prompt"].startswith("Review first")
        assert any("Review successor" in item["prompt"] for item in starts)
        assert any("Review competitor" in item["prompt"] for item in starts)
        for _ in range(50):
            if control.admission.queued_total == 0:
                break
            await asyncio.sleep(0.02)
        assert control.admission.queued_total == 0
    finally:
        finish_first.set()
        await client.aclose()
        await _stop_host(host, host_task)
        await control.close()


@pytest.mark.parametrize(
    ("terminal_state", "terminal_text"),
    [("completed", "native reply"), ("failed", "provider unavailable")],
)
async def test_mounted_a2a_uses_real_admission_delivery_and_retained_get_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_state: str, terminal_text: str,
) -> None:
    from ach_runtime.channels.a2a import A2A_FAILURE_INSTRUCTIONS, A2A_OUTPUT_INSTRUCTIONS, A2A_PROGRESS_INSTRUCTIONS
    from ach_runtime.harness.app import create_app

    config = _a2a_config()
    monkeypatch.setenv("A2A_TOKEN", "a2a-secret")
    start_entered = asyncio.Event()
    release_started = asyncio.Event()
    status_seen = asyncio.Event()
    start_requests: list[dict] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        path = request.url.path
        instance_id = request.headers.get("x-ach-instance-id", "pod-1")
        headers = {"X-ACH-Instance-Id": instance_id}
        if path == "/healthz":
            return _healthy(instance_id)
        if path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers=headers,
                                  json={"configVersion": body["public"]["configVersion"]})
        if path == "/readyz":
            return httpx.Response(200, headers=headers, json={"ready": True})
        if path == "/runs":
            return httpx.Response(200, headers=headers, json=[])
        if path == "/start":
            body = json.loads(request.content)
            start_requests.append(body)
            start_entered.set()
            await release_started.wait()
            return httpx.Response(202, headers=headers, json={
                "invocationId": body["invocationId"], "sessionRef": body["sessionRef"],
                "runId": "run-a2a", "configVersion": body["configVersion"],
            })
        if path.startswith("/status/"):
            invocation_id = path.rsplit("/", 1)[1]
            body = start_requests[0]
            status_seen.set()
            return httpx.Response(200, headers=headers, json={
                "invocationId": invocation_id, "channel": body["channel"],
                "workspaceRef": body["workspaceRef"], "sessionRef": body["sessionRef"],
                "runId": "run-a2a", "configVersion": body["configVersion"],
                "deadlineAt": body["deadlineAt"], "state": terminal_state,
                "error": terminal_text if terminal_state == "failed" else None,
                "result": {"text": '{"action":"a2a_reply","text":"native reply"}'}
                if terminal_state == "completed" else None,
            })
        raise AssertionError(f"unexpected mini request {request.method} {path}")

    control = await assemble(
        config,
        environ={"ACH_SANDBOX_KEY": "harness-key", "ACH_SECRET_IDENTITY": "ek-secret"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(mini),
    )
    host, host_task = await _start_host(control)

    app = create_app(control)
    app.state.ready = True
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://control")
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
            "message": {
                "messageId": "message-a2a", "contextId": "conversation-a2a",
                "role": "ROLE_USER", "parts": [{"text": "hello to native"}],
            },
            "configuration": {"returnImmediately": True},
        },
    }
    auth = {"x-a2a-custom-api-key": "a2a-secret", "a2a-version": "1.0"}
    request_task: asyncio.Task[httpx.Response] | None = None
    try:
        request_task = asyncio.create_task(client.post("/a2a/a2a-review/", json=payload, headers=auth))
        await asyncio.wait_for(start_entered.wait(), timeout=10)
        ticket = next(iter(control.admission._tickets.values()))
        assert not ticket.started.done()
        assert not request_task.done(), "SDK must not observe a working task before Started"
        assert len(start_requests) == 1
        assert not status_seen.is_set()

        release_started.set()
        send_response = await asyncio.wait_for(request_task, timeout=10)
        assert send_response.status_code == 200, send_response.text
        response_body = send_response.json()
        sdk_task = response_body["result"]["task"]
        assert sdk_task["status"]["state"] == "TASK_STATE_WORKING"
        assert sdk_task["id"]
        assert sdk_task["contextId"] == "conversation-a2a"
        await ticket.started
        await ticket.completed
        await asyncio.wait_for(status_seen.wait(), timeout=5)

        assert len(start_requests) == 1
        assert start_requests[0]["prompt"] == (
            "hello to native\n\n## Memory\n\nUnavailable (no endpoint).\n\n"
            + A2A_PROGRESS_INSTRUCTIONS + "\n\n" + A2A_FAILURE_INSTRUCTIONS + "\n\n" + A2A_OUTPUT_INSTRUCTIONS
        )
        expected_state = "TASK_STATE_COMPLETED" if terminal_state == "completed" else "TASK_STATE_FAILED"
        saved_task = None
        for _ in range(100):
            get_response = await client.get(f"/a2a/a2a-review/tasks/{sdk_task['id']}", headers=auth)
            assert get_response.status_code == 200, get_response.text
            saved_task = get_response.json()
            if saved_task["status"]["state"] == expected_state:
                break
            await asyncio.sleep(0.01)
        assert saved_task is not None
        assert saved_task["id"] == sdk_task["id"]
        assert saved_task["contextId"] == sdk_task["contextId"]
        assert saved_task["status"]["state"] == expected_state
        expected_text = terminal_text
        assert saved_task["status"]["message"]["parts"][0]["text"] == expected_text
    finally:
        release_started.set()
        if request_task is not None and not request_task.done():
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        await client.aclose()
        await _stop_host(host, host_task)
        await control.close()


async def test_harness_prepares_file_prompt_before_workspace_hydration() -> None:
    from ach_runtime.config.schema import SystemFile
    config = _config()
    config.prompt.system = SystemFile(type="file", file="system.md")
    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/configure":
            data = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"configVersion": data["public"]["configVersion"]})
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
    control = await assemble(config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
                             ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini))
    routed = RoutedEvent(Event("unresolved", "gitlab-mr-review", "merge_request", "gitlab"), "w", "s")
    ticket = AdmissionTicket("i", config.agent.namespace, config.agent.uid, "a"*64, "b"*64, routed,
                             datetime.now(timezone.utc), asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future())
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a"*64), "workspace", "pod-1", "http://mini")
    try:
        request = await control.prepare(ticket, endpoint)
        assert request.config_version == control.public.config_version
        assert request.deadline_at == ticket.deadline_at
        assert ticket.invocation_id in control._prepared
    finally:
        await control.close()


async def test_harness_hydrates_prompt_tar_before_real_mini_engine_start(monkeypatch, tmp_path: Path) -> None:
    import io
    import tarfile

    from ach_runtime.config.schema import SystemAch
    from ach_runtime.engine.base import EngineReceipt
    from ach_runtime.execution.auth import create_authenticated_app
    from ach_runtime.execution.service import ExecutionService
    from ach_runtime.execution.sessions import SessionRegistry
    from ach_runtime.harness.delivery import DeliveryError
    from ach_runtime.harness.hydrate import ContextItem

    def archive(files: dict[str, bytes]) -> bytes:
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as tar:
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        return payload.getvalue()

    config = _config()
    config.prompt.system = SystemAch(type="ach", ach="review", file="system.md")
    payloads = {
        "https://ach.example/prompt": archive({"system.md": b"ACH system prompt \xe2\x9c\x93"}),
        "https://ach.example/skill": archive({"demo/SKILL.md": b"skill content"}),
    }

    async def ach(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/platform/hydrate":
            return httpx.Response(200, json={
                "environment": "engineering-prod",
                "runtime": {"models": [{"id": "gemini.gemini-flash-latest", "endpoint": "https://model.example/v1"}],
                            "mcpServers": [], "a2aAgents": []},
                "context": {"skills": [], "prompts": [], "artifacts": []},
            })
        if request.url.path == "/v2/model/info":
            return httpx.Response(200, json={"data": []})
        raise AssertionError(request.url)

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "credential-must-not-cross-tar"},
        ach_transport=httpx.MockTransport(ach), mini_transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    control.catalog = type(control.catalog)(
        control.catalog.environment, control.catalog.model, control.catalog.mcp_servers,
        (ContextItem(name="demo", id="skill", downloadUrl="https://ach.example/skill"),),
        (ContextItem(name="review", id="prompt", downloadUrl="https://ach.example/prompt"),),
        control.catalog.artifacts,
    )

    class RecordingEngine:
        family = "opencode"

        def __init__(self):
            self.invocations = []

        async def start(self, invocation, *, home, scratch, password=None):
            self.invocations.append(invocation)
            return EngineReceipt(native_session_id="native", input_id="input")

        async def wait_settled(self, invocation_id):
            return "completed"

        async def status(self, invocation_id):
            return "completed"

        async def cancel(self, invocation_id, reason, *, _halt_budget=None):
            return None

    engine = RecordingEngine()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = ExecutionService(
        engine=engine, sessions=SessionRegistry(tmp_path / "sessions"), workspace_dir=workspace,
        workspace_ref="a" * 64,
    )
    mini_app = create_authenticated_app(
        service, verify_key=control.verify_key, workspace_name="workspace", instance_id="pod-1",
    )
    hydration_archives: list[bytes] = []

    async def capture_hydration(scope, receive, send):
        async def with_instance_id(message):
            if message["type"] == "http.response.start" and not any(
                name.lower() == b"x-ach-instance-id" for name, _ in message.get("headers", [])
            ):
                message = dict(message)
                message["headers"] = [*message.get("headers", []), (b"x-ach-instance-id", b"pod-1")]
            await send(message)

        if scope.get("type") == "http" and scope.get("path") == "/execution/v1/sandbox/archive/hydration":
            messages = []
            chunks = []
            while True:
                message = await receive()
                messages.append(message)
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    break
            hydration_archives.append(b"".join(chunks))

            async def replay():
                if messages:
                    return messages.pop(0)
                return await receive()

            await mini_app(scope, replay, with_instance_id)
            return
        await mini_app(scope, receive, with_instance_id)

    asgi_transport = httpx.ASGITransport(app=capture_hydration)
    control.mini_client = httpx.AsyncClient(transport=asgi_transport, timeout=10)
    control.delivery.client = httpx.AsyncClient(transport=asgi_transport, timeout=None)
    real_async_client = httpx.AsyncClient

    async def downloads(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-ach-key"] == "credential-must-not-cross-tar"
        return httpx.Response(200, content=payloads[str(request.url)])

    def async_client(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = httpx.MockTransport(downloads)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    routed = RoutedEvent(Event("hydrated", "gitlab-mr-review", "merge_request", "gitlab"), "w", "s")
    deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
    ticket = AdmissionTicket(
        "hydrated-inv", config.agent.namespace, config.agent.uid, "a" * 64, "b" * 64,
        routed, deadline, asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future(),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    async def endpoint_for_ticket(_ticket):
        return endpoint
    control.delivery._endpoint = endpoint_for_ticket
    try:
        control.public.prompt.system.file = "missing.md"
        with pytest.raises(DeliveryError):
            await control.delivery.start(ticket)
        assert not engine.invocations

        control.public.prompt.system.file = "system.md"
        success_event = RoutedEvent(
            Event("hydrated-success", "gitlab-mr-review", "merge_request", "gitlab"), "w", "s"
        )
        success_ticket = AdmissionTicket(
            "hydrated-inv-success", config.agent.namespace, config.agent.uid, "a" * 64, "b" * 64,
            success_event, deadline, asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future(),
        )
        started = await control.delivery.start(success_ticket)
        assert started.config_version == control.public.config_version
        assert started.session_ref == success_ticket.session_ref
        assert len(engine.invocations) == 1
        invocation = engine.invocations[0]
        assert invocation.resolved_system_prompt == "ACH system prompt ✓"
        assert invocation.prompt == (
            f"Review untitled for {config.agent.name}\n\n## Memory\n\nUnavailable (no endpoint)."
        )
        assert control._prepared[success_ticket.invocation_id][1].deadline_at == deadline
        assert len(hydration_archives) == 2
        assert all(b"credential-must-not-cross-tar" not in item for item in hydration_archives)
        assert (workspace / ".ach-state" / "skills" / "demo" / "SKILL.md").read_text() == "skill content"
    finally:
        await control.close()
        await service.close()


async def test_context_files_before_started(monkeypatch) -> None:
    from ach_runtime.harness.hydrate import ContextItem
    seen: list[str] = []
    async def stage(catalog, root, *, excluded_skills, excluded_instructions, client):
        (root / "skills").mkdir(parents=True)
        (root / "skills" / "demo").write_text("skill")
    monkeypatch.setattr("ach_runtime.harness.control.stage_context", stage)
    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        seen.append(request.url.path)
        if request.url.path == "/configure":
            data = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"configVersion": data["public"]["configVersion"]})
        if request.url.path == "/execution/v1/sandbox/archive/hydration":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"status": "imported", "sessionRef": "b"*64})
        if request.url.path == "/start":
            body = json.loads(request.content)
            return httpx.Response(202, headers={"X-ACH-Instance-Id": "pod-1"}, json={
                "invocationId": body["invocationId"], "sessionRef": body["sessionRef"],
                "runId": "run", "configVersion": body["configVersion"]})
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={})
    control = await assemble(_config(), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
                             ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini))
    control.catalog = type(control.catalog)(control.catalog.environment, control.catalog.model, control.catalog.mcp_servers,
                                              (ContextItem(name="demo", id="id", downloadUrl="https://ach/skill"),),
                                              control.catalog.prompts, control.catalog.artifacts)
    routed = RoutedEvent(Event("context-event", "gitlab-mr-review", "merge_request", "gitlab"), "w", "s")
    ticket = AdmissionTicket("context-inv", control.config.agent.namespace, control.config.agent.uid,
                             "a"*64, "b"*64, routed, datetime.now(timezone.utc)+timedelta(seconds=30),
                             asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future())
    endpoint = WorkspaceEndpoint(WorkspaceRef(control.config.agent.namespace, control.config.agent.uid, "a"*64), "workspace", "pod-1", "http://mini")
    async def endpoint_for_ticket(_ticket):
        return endpoint
    control.delivery._endpoint = endpoint_for_ticket
    try:
        await control.delivery.start(ticket)
        assert seen.index("/execution/v1/sandbox/archive/hydration") < seen.index("/start")
    finally:
        await control.close()


async def test_context_download_carries_identity_headers(monkeypatch) -> None:
    # ACH rejects a pk_ (login) credential on /content/* without x-ach-environment.
    from ach_runtime.harness.hydrate import ContextItem
    headers: list[httpx.Headers] = []
    async def stage(catalog, root, *, excluded_skills, excluded_instructions, client):
        headers.append(client.headers)
    monkeypatch.setattr("ach_runtime.harness.control.stage_context", stage)
    control = await assemble(_config(), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
                             ach_transport=httpx.MockTransport(_catalog_handler))
    endpoint = WorkspaceEndpoint(WorkspaceRef(control.config.agent.namespace, control.config.agent.uid, "a"*64),
                                 "workspace", "pod-1", "http://mini")
    try:
        with pytest.raises(Exception):  # the empty staged context fails after the download client is built
            await control._transfer_context(None, endpoint)
        assert headers, "stage_context was not called"
        assert headers[0].get("x-ach-environment") == "engineering-prod"
        assert headers[0].get("x-ach-agent") == control.config.agent.name
    finally:
        await control.close()


async def test_control_close_joins_lifecycle_before_clients() -> None:
    from types import SimpleNamespace

    from ach_runtime.harness.control import Control

    closed = []

    def closer(name):
        async def close():
            closed.append(name)
        return close

    fake = SimpleNamespace(
        _stopping=False,
        begin_stopping=lambda: None,
        _recovery_outcomes={},
        admission=SimpleNamespace(close=closer("admission")),
        lifecycle=SimpleNamespace(close=closer("lifecycle")),
        a2a_facade=None,
        delivery=SimpleNamespace(close=closer("delivery")),
        result_delivery=None,
        local_context=None,
        source=SimpleNamespace(close=lambda: closed.append("source")),
        manager=SimpleNamespace(cancel_adoption=lambda: closed.append("adoption")),
        mini_client=SimpleNamespace(aclose=closer("mini")),
        facade_clients=[SimpleNamespace(aclose=closer("facade"))],
    )
    await Control.close(fake)
    assert closed.index("source") < closed.index("admission"), "pending host long-polls answer 503 first"
    assert closed.index("admission") < closed.index("lifecycle")
    assert closed.index("lifecycle") < min(closed.index("delivery"), closed.index("mini"), closed.index("facade"))


async def test_control_runs_script_ticket_without_workspace_assembly(tmp_path: Path) -> None:
    output = tmp_path / "control-script"
    script = ScriptBlock.model_validate({
        "script": 'printf "%s|%s|%s" "$ACH_EVENT_ID" "${ACH_SESSION_KEY-unset}" "$GITLAB_TOKEN" > "$OUT"',
        "env": {"OUT": str(output)},
        "secretEnv": {"GITLAB_TOKEN": {"env": "SCRIPT_TOKEN"}},
    })
    event = Event(
        "control-delivery", "gitlab-register-hook", "merge_request", "gitlab",
        context={"gitlab": {
            "projectId": "42", "projectPath": "team/service", "mergeRequestIid": "7",
        }},
    )
    ticket = ScriptAdmissionTicket(
        "inv-script", "ach", "3fa0b3b2-9c7a-4e1d-8a2f-6d1c0e9b4a77", event,
        datetime.now(timezone.utc) + timedelta(seconds=10),
        asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future(),
    )
    control = type("ScriptControlFixture", (), {})()
    control.config = type("Config", (), {
        "channels": [type("Channel", (), {"name": event.channel, "type": "webhook-script", "script": script})()],
    })()
    control._private_env = {"PATH": "/bin:/usr/bin", "SCRIPT_TOKEN": "selected-token"}

    result = await Control.run(control, event, ticket)

    assert result is None
    assert ticket.started.done() and ticket.started.exception() is None
    assert output.read_text() == "control-delivery|unset|selected-token"


def _memory_ticket(config, invocation_id: str, *, session_ref: str = "b" * 64) -> AdmissionTicket:
    routed = RoutedEvent(
        Event(invocation_id, "gitlab-mr-review", "merge_request", "gitlab", payload={"title": "fix"}),
        "w", "s",
    )
    return AdmissionTicket(
        invocation_id, config.agent.namespace, config.agent.uid, "a" * 64, session_ref, routed,
        datetime.now(timezone.utc) + timedelta(seconds=30),
        asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future(),
    )


def _memory_endpoint(config) -> WorkspaceEndpoint:
    return WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64), "workspace", "pod-1", "http://mini",
    )


async def _memory_mini(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/sessions":  # the inventory read before a session starts
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json=[])
    if request.url.path == "/configure":
        body = json.loads(request.content)
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                              json={"configVersion": body["public"]["configVersion"]})
    if request.url.path == "/readyz":
        return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"ready": True})
    raise AssertionError(f"unexpected mini request {request.url}")


async def test_assembled_memory_context_reaches_start_and_managed_system_once(
    monkeypatch, tmp_path: Path
) -> None:
    """I7: one `prepare_ach_memory` call per non-script invocation, appended after the
    rendered user prompt; two independent Starts see two independently returned standing
    markers through the same private boot-resolved project/identity/auth; the final
    managed fixture composes persona + `## Memory Tools` + exact TOOLS_SPEC exactly once;
    no credential/header/backend URL ever reaches Start/public/catalog/system."""
    from ach_runtime.engine.config import to_fixture
    from ach_runtime.engine.base import EngineReceipt
    from ach_runtime.execution.auth import create_authenticated_app
    from ach_runtime.execution.service import ExecutionService
    from ach_runtime.execution.sessions import SessionRegistry
    from ach_runtime.facades import _memory_client
    from ach_runtime.facades._memory_client import TOOLS_SPEC

    calls: list[dict[str, object]] = []

    async def fake_call(endpoint, headers, tool, args, *, identity, auth=None):
        calls.append({
            "endpoint": endpoint, "headers": dict(headers), "tool": tool,
            "args": dict(args), "identity": identity, "auth": auth,
        })
        return json.dumps({"text": f"standing-marker-{len(calls)}"})

    monkeypatch.setattr(_memory_client, "call_ach_memory", fake_call)

    config = _config()
    config.memory.ach_memory.endpoint = "https://memory.example/mcp"
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek-value"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(_memory_mini),
    )

    class RecordingEngine:
        family = "opencode"

        def __init__(self) -> None:
            self.invocations: list[object] = []

        async def start(self, invocation, *, home, scratch, password=None):
            self.invocations.append(invocation)
            return EngineReceipt(native_session_id=f"native-{len(self.invocations)}", input_id="input")

        async def wait_settled(self, invocation_id):
            return "completed"

        async def status(self, invocation_id):
            return "completed"

        async def cancel(self, invocation_id, reason, *, _halt_budget=None):
            return None

    engine = RecordingEngine()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = ExecutionService(
        engine=engine, sessions=SessionRegistry(tmp_path / "sessions"), workspace_dir=workspace,
        workspace_ref="a" * 64,
    )
    mini_app = create_authenticated_app(
        service, verify_key=control.verify_key, workspace_name="workspace", instance_id="pod-1",
    )
    asgi_transport = httpx.ASGITransport(app=mini_app)
    control.mini_client = httpx.AsyncClient(transport=asgi_transport, timeout=10)
    control.delivery.client = httpx.AsyncClient(transport=asgi_transport, timeout=None)
    endpoint = _memory_endpoint(config)

    async def endpoint_for_ticket(_ticket):
        return endpoint

    control.delivery._endpoint = endpoint_for_ticket
    try:
        await control.delivery.start(_memory_ticket(config, "inv-1", session_ref="b" * 64))
        await control.delivery.start(_memory_ticket(config, "inv-2", session_ref="c" * 64))
        assert len(engine.invocations) == 2
        inv1, inv2 = engine.invocations

        assert "standing-marker-1" in inv1.prompt and "standing-marker-2" in inv2.prompt
        assert inv1.prompt != inv2.prompt
        assert inv1.prompt == "Review fix for gitlab-reviewer\n\n## Memory\n\nstanding-marker-1"

        # Same private boot-resolved project/identity/auth both times.
        assert calls[0]["endpoint"] == calls[1]["endpoint"] == "https://memory.example/mcp"
        assert calls[0]["identity"] is calls[1]["identity"]
        assert calls[0]["headers"] == calls[1]["headers"] == {}
        assert calls[0]["auth"] is calls[1]["auth"] is control.ach_key.auth
        assert calls[0]["args"]["project_slug"] == calls[1]["args"]["project_slug"]
        assert calls[0]["args"]["project_slug"]

        for inv in (inv1, inv2):
            assert inv.catalog["mcp"].get("memory") is not None
            fixture = to_fixture(
                inv.public, managed_agent=inv.managed_agent, catalog=inv.catalog,
                resolved_system_prompt=inv.resolved_system_prompt,
            )
            assert fixture["systemPrompt"].count("## Memory Tools") == 1
            assert fixture["systemPrompt"].endswith(f"## Memory Tools\n{TOOLS_SPEC}")

        public_dump = json.dumps(control.public.model_dump(by_alias=True, mode="json"))
        assert "memory.example" not in public_dump and "ek-value" not in public_dump
        catalog = control._catalog_for(endpoint)
        catalog_dump = json.dumps(catalog)
        assert "memory.example" not in catalog_dump and "ek-value" not in catalog_dump
        assert catalog["memoryToolsSpec"] == TOOLS_SPEC
        assert "ek-value" not in inv1.prompt and "memory.example" not in inv1.prompt
    finally:
        await control.close()


async def test_assembled_memory_absent_and_degraded_match_legacy(monkeypatch) -> None:
    """I7: absent config adds no section/spec/call/availability decision; a missing
    endpoint uses the exact existing no-endpoint note; an unresolved bearer leaves the
    facade absent and follows the copied helper's own load/degraded behavior (no second
    startup probe, no auth value ever in public state); a genuine backend failure yields
    the exact existing unavailable section without failing the run; an empty context
    gives the exact "No standing context yet." text. Active TOOLS_SPEC stays present, and
    the raw backend MCP id stays excluded, in every configured/degraded case."""
    from ach_runtime.config.schema import AchMemoryAuthBearer
    from ach_runtime.facades import _memory_client

    async def succeed(ticket_label: str, config, expected_prompt: str, *, expect_available) -> None:
        control = await assemble(
            config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
            ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(_memory_mini),
        )
        try:
            endpoint = _memory_endpoint(config)
            request = await control.prepare(_memory_ticket(config, ticket_label), endpoint)
            assert request.prompt == expected_prompt
            assert request.memory_available is expect_available
            catalog = control._catalog_for(endpoint)
            if config.memory is None:
                assert "memoryToolsSpec" not in catalog
            else:
                assert catalog["memoryToolsSpec"]  # active TOOLS_SPEC remains present
                assert "ach-memory" not in catalog["mcp"]  # raw backend id stays excluded
        finally:
            await control.close()

    # 1) absent config: no memory block at all.
    absent_config = _config()
    absent_config.memory = None
    await succeed("inv-absent", absent_config, "Review fix for gitlab-reviewer", expect_available=None)

    # 2) configured but endpoint missing: exact legacy no-endpoint note.
    missing_endpoint_config = _config()
    await succeed(
        "inv-missing", missing_endpoint_config,
        "Review fix for gitlab-reviewer\n\n## Memory\n\nUnavailable (no endpoint).",
        expect_available=False,
    )

    # 3) unresolved bearer: facade absent, but prepare still follows the helper's own
    # degraded behavior (no inventing a startup probe, no auth value in public state).
    bearer_config = _config()
    bearer_config.memory.ach_memory.endpoint = "https://memory.example/mcp"
    bearer_config.memory.ach_memory.auth = AchMemoryAuthBearer(
        type="bearer", env="ACH_MEMORY_BEARER_NEVER_SET"
    )

    async def fail_without_headers(endpoint, headers, tool, args, *, identity, auth=None):
        if not headers:
            raise RuntimeError("unauthenticated")
        return json.dumps({"text": "should not be reached"})

    monkeypatch.setattr(_memory_client, "call_ach_memory", fail_without_headers)
    control = await assemble(
        bearer_config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(_memory_mini),
    )
    try:
        assert control.memory_facade is None
    finally:
        await control.close()
    await succeed(
        "inv-bearer", bearer_config,
        "Review fix for gitlab-reviewer\n\n## Memory\n\nUnavailable (context load failed).",
        expect_available=False,
    )

    # 4) backend failure: exact unavailable section, never fails the run.
    failing_config = _config()
    failing_config.memory.ach_memory.endpoint = "https://memory.example/mcp"

    async def fail_call(endpoint, headers, tool, args, *, identity, auth=None):
        raise RuntimeError("backend unreachable")

    monkeypatch.setattr(_memory_client, "call_ach_memory", fail_call)
    await succeed(
        "inv-fail", failing_config,
        "Review fix for gitlab-reviewer\n\n## Memory\n\nUnavailable (context load failed).",
        expect_available=False,
    )

    # 5) empty context: exact "No standing context yet."
    empty_config = _config()
    empty_config.memory.ach_memory.endpoint = "https://memory.example/mcp"

    async def empty_call(endpoint, headers, tool, args, *, identity, auth=None):
        return json.dumps({"text": ""})

    monkeypatch.setattr(_memory_client, "call_ach_memory", empty_call)
    await succeed(
        "inv-empty", empty_config,
        "Review fix for gitlab-reviewer\n\n## Memory\n\nNo standing context yet.",
        expect_available=True,
    )


async def test_concurrent_memory_availability_is_captured_per_start(monkeypatch, tmp_path: Path) -> None:
    """I7: one false and one true Start across two sessions; only the false one lacks
    `catalog.mcp.memory`, both retain their own appropriate user section/spec, and every
    other MCP entry is unchanged either way."""
    from ach_runtime.engine.base import EngineReceipt
    from ach_runtime.execution.auth import create_authenticated_app
    from ach_runtime.execution.service import ExecutionService
    from ach_runtime.execution.sessions import SessionRegistry
    from ach_runtime.facades import _memory_client

    call_count = {"n": 0}

    async def alternating_call(endpoint, headers, tool, args, *, identity, auth=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("backend unreachable for the first Start")
        return json.dumps({"text": "standing context"})

    monkeypatch.setattr(_memory_client, "call_ach_memory", alternating_call)

    config = _config()
    config.memory.ach_memory.endpoint = "https://memory.example/mcp"
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(_memory_mini),
    )

    class RecordingEngine:
        family = "opencode"

        def __init__(self) -> None:
            self.invocations: list[object] = []

        async def start(self, invocation, *, home, scratch, password=None):
            self.invocations.append(invocation)
            return EngineReceipt(native_session_id=f"native-{len(self.invocations)}", input_id="input")

        async def wait_settled(self, invocation_id):
            return "completed"

        async def status(self, invocation_id):
            return "completed"

        async def cancel(self, invocation_id, reason, *, _halt_budget=None):
            return None

    engine = RecordingEngine()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = ExecutionService(
        engine=engine, sessions=SessionRegistry(tmp_path / "sessions"), workspace_dir=workspace,
        workspace_ref="a" * 64,
    )
    mini_app = create_authenticated_app(
        service, verify_key=control.verify_key, workspace_name="workspace", instance_id="pod-1",
    )
    asgi_transport = httpx.ASGITransport(app=mini_app)
    control.mini_client = httpx.AsyncClient(transport=asgi_transport, timeout=10)
    control.delivery.client = httpx.AsyncClient(transport=asgi_transport, timeout=None)
    endpoint = _memory_endpoint(config)

    async def endpoint_for_ticket(_ticket):
        return endpoint

    control.delivery._endpoint = endpoint_for_ticket
    try:
        await control.delivery.start(_memory_ticket(config, "inv-false", session_ref="b" * 64))
        await control.delivery.start(_memory_ticket(config, "inv-true", session_ref="c" * 64))
        assert len(engine.invocations) == 2
        false_inv, true_inv = engine.invocations

        assert false_inv.prompt.endswith("## Memory\n\nUnavailable (context load failed).")
        assert true_inv.prompt.endswith("## Memory\n\nstanding context")

        assert "memory" not in false_inv.catalog["mcp"]
        assert true_inv.catalog["mcp"]["memory"] is not None

        other_servers_false = {k: v for k, v in false_inv.catalog["mcp"].items() if k != "memory"}
        other_servers_true = {k: v for k, v in true_inv.catalog["mcp"].items() if k != "memory"}
        assert other_servers_false == other_servers_true
    finally:
        await control.close()


async def test_start_failure_logs_redacted_reason(monkeypatch, caplog):
    import logging
    from types import SimpleNamespace

    from ach_runtime.harness import control as control_module

    monkeypatch.setattr(control_module, "_alarm", lambda reason, _ticket=None: None)
    secret = "sk-abcdefghijklmnopqrstuvwxyz0123456789"

    class FailingDelivery:
        async def start(self, _ticket):
            raise ConnectionError(
                f"pod unreachable https://user:hunter2@pod.local/x Authorization: Bearer {secret} " + "x " * 400
            )

    control = Control.__new__(Control)
    control.config = SimpleNamespace(channels=[])
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control.delivery = FailingDelivery()
    control._prepared = {"inv-fail": None}
    control.cancel_requested = set()
    ticket = SimpleNamespace(invocation_id="inv-fail", deadline_at=datetime(2999, 1, 1, tzinfo=timezone.utc))
    event = RoutedEvent(Event("evt-fail", "channel", "kind", "source"), "workspace", "session")

    with caplog.at_level(logging.ERROR, logger=control_module.__name__):
        with pytest.raises(ConnectionError):
            await control.run(event, ticket)

    record = next(r for r in caplog.records if r.getMessage().startswith("run start failed"))
    assert record.getMessage().endswith(" (channel channel, event evt-fail)")
    assert record.reason.startswith("ConnectionError: pod unreachable")
    assert "hunter2" not in record.reason and secret not in record.reason
    assert len(record.reason) <= 303


def test_failure_reason_keeps_workspace_name_and_redacts_tokens():
    from ach_runtime.harness.control import _failure_reason
    from ach_runtime.harness.workspaces import WorkspaceConflict

    name = "agent-gitlab-reviewer-0123456789abcdef0123"
    reason = _failure_reason(WorkspaceConflict(f"{name}: the Workspace is already hosted"))
    assert reason == f"WorkspaceConflict: {name}: the Workspace is already hosted"

    short_ek, long_sk = "ek-private", "sk-abcdefghijklmnopqrstuvwxyz0123456789"
    reason = _failure_reason(RuntimeError(f"{name} rejected {short_ek} and {long_sk}"))
    assert name in reason
    assert short_ek not in reason and long_sk not in reason


async def test_start_failure_reason_reaches_real_control_log_output(monkeypatch, capsys):
    """Render through the control process's real path: configure_logging() plus the root
    logger with no handlers (stdlib lastResort), not caplog -- which sees `extra` fields
    that the production output never prints."""
    import logging
    from types import SimpleNamespace

    from ach_runtime.harness import control as control_module
    from ach_runtime.observability.runs import configure_logging

    monkeypatch.setattr(control_module, "_alarm", lambda reason, _ticket=None: None)
    secret = "sk-abcdefghijklmnopqrstuvwxyz0123456789"

    class FailingDelivery:
        async def start(self, _ticket):
            raise ConnectionError(f"pod unreachable Authorization: Bearer {secret}")

    control = Control.__new__(Control)
    control.config = SimpleNamespace(channels=[])
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control.delivery = FailingDelivery()
    control._prepared = {}
    control.cancel_requested = set()
    ticket = SimpleNamespace(invocation_id="inv-fail", deadline_at=datetime(2999, 1, 1, tzinfo=timezone.utc))
    event = RoutedEvent(Event("evt-fail", "channel", "kind", "source"), "workspace", "session")

    root = logging.getLogger()
    saved = root.handlers[:]
    for handler in saved:
        root.removeHandler(handler)
    try:
        configure_logging()
        capsys.readouterr()
        with pytest.raises(ConnectionError):
            await control.run(event, ticket)
    finally:
        root.handlers[:] = saved
    err = capsys.readouterr().err
    assert "run start failed: ConnectionError: pod unreachable" in err
    assert secret not in err


def test_failed_run_reason_reaches_real_control_log_output(monkeypatch, capsys) -> None:
    import logging

    import ach_runtime.observability as observability
    from ach_runtime.config.public import public_config
    from ach_runtime.execution.wire import RunStatus
    from ach_runtime.observability.runs import configure_logging

    config = _config()
    control = Control.__new__(Control)
    control.config = config
    control.public = public_config(config, config.engine.env)
    monkeypatch.setattr(observability, "record_run", lambda _record: None)
    secret = "sk-abcdefghijklmnopqrstuvwxyz0123456789"

    def status(state, error=None):
        return RunStatus(
            invocationId="inv-opaque", channel="tick", workspaceRef="a" * 64, sessionRef="b" * 64,
            runId="run-opaque", configVersion=config.config_version,
            deadlineAt=datetime.now(timezone.utc), state=state, error=error,
        )

    root = logging.getLogger()
    saved = root.handlers[:]
    for handler in saved:
        root.removeHandler(handler)
    try:
        configure_logging()
        capsys.readouterr()
        failed = status("failed", f"sessionStart exited 1: 422 for Bearer {secret} " + "x" * 600)
        control._record_run(failed, failed, failed.run_id, None)
        done = status("completed")
        control._record_run(done, done, done.run_id, None)
    finally:
        root.handlers[:] = saved
    err = capsys.readouterr().err
    assert "run failed: sessionStart exited 1: 422 for" in err
    assert "(channel tick, event None)" in err
    assert secret not in err and "x" * 501 not in err
    assert err.count("run failed") == 1


async def test_observe_run_backs_off_for_long_runs_and_resets_on_state_change(monkeypatch) -> None:
    from ach_runtime.harness import control as control_module

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    now = [datetime(2026, 10, 1, tzinfo=timezone.utc)]
    monkeypatch.setattr(control_module, "_clock", lambda: now[0])
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        if delay > 0:
            sleeps.append(delay)
            now[0] += timedelta(seconds=delay)
        await real_sleep(0)

    monkeypatch.setattr(control_module.asyncio, "sleep", fake_sleep)
    # 23 x preparing (past the 5 s fast window), then a state change, then terminal.
    states = ["preparing"] * 23 + ["running"] * 6 + ["completed"]

    def status_for(state: str) -> RunStatus:
        return RunStatus(
            invocationId="observe-backoff", channel="gitlab-mr-review",
            workspaceRef="a" * 64, sessionRef="b" * 64, runId="run-1",
            configVersion=control.public.config_version,
            deadlineAt=datetime(2026, 10, 1, 1, tzinfo=timezone.utc), state=state,
        )

    async def status(*_args, **_kwargs):
        return status_for(states.pop(0))

    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
        "workspace", "pod-1", "http://mini",
    )
    _publish(control, endpoint)
    control.delivery.status = status
    try:
        result = await control._observe_run(endpoint, status_for("preparing"))
        assert result.state == "completed"
    finally:
        await control.close()
    # 0.25 s for the first 5 s of the run, then back off to at most 1 s.
    assert sleeps[:20] == [0.25] * 20
    assert sleeps[20:23] == [0.5, 1.0, 1.0]
    assert max(sleeps) == 1.0
    # The preparing -> running change resets the cadence to 0.25 s.
    assert sleeps[23] == 0.25


async def test_observe_run_sleep_never_overshoots_the_deadline(monkeypatch) -> None:
    from ach_runtime.harness import control as control_module

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    monkeypatch.setattr(control_module, "_alarm", lambda reason, _ticket=None: None)
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    deadline = start + timedelta(seconds=30.1)
    now = [start]
    monkeypatch.setattr(control_module, "_clock", lambda: now[0])
    sleeps: list[float] = []
    cancels: list[datetime] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        sleeps.append(delay)
        now[0] += timedelta(seconds=delay)
        await real_sleep(0)

    monkeypatch.setattr(control_module.asyncio, "sleep", fake_sleep)

    def status_for(state: str) -> RunStatus:
        return RunStatus(
            invocationId="observe-deadline", channel="gitlab-mr-review",
            workspaceRef="a" * 64, sessionRef="b" * 64, runId="run-1",
            configVersion=control.public.config_version, deadlineAt=deadline, state=state,
        )

    async def status(*_args, **_kwargs):
        return status_for("cancelled" if cancels else "running")

    async def cancel(*_args):
        cancels.append(now[0])

    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
        "workspace", "pod-1", "http://mini",
    )
    _publish(control, endpoint)
    control.delivery.status = status
    control.delivery.cancel = cancel
    try:
        await control._observe_run(endpoint, status_for("running"))
    finally:
        await control.close()
    assert cancels == [deadline]


def _workspace_hook_mini(calls: list[tuple[str, object]], *, hook_status: int = 200):
    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        headers = {"X-ACH-Instance-Id": "pod-1"}
        body = json.loads(request.content) if request.content else None
        calls.append((request.url.path, body))
        if request.url.path == "/configure":
            return httpx.Response(200, headers=headers,
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers=headers, json={})
        if request.url.path.startswith("/workspace/hooks/"):
            if hook_status != 200:
                return httpx.Response(hook_status, headers=headers,
                                      json={"type": "SessionHookFailed", "message": "hook exited 4"})
            return httpx.Response(200, headers=headers, json={"status": "ok"})
        raise AssertionError(f"unexpected mini request {request.url}")
    return mini


def _hook_endpoint(config) -> WorkspaceEndpoint:
    return WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                             "workspace", "pod-1", "http://mini")


async def test_workspace_start_hook_configures_then_runs() -> None:
    config = _config(hooks={"workspaceStart": {"sandbox": {"script": "true", "timeoutSeconds": 30}}})
    calls: list[tuple[str, object]] = []
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(_workspace_hook_mini(calls)),
    )
    try:
        await control.run_workspace_hook(_hook_endpoint(config), "start", restored=True)
        paths = [path for path, _ in calls]
        assert paths == ["/configure", "/readyz", "/workspace/hooks/start"]
        assert calls[-1][1] == {"restored": True}
    finally:
        await control.close()


async def test_workspace_stop_hook_runs_without_configure() -> None:
    config = _config(hooks={"workspaceStop": {"sandbox": {"script": "true"}}})
    calls: list[tuple[str, object]] = []
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(_workspace_hook_mini(calls)),
    )
    try:
        await control.run_workspace_hook(_hook_endpoint(config), "stop")
        assert [path for path, _ in calls] == ["/workspace/hooks/stop"]
    finally:
        await control.close()


async def test_workspace_hook_not_configured_makes_no_call() -> None:
    config = _config()
    calls: list[tuple[str, object]] = []
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(_workspace_hook_mini(calls)),
    )
    try:
        await control.run_workspace_hook(_hook_endpoint(config), "start")
        await control.run_workspace_hook(_hook_endpoint(config), "stop")
        assert calls == []
    finally:
        await control.close()


async def test_workspace_hook_failure_raises() -> None:
    config = _config(hooks={"workspaceStop": {"sandbox": {"script": "exit 4"}}})
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(_workspace_hook_mini([], hook_status=502)),
    )
    try:
        with pytest.raises(WorkspaceAssemblyUnavailable, match="workspaceStop hook failed"):
            await control.run_workspace_hook(_hook_endpoint(config), "stop")
    finally:
        await control.close()


async def test_workspace_hook_gets_the_hook_timeout_and_facade_ownership(monkeypatch) -> None:
    """The hook may call the facades (ach-mcp) while its workspace is not published in
    the manager's active endpoints, and the mini call must not inherit the client's 10 s read timeout."""
    config = _config(hooks={"workspaceStart": {"sandbox": {"script": "true", "timeoutSeconds": 300}}})
    endpoint = _hook_endpoint(config)
    seen: dict[str, object] = {}
    control_ref: list = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        headers = {"X-ACH-Instance-Id": "pod-1"}
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers=headers,
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers=headers, json={})
        seen["timeout"] = request.extensions["timeout"]["read"]
        seen["owned_during_hook"] = await control_ref[0]._owned_live(endpoint.name)
        return httpx.Response(200, headers=headers, json={"status": "ok"})

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    control_ref.append(control)
    try:
        assert control.manager.active_endpoint(endpoint.ref.workspace_ref) is None
        await control.run_workspace_hook(endpoint, "start")
        assert seen == {"timeout": 310, "owned_during_hook": True}
        assert not await control._owned_live(endpoint.name)
    finally:
        await control.close()


@pytest.mark.parametrize("hooks,expected", [
    (None, {"sessionStart", "sessionRestore", "sessionSuspend"}),
    ({"workspaceStop": {"sandbox": {"script": "true"}}},
     {"sessionStart", "sessionRestore", "sessionSuspend", "workspaceStop"}),
])
async def test_configure_payload_stays_readable_by_older_execution_pods(hooks, expected) -> None:
    """A warm workspace pod keeps its older image until it closes and rejects unknown
    /configure keys, so hook keys added later are only sent when set."""
    config = _config(hooks=hooks)
    calls: list[tuple[str, object]] = []
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(_workspace_hook_mini(calls)),
    )
    try:
        await control.configure_workspace(_hook_endpoint(config))
        public = calls[0][1]["public"]
        assert set(public["hooks"]) == expected
        assert "runStart" not in public
        assert "maxStallSeconds" not in public["limits"]
        assert "denyTools" not in public["engine"]
        assert "include" not in public["capability"]["filter"]
        # An execution pod on this version still parses what it receives.
        assert PublicConfig.model_validate(public).config_version == control.public.config_version
    finally:
        await control.close()


async def test_configure_payload_sends_deny_tools_when_set() -> None:
    config = _config()
    config = config.model_copy(
        update={"engine": config.engine.model_copy(update={"deny_tools": ["question"]})}
    )
    calls: list[tuple[str, object]] = []
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
        mini_transport=httpx.MockTransport(_workspace_hook_mini(calls)),
    )
    try:
        await control.configure_workspace(_hook_endpoint(config))
        assert calls[0][1]["public"]["engine"]["denyTools"] == ["question"]
    finally:
        await control.close()


async def test_public_wire_keeps_include_tools_when_set() -> None:
    from ach_runtime.harness.control import _public_wire

    control = await assemble(
        _config(), environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler),
    )
    try:
        capability = control.public.capability
        include = capability.filter.include.model_copy(update={"tools": ["srv.tool"]})
        capability = capability.model_copy(update={
            "filter": capability.filter.model_copy(update={"include": include})})
        public = control.public.model_copy(update={"capability": capability})
        assert _public_wire(public)["capability"]["filter"]["include"] == {"tools": ["srv.tool"]}
    finally:
        await control.close()


async def _reconnect_with_registry(writer: str | None, *, persistence: bool = True) -> list:
    """Reconnect a pod `pod-1` while the S3 registry records `writer` for its workspace."""
    from types import SimpleNamespace

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        headers = {"X-ACH-Instance-Id": "pod-1"}
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers=headers, json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/runs":
            return httpx.Response(200, headers=headers, json=[])
        return httpx.Response(200, headers=headers, json={})

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    restored: list = []

    async def restore_workspace(endpoint) -> None:
        restored.append(endpoint)

    async def current_writer(ref):
        return writer

    control.config = _config(persistence=persistence)
    control.storage = SimpleNamespace(current_writer=current_writer)
    control.lifecycle = SimpleNamespace(
        workspace_state_ref=lambda endpoint: ("workspace", endpoint.ref.workspace_ref),
        restore_workspace=restore_workspace,
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        _publish(control, endpoint)
        await control.reconnect_workspace(endpoint)
        assert restored in ([], [endpoint])
        return restored
    finally:
        control.lifecycle = None
        await control.close()


async def test_reconnect_restores_a_pod_the_harness_did_not_restore() -> None:
    assert len(await _reconnect_with_registry("old-pod")) == 1


async def test_reconnect_keeps_the_pod_it_restored() -> None:
    assert await _reconnect_with_registry("pod-1") == []


async def test_reconnect_without_registry_does_not_restore() -> None:
    assert await _reconnect_with_registry(None) == []
    assert await _reconnect_with_registry("old-pod", persistence=False) == []


async def test_recovered_run_outcome_is_kept_for_the_channel_waiting_on_it() -> None:
    config = _config()
    running = RunStatus(
        invocationId="kept-run", channel="gitlab-mr-review", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId="run-1", configVersion="f" * 64,
        deadlineAt=datetime.now(timezone.utc) + timedelta(minutes=5), state="running",
    )
    done = running.model_copy(update={"state": "completed"})

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":  # the inventory read before a session starts
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        headers = {"X-ACH-Instance-Id": "pod-1"}
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers=headers, json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/runs":
            return httpx.Response(200, headers=headers, json=[running.model_dump(by_alias=True, mode="json")])
        if request.url.path == "/status/kept-run":
            return httpx.Response(200, headers=headers, json=done.model_dump(by_alias=True, mode="json"))
        return httpx.Response(200, headers=headers, json={})

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    endpoint = WorkspaceEndpoint(WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64),
                                 "workspace", "pod-1", "http://mini")
    try:
        _publish(control, endpoint)
        await control.reconnect_workspace(endpoint)
        recovered = control.admission.recovered_run("kept-run")
        assert recovered is not None
        await asyncio.wait_for(recovered.completed, 5)
        assert control.finished_runs["kept-run"].state == "completed"
    finally:
        await control.close()


async def test_a_run_cancelled_while_queued_never_reaches_its_workspace():
    from types import SimpleNamespace

    class NoDelivery:
        async def start(self, _ticket):
            raise AssertionError("a cancelled run must not start")

    control = Control.__new__(Control)
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control.delivery = NoDelivery()
    control.cancel_requested = {"inv-queued"}
    ticket = SimpleNamespace(invocation_id="inv-queued", deadline_at=datetime(2030, 1, 1, tzinfo=timezone.utc))
    event = RoutedEvent(Event("evt-queued", "channel", "kind", "source"), "workspace", "session")

    with pytest.raises(RuntimeError, match="cancelled by the caller"):
        await control.run(event, ticket)
    assert control.cancel_requested == set()


@pytest.mark.parametrize("raises", [False, True])
async def test_run_delivers_the_result_of_a_channel_with_delivery(raises, monkeypatch):
    from types import SimpleNamespace

    from ach_runtime.harness.result_delivery import ResultDelivery

    posts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return httpx.Response(204)

    async def fake_run(_self, _event, _ticket):
        if raises:
            raise RuntimeError("sandbox did not start")
        return SimpleNamespace(channel="alerts", state="completed", result={"text": "done"}, error=None)

    control = Control.__new__(Control)
    control._retrying = set()
    control._recovery_outcomes = {}
    control.runs_outlive_control = False
    control._stopping = False
    monkeypatch.setattr(Control, "run", fake_run)
    control.result_delivery = ResultDelivery(
        {"alerts": ("https://hooks.example.com/r", {})},
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    event = RoutedEvent(Event("evt-d", "alerts", "kind", "source"), "workspace", "session")
    ticket = SimpleNamespace(invocation_id="inv-d")

    if raises:
        with pytest.raises(RuntimeError):
            await control.run_and_deliver(event, ticket)
    else:
        await control.run_and_deliver(event, ticket)
    await control.result_delivery.close()

    assert posts == [{
        "invocation_id": "inv-d", "channel": "alerts",
        "state": "failed" if raises else "completed",
        "text": None if raises else "done",
        "error": "RuntimeError: sandbox did not start" if raises else None,
    }]


def _openai_config():
    wire = json.loads((Path(__file__).parents[1] / "config/fixtures/pr-review-runtime.json").read_text())
    wire["workspace"]["persistence"] = {"type": "none"}
    wire["artifacts"]["enabled"] = False
    wire["channels"] = [{"name": "chat", "type": "openai", "openai": {"auth": {"env": "CHAT_KEY"}}}]
    wire["configVersion"] = compute_config_version(wire)
    return parse_config(wire)


async def test_openai_prepare_publishes_attachments_and_asks_streams_for_progress() -> None:
    from types import SimpleNamespace

    from ach_runtime.channels.openai import OPENAI_PROGRESS_INSTRUCTIONS

    config = _openai_config()

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"},
                                  json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/readyz":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": "pod-1"}, json={"ready": True})
        raise AssertionError(f"unexpected mini request {request.url}")

    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    stored = []

    async def create_artifact(owner, producer, idempotency_key, stream, *, mime, name, policy):
        data = b"".join([part async for part in stream])
        stored.append((owner.workspace_ref, producer.invocation_id, idempotency_key, name, mime, data))
        return SimpleNamespace(artifact_id="art-1", metadata=SimpleNamespace(size=len(data)))

    control.storage = SimpleNamespace(create_artifact=create_artifact)
    event = Event(
        event_id="openai:1", channel="chat", type="openai", source="openai",
        payload={"text": "summarise", "attachments": [{"name": "a.pdf", "mime": "application/pdf", "data": b"hello"}]},
        context={"openai": {"conversation": "c1", "stream": True}},
    )

    def ticket_for(invocation_id: str, event: Event) -> AdmissionTicket:
        return AdmissionTicket(
            invocation_id, config.agent.namespace, config.agent.uid, "a" * 64, "b" * 64,
            route(event, config.channels[0]), datetime.now(timezone.utc) + timedelta(minutes=1),
            asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future(),
        )

    ticket = ticket_for("inv-openai", event)
    endpoint = WorkspaceEndpoint(
        WorkspaceRef(config.agent.namespace, config.agent.uid, "a" * 64), "workspace", "pod-1", "http://mini",
    )
    try:
        request = await control.prepare(ticket, endpoint)
        assert stored == [("a" * 64, "inv-openai", "inv-openai:0", "a.pdf", "application/pdf", b"hello")]
        assert request.prompt.startswith(
            "summarise\n\n<attachments>\n"
            "The user attached these files. Read one with the `read_artifact` tool and its artifact_id.\n"
            "- a.pdf (application/pdf, 5 bytes): artifact_id art-1\n</attachments>"
        )
        assert request.prompt.endswith(OPENAI_PROGRESS_INSTRUCTIONS)
        assert request.inform_user is True
        assert "attachments" not in event.payload  # the retained event holds no file bytes
        again = await control.prepare(ticket, endpoint)
        assert len(stored) == 1 and again.prompt == request.prompt
        plain = await control.prepare(ticket_for("inv-plain", Event(
            event_id="openai:2", channel="chat", type="openai", source="openai", payload={"text": "hi"},
            context={"openai": {"conversation": "c2", "stream": False}})), endpoint)
        assert OPENAI_PROGRESS_INSTRUCTIONS not in plain.prompt and plain.inform_user is False
    finally:
        await control.close()


def test_local_skills_replace_a_downloaded_skill_of_the_same_name(tmp_path) -> None:
    from ach_runtime.harness.control import _overlay_skills

    base, root, local = tmp_path / "base", tmp_path / "root", tmp_path / "local"
    for folder, text in ((base / "skills" / "a", "old a"), (base / "skills" / "b", "b"), (local / "a", "new a")):
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text)
    (base / "skills" / "a" / "stale.md").write_text("gone")
    root.mkdir()
    _overlay_skills(base, root, {"a": local / "a"})
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*.md")) == ["skills/a/SKILL.md", "skills/b/SKILL.md"]
    assert (root / "skills" / "a" / "SKILL.md").read_text() == "new a"


async def _control(config):
    return await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(_memory_mini),
    )


def _retry_harness(control, monkeypatch, outcomes: list):
    """One fake Start per attempt; `outcomes` is what each attempt's observation does."""
    endpoint = _memory_endpoint(control.config)
    prompts: list[tuple[str, str | None]] = []

    async def start(ticket):
        request = await control._prepare(ticket, endpoint)
        prompts.append((request.prompt, request.recovery_of))
        return Started(invocationId=ticket.invocation_id, sessionRef=ticket.session_ref,
                       runId=f"run-{len(prompts)}", configVersion=control.public.config_version)

    async def observe(self, endpoint, expected, **_kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(control.delivery, "start", start)
    monkeypatch.setattr(Control, "_observe_run", observe)
    return prompts


async def test_a_lost_run_is_retried_once_with_the_notice(monkeypatch) -> None:
    from ach_runtime.harness.admission import WorkspaceOwnerLost
    from ach_runtime.harness.control import RETRY_NOTICE

    control = await _control(_config())
    ticket = _memory_ticket(control.config, "inv-retry")
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)
    prompts = _retry_harness(control, monkeypatch, [WorkspaceOwnerLost("lost"), completed])
    control.failures[ticket.invocation_id] = "x"
    try:
        assert await control.run(ticket.routed_event, ticket) is completed
        assert [recovery_of for _, recovery_of in prompts] == [None, ticket.invocation_id]
        assert RETRY_NOTICE not in prompts[0][0] and RETRY_NOTICE in prompts[1][0]
        assert ticket.started.done() and ticket.started.exception() is None
        assert ticket.invocation_id not in control._retrying
        assert ticket.invocation_id not in control.failures
    finally:
        await control.close()


async def test_a_second_loss_is_final(monkeypatch) -> None:
    from ach_runtime.harness.admission import WorkspaceOwnerLost

    control = await _control(_config())
    ticket = _memory_ticket(control.config, "inv-twice")
    prompts = _retry_harness(control, monkeypatch, [WorkspaceOwnerLost("lost"), WorkspaceOwnerLost("lost")])
    try:
        with pytest.raises(WorkspaceOwnerLost):
            await control.run(ticket.routed_event, ticket)
        assert len(prompts) == 2
        assert ticket.invocation_id not in control._retrying
    finally:
        await control.close()


@pytest.mark.parametrize("case", ["opted_out", "cancelled", "deadline_passed", "resume_event", "stopping"])
async def test_no_retry(case, monkeypatch) -> None:
    from dataclasses import replace

    from ach_runtime.harness.admission import WorkspaceOwnerLost
    from ach_runtime.harness.control import RESUME_EVENT_TYPE

    control = await _control(_config(retry_lost_runs=case != "opted_out"))
    ticket = _memory_ticket(control.config, f"inv-{case}")
    if case == "deadline_passed":
        ticket = replace(ticket, deadline_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    if case == "resume_event":
        routed = ticket.routed_event
        resume = replace(routed.event, type=RESUME_EVENT_TYPE, payload={"text": "continue", "recoveryOf": "inv-0"})
        ticket = replace(ticket, routed_event=replace(routed, event=resume))
    lost = WorkspaceOwnerLost("lost", cancelled=case == "cancelled")
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)
    prompts = _retry_harness(control, monkeypatch, [lost, completed])
    control._stopping = case == "stopping"
    try:
        with pytest.raises(WorkspaceOwnerLost):
            await control.run(ticket.routed_event, ticket)
        assert len(prompts) == 1
    finally:
        await control.close()


async def test_a_completed_run_after_an_ambiguous_start_marks_the_ticket_started(monkeypatch) -> None:
    from ach_runtime.harness.delivery import StartOutcomeUnknown

    control = await _control(_config())
    ticket = _memory_ticket(control.config, "inv-ambiguous")
    endpoint = _memory_endpoint(control.config)
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)

    async def start(ticket):
        control._prepared[ticket.invocation_id] = (endpoint, await control._prepare(ticket, endpoint))
        raise StartOutcomeUnknown("start outcome unknown")

    async def observe(self, endpoint, expected, **_kwargs):
        return completed

    monkeypatch.setattr(control.delivery, "start", start)
    monkeypatch.setattr(Control, "_observe_run", observe)
    try:
        assert await control.run(ticket.routed_event, ticket) is completed
        assert ticket.started.done() and ticket.started.exception() is None
    finally:
        await control.close()


def _stopping_harness(control, monkeypatch, *, stop_during_read: bool = False):
    """`run` observes a completed run (or raises for `inv-raises`); returns the reads and the sends."""
    endpoint = _memory_endpoint(control.config)
    _publish(control, endpoint)
    terminal = _observed_run(control, state="completed")
    observes: list[dict] = []

    async def status(_endpoint, _invocation_id, **kwargs):
        observes.append(kwargs)
        if stop_during_read:
            control._stopping = True
        return terminal

    async def fake_run(self, event, ticket):
        if ticket.invocation_id == "inv-raises":
            raise RuntimeError("lost")
        return await self._observe_run(endpoint, terminal)

    monkeypatch.setattr(control.delivery, "status", status)
    monkeypatch.setattr(Control, "run", fake_run)
    control.result_delivery = _RecordingDelivery()
    return observes, control.result_delivery.sends


@pytest.mark.parametrize("outlive", [True, False])
async def test_a_stopping_control_delivers_what_no_later_control_will(outlive, monkeypatch) -> None:
    control = await _control(_config())
    observes, sends = _stopping_harness(control, monkeypatch)
    control.runs_outlive_control = outlive
    control._stopping = True
    try:
        ticket = _memory_ticket(control.config, "inv-stopping")
        assert (await control.run_and_deliver(ticket.routed_event, ticket)).state == "completed"
        raising = _memory_ticket(control.config, "inv-raises")
        with pytest.raises(RuntimeError):
            await control.run_and_deliver(raising.routed_event, raising)
        assert observes == [{"observe": not outlive}]
        # A failure leaves no record on any unit: it is delivered either way.
        assert [send[1] for send in sends] == (["inv-raises"] if outlive else ["inv-stopping", "inv-raises"])
    finally:
        await control.close()


async def test_a_stop_during_an_observing_read_still_delivers(monkeypatch) -> None:
    control = await _control(_config())
    observes, sends = _stopping_harness(control, monkeypatch, stop_during_read=True)
    control.runs_outlive_control = True
    try:
        ticket = _memory_ticket(control.config, "inv-race")
        assert (await control.run_and_deliver(ticket.routed_event, ticket)).observed
        assert observes == [{"observe": True}]
        assert [send[1] for send in sends] == ["inv-race"]
    finally:
        await control.close()


async def test_a_recovery_that_raises_is_logged(caplog) -> None:
    import logging

    import ach_runtime.harness.control as control_module

    control = await _control(_config())

    async def broken():
        raise RuntimeError("settle broke")

    try:
        with caplog.at_level(logging.WARNING, logger=control_module.__name__):
            control._track("inv-broken", broken())
            await asyncio.gather(control._recovery_outcomes["inv-broken"], return_exceptions=True)
            await asyncio.sleep(0)
        assert "inv-broken" in caplog.text and "settle broke" in caplog.text
    finally:
        await control.close()


def _adopted(control, *, state="failed", error=None, recovery_of=None, observed=False, invocation_id="adopted",
             engine_failed=True):
    return RunStatus(
        invocationId=invocation_id, channel="gitlab-mr-review",
        workspaceRef="a" * 64, sessionRef="b" * 64, runId="run-1",
        configVersion=control.public.config_version,
        deadlineAt=datetime.now(timezone.utc) + timedelta(minutes=1), state=state, error=error,
        workspaceKey="w", sessionKey="s", recoveryOf=recovery_of, observed=observed,
        engineFailed=engine_failed and state == "failed",
    )


class _RecordingDelivery:
    def __init__(self) -> None:
        self.sends: list[tuple] = []

    def send(self, *args) -> None:
        self.sends.append(args)

    async def close(self) -> None:
        return None


def _resume_admit(control, monkeypatch, outcome):
    """Patch admission to record each resume and complete it with `outcome` (or raise it)."""
    calls: list[tuple[RoutedEvent, dict]] = []

    def admit(routed, **kwargs):
        calls.append((routed, kwargs))
        if isinstance(outcome, BaseException):
            raise outcome
        ticket = _memory_ticket(control.config, "resume-run")
        ticket.completed.set_result(outcome)
        return ticket

    monkeypatch.setattr(control.admission, "admit", admit)
    return calls


async def test_an_engine_failure_is_resumed_once_on_a_webhook_channel(monkeypatch) -> None:
    from ach_runtime.harness.control import RESUME_EVENT_TYPE, RESUME_PROMPT

    control = await _control(_config())
    resumed = _adopted(control, state="completed", invocation_id="resume-run")
    calls = _resume_admit(control, monkeypatch, resumed)
    control.result_delivery = _RecordingDelivery()
    try:
        assert await control._settle(_adopted(control)) is resumed
        [(routed, kwargs)] = calls
        assert (routed.workspace_key, routed.session_key) == ("w", "s")
        assert routed.event.type == RESUME_EVENT_TYPE
        assert routed.event.payload == {"text": RESUME_PROMPT, "recoveryOf": "adopted"}
        assert routed.event.event_id == "resume:adopted"
        assert kwargs == {"rate_limited": False}
        assert control.result_delivery.sends == [("gitlab-mr-review", "adopted", resumed, None)]
    finally:
        await control.close()


async def test_an_engine_failure_carrying_its_error_is_resumed(monkeypatch) -> None:
    control = await _control(_config())
    resumed = _adopted(control, state="completed", invocation_id="resume-run")
    calls = _resume_admit(control, monkeypatch, resumed)
    control.result_delivery = _RecordingDelivery()
    try:
        assert await control._settle(_adopted(control, error="Budget has been exceeded!")) is resumed
        assert len(calls) == 1
    finally:
        await control.close()


@pytest.mark.parametrize("change", [
    {"error": "deadline expired", "engine_failed": False},
    {"error": "stalled: no engine progress for 300s", "engine_failed": False},
    {"recovery_of": "inv-0"},
    {"state": "completed"},
    {"state": "cancelled"},
])
async def test_not_resumed(change, monkeypatch) -> None:
    control = await _control(_config())
    calls = _resume_admit(control, monkeypatch, _adopted(control, state="completed"))
    control.result_delivery = _RecordingDelivery()
    status = _adopted(control, **change)
    try:
        assert await control._settle(status) is status
        assert calls == []
        delivered_as = status.recovery_of or "adopted"
        assert control.result_delivery.sends == [("gitlab-mr-review", delivered_as, status, None)]
    finally:
        await control.close()


async def test_not_resumed_when_the_channel_opts_out(monkeypatch) -> None:
    control = await _control(_config(retry_lost_runs=False))
    calls = _resume_admit(control, monkeypatch, _adopted(control, state="completed"))
    status = _adopted(control)
    try:
        assert await control._settle(status) is status
        assert calls == []
    finally:
        await control.close()


async def test_a_stopping_control_neither_resumes_nor_delivers(monkeypatch) -> None:
    control = await _control(_config())
    calls = _resume_admit(control, monkeypatch, _adopted(control, state="completed"))
    control.result_delivery = _RecordingDelivery()
    control.runs_outlive_control = True
    control._stopping = True
    status = _adopted(control)
    try:
        assert await control._settle(status) is status
        assert calls == []
        assert control.result_delivery.sends == []
    finally:
        await control.close()


async def test_a_stopping_control_delivers_an_outcome_its_own_read_marked(monkeypatch) -> None:
    control = await _control(_config())
    calls = _resume_admit(control, monkeypatch, _adopted(control, state="completed"))
    control.result_delivery = _RecordingDelivery()
    control.runs_outlive_control = True
    control._stopping = True
    status = _adopted(control, observed=True)
    try:
        assert await control._settle(status) is status
        assert calls == []
        assert control.result_delivery.sends == [("gitlab-mr-review", "adopted", status, None)]
    finally:
        await control.close()


async def test_a_resume_read_while_stopping_is_delivered_once_under_the_original_id(monkeypatch) -> None:
    control = await _control(_config())
    resumed = _adopted(control, state="completed", invocation_id="resume-run", observed=True)
    _resume_admit(control, monkeypatch, resumed)
    plain_admit = control.admission.admit

    def admit(routed, **kwargs):
        control._stopping = True
        return plain_admit(routed, **kwargs)

    monkeypatch.setattr(control.admission, "admit", admit)
    control.result_delivery = _RecordingDelivery()
    control.runs_outlive_control = True
    try:
        assert await control._settle(_adopted(control)) is resumed
        assert control.result_delivery.sends == [("gitlab-mr-review", "adopted", resumed, None)]
    finally:
        await control.close()


async def test_a_run_tracked_twice_settles_once(monkeypatch) -> None:
    control = await _control(_config())
    settled: list[str] = []

    async def settle(self, status):
        settled.append(status.invocation_id)
        return status

    monkeypatch.setattr(Control, "_settle", settle)
    status = _adopted(control)
    try:
        control._track("adopted", control._settle(status))
        first = control._recovery_outcomes["adopted"]
        control._track("adopted", control._settle(status))
        assert control._recovery_outcomes["adopted"] is first
        assert await first is status
        assert settled == ["adopted"]
    finally:
        await control.close()


@pytest.mark.parametrize("state", ["completed", "failed"])
async def test_a_resume_settled_by_a_later_control_delivers_under_the_original_invocation(state, monkeypatch) -> None:
    control = await _control(_config())
    calls = _resume_admit(control, monkeypatch, _adopted(control, state="completed"))
    control.result_delivery = _RecordingDelivery()
    resumed = _adopted(control, state=state, recovery_of="original", invocation_id="resume-run")
    try:
        assert await control._settle(resumed) is resumed
        assert calls == []
        assert control.result_delivery.sends == [("gitlab-mr-review", "original", resumed, None)]
    finally:
        await control.close()


async def test_a_failed_admit_keeps_the_known_outcome(monkeypatch) -> None:
    from ach_runtime.harness.admission import AdmissionQueueFullError

    control = await _control(_config())
    calls = _resume_admit(control, monkeypatch, AdmissionQueueFullError("full"))
    status = _adopted(control)
    try:
        assert await control._settle(status) is status
        assert len(calls) == 1
    finally:
        await control.close()


def _resume_ticket(config) -> AdmissionTicket:
    from ach_runtime.harness.control import RESUME_EVENT_TYPE, RESUME_PROMPT

    routed = RoutedEvent(
        Event("resume:x", "gitlab-mr-review", RESUME_EVENT_TYPE, "harness", payload={"text": RESUME_PROMPT, "recoveryOf": "x"}),
        "w", "s",
    )
    return AdmissionTicket(
        "inv-resume", config.agent.namespace, config.agent.uid, "a" * 64, "b" * 64, routed,
        datetime.now(timezone.utc) + timedelta(seconds=30),
        asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future(),
    )


async def test_the_resume_prompt_skips_the_channel_template() -> None:
    from ach_runtime.harness.control import RESUME_PROMPT

    control = await _control(_config())
    try:
        request = await control._prepare(_resume_ticket(control.config), _memory_endpoint(control.config))
        assert request.prompt.startswith(RESUME_PROMPT)
        assert request.recovery_of == "x"
    finally:
        await control.close()


async def test_a_resume_runs_no_control_hook(monkeypatch) -> None:
    from ach_runtime.harness.control import RESUME_PROMPT

    control = await _control(_hook_config({"control": {"script": "exit 1"}}))

    async def hook(*_args, **_kwargs):
        raise AssertionError("a resume runs no runStart")

    monkeypatch.setattr("ach_runtime.harness.control.run_control_hook", hook)
    ticket = _resume_ticket(control.config)
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)
    prompts = _retry_harness(control, monkeypatch, [completed])
    try:
        assert await control.run(ticket.routed_event, ticket) is completed
        assert prompts[0][0].startswith(RESUME_PROMPT) and prompts[0][1] == "x"
    finally:
        await control.close()


async def test_run_and_deliver_skips_resume_events(monkeypatch) -> None:
    control = await _control(_config())
    status = _adopted(control, state="completed", invocation_id="inv-resume")

    async def fake_run(self, event, ticket):
        return status

    monkeypatch.setattr(Control, "run", fake_run)
    control.result_delivery = _RecordingDelivery()
    ticket = _resume_ticket(control.config)
    try:
        assert await control.run_and_deliver(ticket.routed_event, ticket) is status
        assert control.result_delivery.sends == []
    finally:
        await control.close()


async def test_recovered_outcome_follows_a_resume_started_by_the_previous_control(monkeypatch) -> None:
    control = await _control(_config())

    async def at_once(timeout):
        return None

    monkeypatch.setattr(control.manager, "wait_adopted", at_once)
    monkeypatch.setattr(control.manager, "wait_deferred_adoptions", at_once)
    resume_id = control._resume_invocation_id("gitlab-mr-review", "adopted")
    resumed = _adopted(control, state="completed", recovery_of="adopted", invocation_id=resume_id)
    control.finished_runs.update({"adopted": _adopted(control), resume_id: resumed})
    try:
        assert await control.recovered_outcome("adopted", "gitlab-mr-review") is resumed
    finally:
        await control.close()


async def _reconnect_records(record: RunStatus, *, status_code: int = 200, status: RunStatus | None = None,
                             drop: tuple[str, ...] = (), stop_during_read: bool = False):
    """Reconnect pod `pod-1` whose `/runs` lists `record`; the control and the `/status` paths read.
    `stop_during_read`: a control whose runs outlive it begins stopping during each `/status` read."""
    reads: list[str] = []
    stopping: list[Control] = []

    async def mini(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, headers={"X-ACH-Instance-Id": request.headers.get("x-ach-instance-id", "")}, json=[])
        headers = {"X-ACH-Instance-Id": "pod-1"}
        if request.url.path == "/configure":
            body = json.loads(request.content)
            return httpx.Response(200, headers=headers, json={"configVersion": body["public"]["configVersion"]})
        if request.url.path == "/runs":
            wire = {k: v for k, v in record.model_dump(by_alias=True, mode="json").items() if k not in drop}
            return httpx.Response(200, headers=headers, json=[wire])
        if request.url.path.startswith("/status/"):
            reads.append(request.url.raw_path.decode())
            for control in stopping:
                control._stopping = True
            return httpx.Response(status_code, headers=headers,
                                  json=(status or record).model_dump(by_alias=True, mode="json"))
        return httpx.Response(200, headers=headers, json={})

    config = _config()
    control = await assemble(
        config, environ={"ACH_SANDBOX_KEY": "secret", "ACH_SECRET_IDENTITY": "ek"},
        ach_transport=httpx.MockTransport(_catalog_handler), mini_transport=httpx.MockTransport(mini),
    )
    if stop_during_read:
        control.runs_outlive_control = True
        stopping.append(control)
    endpoint = _memory_endpoint(config)
    _publish(control, endpoint)
    await control.reconnect_workspace(endpoint)
    return control, reads


# A record written under an earlier config: its configVersion is not this control's.
_EARLIER = SimpleNamespace(public=SimpleNamespace(config_version="f" * 64))


async def test_reconnect_settles_a_running_record_once_observed() -> None:
    running = _adopted(_EARLIER, state="running", invocation_id="run-a")
    done = running.model_copy(update={"state": "completed"})
    control, reads = await _reconnect_records(running, status=done)
    try:
        assert "run-a" in control._recovery_outcomes
        assert (await asyncio.wait_for(control._recovery_outcomes["run-a"], 5)).state == "completed"
        assert reads and set(reads) == {"/status/run-a?observe=true"}
    finally:
        await control.close()


async def test_reconnect_treats_a_record_without_a_read_mark_as_delivered() -> None:
    record = _adopted(_EARLIER, error="boom", engine_failed=False, invocation_id="run-old")
    control, reads = await _reconnect_records(
        record, drop=("observed", "workspaceKey", "sessionKey", "recoveryOf"))
    try:
        assert "run-old" in control.finished_runs
        assert reads == [] and control._recovery_outcomes == {}
    finally:
        await control.close()


@pytest.mark.parametrize("case", ["unobserved", "observed", "unreadable"])
async def test_reconnect_settles_a_terminal_record_only_when_unobserved(case) -> None:
    record = _adopted(_EARLIER, error="boom", engine_failed=False, observed=case == "observed", invocation_id="run-t")
    control, reads = await _reconnect_records(record, status_code=503 if case == "unreadable" else 200)
    try:
        assert control.finished_runs["run-t"] == record
        if case == "observed":
            assert reads == [] and control._recovery_outcomes == {}
        elif case == "unreadable":
            assert reads == ["/status/run-t?observe=true"] and control._recovery_outcomes == {}
        else:
            assert reads == ["/status/run-t?observe=true"]
            assert await asyncio.wait_for(control._recovery_outcomes["run-t"], 5) == record
    finally:
        await control.close()


async def test_reconnect_read_that_races_the_stop_settles_the_outcome_as_marked() -> None:
    record = _adopted(_EARLIER, error="boom", engine_failed=False, invocation_id="run-race")
    control, reads = await _reconnect_records(record, stop_during_read=True)
    try:
        assert reads == ["/status/run-race?observe=true"]
        assert (await asyncio.wait_for(control._recovery_outcomes["run-race"], 5)).observed
    finally:
        await control.close()


# -- accepted-event journal ----------------------------------------------------


class _Journal:
    def __init__(self, entries=(), *, fail: bool = False, calls: list | None = None,
                 results: dict | None = None) -> None:
        self.entries, self.fail, self.calls = list(entries), fail, calls if calls is not None else []
        self.records: list[tuple[str, str]] = []
        self.accepted: dict[str, datetime | None] = {}
        self.forgotten: list[str] = []
        self.results: dict[str, RunStatus] = dict(results or {})
        self.order: list[str] = []

    async def pending(self):
        self.calls.append("pending")
        if self.fail:
            raise OSError("s3 down")
        return list(self.entries)

    async def record(self, invocation_id, *, kind, event, routed, accepted_at=None) -> None:
        self.records.append((invocation_id, kind))
        self.accepted[invocation_id] = accepted_at
        self.order.append("record")

    async def forget(self, invocation_id) -> None:
        self.forgotten.append(invocation_id)
        self.order.append("forget")

    async def record_result(self, invocation_id, status, *, expires_at) -> None:
        self.results[invocation_id] = status
        self.order.append("result")

    async def result(self, invocation_id):
        return self.results.get(invocation_id)


def _journaled(control, journal: _Journal, *, hold: bool = True) -> None:
    control.journal = control.admission.journal = journal
    if hold:  # replayed tickets wait in admission instead of starting a Workspace
        async def held(_event, _ticket):
            await asyncio.Event().wait()

        control.admission._runner = held


def _entry(control, event_id: str, *, age: float = 0.0, kind: str = "agent", channel: str = "gitlab-mr-review",
           event_type: str = "merge_request", context: dict | None = None,
           workspace_key: str = "w", session_key: str = "s"):
    from ach_runtime.harness.journal import JournalEntry
    from ach_runtime.harness.refs import invocation_digest

    event = Event(event_id, channel, event_type, "gitlab", payload={"title": "fix"}, context=context or {})
    return JournalEntry(
        invocation_id=invocation_digest(control.config.agent.uid, event.channel, event_id),
        accepted_at=datetime.now(timezone.utc) - timedelta(seconds=age), kind=kind, event=event,
        workspace_key=workspace_key, session_key=session_key, rate_keys=(),
    )


def _registrar_config():
    """gitlab-reviewer's gitlab-register-hook after its migration: a webhook channel routed per
    project whose control hook answers."""
    return _hook_config(
        {"control": {"script": "echo registered", "on": {"0": "answer"}}},
        name="gitlab-register-hook", prompt=None, routing={"sessionKey": "register"},
        webhook={"auth": {"type": "gitlab_token", "env": "ACH_SECRET_GITLAB_WEBHOOK"},
                 "gitlabEvents": ["merge_request"]},
    )


_PROJECT_42 = {"gitlab": {"projectId": "42", "projectPath": "team/service"}}


async def _at_once(timeout):
    return None


async def _forgotten(journal: _Journal, invocation_id: str) -> None:
    for _ in range(200):
        if invocation_id in journal.forgotten:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{invocation_id} was not forgotten")


async def test_start_accepted_forgets_the_journal_entry(monkeypatch) -> None:
    control = await _control(_config())
    journal = _Journal()
    _journaled(control, journal, hold=False)
    ticket = _memory_ticket(control.config, "inv-journal")
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)
    _retry_harness(control, monkeypatch, [])

    async def observe(self, endpoint, expected, **_kwargs):
        await _forgotten(journal, ticket.invocation_id)  # while the run is still observed
        return completed

    monkeypatch.setattr(Control, "_observe_run", observe)
    try:
        assert await control.run(ticket.routed_event, ticket) is completed
    finally:
        await control.close()


async def test_an_ambiguous_start_forgets_the_entry_once_the_run_is_observed(monkeypatch) -> None:
    from ach_runtime.harness.delivery import StartOutcomeUnknown

    control = await _control(_config())
    journal = _Journal()
    _journaled(control, journal, hold=False)
    ticket = _memory_ticket(control.config, "inv-ambiguous-journal")
    endpoint = _memory_endpoint(control.config)
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)

    async def start(ticket):
        control._prepared[ticket.invocation_id] = (endpoint, await control._prepare(ticket, endpoint))
        raise StartOutcomeUnknown("start outcome unknown")

    async def observe(self, endpoint, expected, **_kwargs):
        await asyncio.sleep(0.05)
        assert journal.forgotten == []  # the Start may not have reached the sandbox
        return completed

    monkeypatch.setattr(control.delivery, "start", start)
    monkeypatch.setattr(Control, "_observe_run", observe)
    try:
        assert await control.run(ticket.routed_event, ticket) is completed
        await _forgotten(journal, ticket.invocation_id)
    finally:
        await control.close()


async def test_replay_admits_pending_agent_entries_without_rate_limits(monkeypatch) -> None:
    from ach_runtime.harness.admission import ChannelRateLimit

    control = await _control(_config())
    calls: list[str] = []
    entry = _entry(control, "evt-replayed")
    _journaled(control, _Journal([entry], calls=calls))

    async def deferred(timeout):
        calls.append(f"deferred:{timeout}")

    monkeypatch.setattr(control.manager, "wait_deferred_adoptions", deferred)
    control.admission._rate_limits = {"gitlab-mr-review": ChannelRateLimit(max_per_hour=0)}
    try:
        await control.replay_journal()
        assert control.admission.has_ticket(entry.invocation_id)
        assert calls == ["pending", f"deferred:{control.config.limits.max_invocation_seconds}"]
    finally:
        await control.close()


async def test_replay_of_an_empty_journal_does_not_wait_for_deferred_adoptions(monkeypatch) -> None:
    control = await _control(_config())
    _journaled(control, _Journal())

    async def never(timeout):
        await asyncio.Event().wait()

    monkeypatch.setattr(control.manager, "wait_deferred_adoptions", never)
    try:
        await asyncio.wait_for(control.replay_journal(), 1)
    finally:
        await control.close()


async def test_replay_routes_old_script_entries_with_the_channel_s_routing_keeping_identity_and_order(
    monkeypatch,
) -> None:
    control = await _control(_registrar_config())
    older, newer = (
        _entry(control, event_id, age=age, kind="script", channel="gitlab-register-hook", event_type="push",
               context=_PROJECT_42, workspace_key="", session_key="")
        for event_id, age in (("evt-a", 20), ("evt-b", 10))
    )
    journal = _Journal([older, newer])
    _journaled(control, journal, hold=False)
    calls: list[str] = []

    async def held(routed, _ticket):
        calls.append(routed.event_id)
        await asyncio.Event().wait()

    control.admission._runner = held
    monkeypatch.setattr(control.manager, "wait_deferred_adoptions", _at_once)
    try:
        await control.replay_journal()
        ticket = control.admission._tickets[older.invocation_id]
        assert isinstance(ticket, AdmissionTicket)
        assert (ticket.routed_event.workspace_key, ticket.routed_event.session_key) == (
            "gitlab:gitlab-register-hook:42", "register")
        assert journal.records == [(older.invocation_id, "agent"), (newer.invocation_id, "agent")]
        assert journal.accepted == {older.invocation_id: older.accepted_at, newer.invocation_id: newer.accepted_at}
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert calls == ["evt-a"]  # evt-b waits behind it in the project's lane
    finally:
        await control.close()


async def test_replay_forgets_an_entry_whose_run_was_adopted(caplog) -> None:
    import logging

    control = await _control(_config())
    entry = _entry(control, "evt-adopted")
    journal = _Journal([entry])
    _journaled(control, journal)
    control.admission.recover(
        invocation_id=entry.invocation_id, channel="gitlab-mr-review", workspace_ref="a" * 64,
        session_ref="b" * 64, config_version=control.public.config_version,
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=1), instance_id="pod-1", run_id="run-1",
        observer=asyncio.Event().wait,
    )
    try:
        with caplog.at_level(logging.WARNING):
            await control.replay_journal()
        await _forgotten(journal, entry.invocation_id)
        assert not control.admission.has_ticket(entry.invocation_id)
        assert "start_outcome_unknown" not in [getattr(r, "kind", None) for r in caplog.records]
    finally:
        await control.close()


async def test_replay_drops_expired_entries() -> None:
    control = await _control(_config())
    entry = _entry(control, "evt-expired", age=control.config.limits.max_invocation_seconds + 5)
    journal = _Journal([entry])
    _journaled(control, journal)
    try:
        await control.replay_journal()
        await _forgotten(journal, entry.invocation_id)
        assert not control.admission.has_ticket(entry.invocation_id)
    finally:
        await control.close()


async def test_replay_survives_an_unreadable_journal(caplog) -> None:
    import logging

    control = await _control(_config())
    _journaled(control, _Journal(fail=True))
    try:
        with caplog.at_level(logging.WARNING):
            await control.replay_journal()
        assert "journal_unavailable" in [getattr(r, "kind", None) for r in caplog.records]
    finally:
        await control.close()


def test_public_wire_is_unchanged_without_run_start_and_carries_it_when_set() -> None:
    from ach_runtime.config.public import public_config
    from ach_runtime.config.schema import ChannelHooks
    from ach_runtime.harness.control import _public_wire

    plain = _config()
    assert set(_public_wire(public_config(plain, plain.engine.env))) == {
        "schemaVersion", "agent", "configVersion", "model", "capability", "prompt",
        "limits", "engine", "hooks", "infrastructure",
    }
    hooks = ChannelHooks.model_validate({"runStart": {"sandbox": {"script": "true"}}})
    hooked = plain.model_copy(update={"channels": [plain.channels[0].model_copy(update={"hooks": hooks})]})
    wire = _public_wire(public_config(hooked, hooked.engine.env))
    assert wire["runStart"] == {plain.channels[0].name: {
        "script": "true", "timeoutSeconds": 120, "stdin": "none", "stdout": "log", "on": {"0": "continue"},
    }}


@pytest.mark.parametrize("case, expected", [
    ("continue", ["enter", "start"]), ("answer", []), ("resume", ["enter", "start"]),
])
async def test_a_control_hook_run_takes_its_sandbox_permits_only_on_its_way_to_the_sandbox(
    case, expected, monkeypatch
) -> None:
    from dataclasses import replace

    on = {"0": "answer"} if case == "answer" else {"0": "continue"}
    control = await _control(_hook_config({"control": {"script": "echo hi", "on": on}}))
    assert control.admission._control_hook_channels == frozenset({"gitlab-mr-review"})
    order: list[str] = []

    async def enter(_ticket):
        order.append("enter")

    base = _resume_ticket(control.config) if case == "resume" else _memory_ticket(control.config, f"inv-{case}")
    ticket = replace(base, _enter=enter)
    endpoint = _memory_endpoint(control.config)
    completed = _observed_run(control, state="completed", invocation_id=ticket.invocation_id)

    async def start(ticket):
        order.append("start")
        await control._prepare(ticket, endpoint)
        return Started(invocationId=ticket.invocation_id, sessionRef=ticket.session_ref, runId="run-1",
                       configVersion=control.public.config_version)

    async def observe(self, endpoint, expected, **_kwargs):
        return completed

    monkeypatch.setattr(control.delivery, "start", start)
    monkeypatch.setattr(Control, "_observe_run", observe)
    try:
        await control.run(ticket.routed_event, ticket)
        assert order == expected
    finally:
        await control.close()


async def test_a_hook_ended_run_is_recorded_before_its_journal_entry_is_forgotten() -> None:
    control = await _control(_registrar_config())
    journal = _Journal()
    _journaled(control, journal, hold=False)
    routed = RoutedEvent(Event("evt-live", "gitlab-register-hook", "push", "gitlab", context=_PROJECT_42),
                         "gitlab:gitlab-register-hook:42", "register")
    try:
        ticket = await control.admission.accept(routed)
        status = await asyncio.wait_for(ticket.completed, 5)
        assert status.result == {"text": "registered", "source": "hook"}
        await _forgotten(journal, ticket.invocation_id)
        assert journal.order == ["record", "result", "forget"]
        assert journal.results[ticket.invocation_id] is status
    finally:
        await control.close()


async def test_a_crash_before_the_record_replays_the_event_and_runs_the_hook_again(monkeypatch) -> None:
    control = await _control(_registrar_config())
    entry = _entry(control, "evt-before", channel="gitlab-register-hook", event_type="push",
                   context=_PROJECT_42, workspace_key="gitlab:gitlab-register-hook:42", session_key="register")
    journal = _Journal([entry])
    _journaled(control, journal, hold=False)
    monkeypatch.setattr(control.manager, "wait_deferred_adoptions", _at_once)
    try:
        await control.replay_journal()
        status = await asyncio.wait_for(control.admission._tickets[entry.invocation_id].completed, 5)
        assert status.result == {"text": "registered", "source": "hook"}
        assert journal.results[entry.invocation_id] is status
    finally:
        await control.close()


async def test_a_crash_after_the_record_returns_the_result_without_running_the_hook(monkeypatch) -> None:
    control = await _control(_registrar_config())
    entry = _entry(control, "evt-after", channel="gitlab-register-hook", event_type="push",
                   context=_PROJECT_42, workspace_key="gitlab:gitlab-register-hook:42", session_key="register")
    recorded = RunStatus(
        invocationId=entry.invocation_id, channel="gitlab-register-hook", workspaceRef="a" * 64,
        sessionRef="b" * 64, runId=None, configVersion=control.public.config_version,
        deadlineAt=datetime.now(timezone.utc) + timedelta(minutes=1), state="completed",
        result={"text": "registered", "source": "hook"}, observed=True,
    )
    gone = recorded.model_copy(update={"invocation_id": "entry-already-forgotten"})
    journal = _Journal([entry], results={entry.invocation_id: recorded, "entry-already-forgotten": gone})
    _journaled(control, journal, hold=False)
    control.result_delivery = _RecordingDelivery()

    async def hook(*_args, **_kwargs):
        raise AssertionError("a recorded run never runs its hook again")

    monkeypatch.setattr("ach_runtime.harness.control.run_control_hook", hook)
    monkeypatch.setattr(control.manager, "wait_adopted", _at_once)
    monkeypatch.setattr(control.manager, "wait_deferred_adoptions", _at_once)
    try:
        await control.replay_journal()
        assert not control.admission.has_ticket(entry.invocation_id)
        await _forgotten(journal, entry.invocation_id)
        assert control.result_delivery.sends == [("gitlab-register-hook", entry.invocation_id, recorded, None)]
        assert await control.recovered_outcome(entry.invocation_id, "gitlab-register-hook") is recorded
        # An A2A task recovered after the entry was forgotten still finds the outcome.
        assert await control.recovered_outcome("entry-already-forgotten", "gitlab-register-hook") == gone
    finally:
        await control.close()
