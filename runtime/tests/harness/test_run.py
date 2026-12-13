# SPDX-License-Identifier: Apache-2.0
import json
import shutil
import socket
import sys

import httpx
import pytest

from ach_runtime.engine.opencode import OPENCODE_BIN
from ach_runtime.harness.run import run_local
from fake_facades import fake_facades

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which(OPENCODE_BIN) is None, reason="needs the opencode binary"),
]

# Stands in for the opencode TUI: proves the attach target answers with its password.
FAKE_TUI = r"""
import base64, os, sys, urllib.request
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
token = base64.b64encode(f"opencode:{os.environ['OPENCODE_SERVER_PASSWORD']}".encode()).decode()
req = urllib.request.Request(f"{args['--server']}/api/session/{args['--session']}",
                             headers={"authorization": f"Basic {token}"})
sys.exit(0 if urllib.request.urlopen(req, timeout=10).status == 200 else 1)
"""


def _catalog(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/platform/hydrate":
        return httpx.Response(200, json={
            "environment": "engineering-prod",
            "runtime": {"models": [{"id": "gemini.gemini-flash-latest", "endpoint": "http://127.0.0.1:9/v1"}],
                        "mcpServers": [], "a2aAgents": []},
            "context": {"skills": [], "prompts": [], "artifacts": []},
        })
    if request.url.path == "/v2/model/info":
        return httpx.Response(200, json={"data": []})
    raise AssertionError(request.url)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _render(monkeypatch, *, mcp: dict | None = None, secrets: dict | None = None,
            channels: list | None = None) -> None:
    """Hand `run_local` what the launcher hands it: `operator render --dev`'s document in ACH_AGENT_RENDER."""
    monkeypatch.setattr("ach_runtime.harness.run.INGRESS_PORT", _free_port())  # the host's 8080 may be taken
    monkeypatch.setattr("ach_runtime.harness.run.DEV_PORT", _free_port())
    monkeypatch.setenv("ACH_KEY", "test-key-not-a-secret")
    monkeypatch.setenv("ACH_URL", "https://ach.example")
    for alias in secrets or {}:
        monkeypatch.setenv(alias, "")  # rendered_to_wire sets it; the test restores it
    wire = {
        "schemaVersion": "workspace-v3",
        "agent": {"name": "smoke", "namespace": "local", "uid": "11111111-1111-5111-8111-111111111111"},
        "capability": {
            "server": "ach",
            "ach": {"environment": "engineering-prod", "model": {"type": "gemini", "name": "gemini.gemini-flash-latest"},
                    "mcpServers": [mcp] if mcp else []},
            "filter": {"include": {"tools": []}, "exclude": {"tools": [], "mcpServers": [], "skills": []}},
        },
        "engine": {"env": {}, "startupTimeoutSeconds": 60, "denyTools": [],
                   "compaction": {"auto": True, "keep": {"tokens": 8000}, "buffer": 20000}},
        "limits": {"maxActiveWorkspaces": 1, "maxConcurrentInvocations": 1, "maxInvocationSeconds": 600,
                   "maxQueuedTotal": 5, "idempotencyWindowSeconds": 3600, "maxSteps": 50},
        "workspace": {"idleTimeoutSeconds": 86400, "shutdownTimeoutSeconds": 30, "maxConcurrentSessions": 1,
                      "persistence": {"type": "none"}, "session": {"idleTimeoutSeconds": 86400}},
        "artifacts": {"enabled": False, "maxArtifactBytes": 104857600, "retentionDays": 0},
        "channels": channels or [],
    }
    monkeypatch.setenv("ACH_AGENT_RENDER", json.dumps({"config": wire, "secrets": secrets or {}}))


async def test_run_attaches_a_client_to_the_tui_session(tmp_path, monkeypatch) -> None:
    _render(monkeypatch)
    manifest = tmp_path / "agent.yaml"
    workspace = tmp_path / "project"
    workspace.mkdir()
    rc = await run_local(
        manifest, workspace=workspace, data_dir=tmp_path / "data",
        tui=[sys.executable, "-c", FAKE_TUI], ach_transport=httpx.MockTransport(_catalog),
    )
    assert rc == 0
    assert workspace.is_dir()


async def test_run_reports_why_the_warmup_run_failed(tmp_path, monkeypatch) -> None:
    # A run that fails before opencode starts (an environment MCP server ACH refuses) must
    # surface its error, not "timed out waiting for the TUI session to start".
    from ach_runtime.harness.run import RunError

    async def unavailable(_catalog):
        raise RuntimeError("mcp tools unavailable: mcp-x (HTTPStatusError: 403 Forbidden)")

    monkeypatch.setattr("ach_runtime.execution.service._require_mcp_tools", unavailable)
    _render(monkeypatch)
    manifest = tmp_path / "agent.yaml"
    workspace = tmp_path / "project"
    workspace.mkdir()
    with pytest.raises(RunError, match="mcp tools unavailable: mcp-x"):
        await run_local(
            manifest, workspace=workspace, data_dir=tmp_path / "data",
            tui=[sys.executable, "-c", "raise SystemExit(0)"], ach_transport=httpx.MockTransport(_catalog),
        )


async def test_run_keeps_ach_variables_and_the_secrets_out_of_the_tui_env(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MANIFEST_SECRET", "s3cret-value")
    workspace = tmp_path / "project"
    workspace.mkdir()
    dump = tmp_path / "env.json"
    script = f"import json, os; json.dump(dict(os.environ), open({str(dump)!r}, 'w'))"
    # opencode must connect to the server before the session starts: a reachable fake one.
    async with fake_facades("text") as fakes:
        _render(monkeypatch, mcp={"name": "extra", "url": fakes.mcp_url,
                                  "headers": {"X-Key": {"env": "ACH_AGENT_MCP_EXTRA_H0"}}},
                secrets={"ACH_AGENT_MCP_EXTRA_H0": "MANIFEST_SECRET"})
        manifest = tmp_path / "agent.yaml"
        rc = await run_local(
            manifest, workspace=workspace, data_dir=tmp_path / "data",
            tui=[sys.executable, "-c", script], ach_transport=httpx.MockTransport(_catalog),
        )
    assert rc == 0
    seen = json.loads(dump.read_text())
    assert not [k for k in seen if k.startswith("ACH_")]  # the credential and the secrets' aliases
    assert "MANIFEST_SECRET" not in seen and "s3cret-value" not in seen.values()
    assert "OPENCODE_SERVER_PASSWORD" in seen  # what the engine's TUI needs still arrives


def _fake_admit(monkeypatch, state: str, *, text: str | None = None, error: str | None = None) -> list:
    """Replace admission with a ticket that is already finished, and record what was admitted."""
    import asyncio

    from ach_runtime.execution.wire import RunStatus
    from ach_runtime.harness.admission import Admission

    seen: list[str] = []
    result = None if text is None else {"text": text}

    class Ticket:
        def __init__(self) -> None:
            loop = asyncio.get_running_loop()
            self.invocation_id = "inv-1"
            self.started, self.completed = loop.create_future(), loop.create_future()
            self.started.set_result(None)
            self.completed.set_result(RunStatus.model_validate({
                "invocationId": "inv-1", "channel": "tui", "workspaceRef": "w", "sessionRef": "s",
                "runId": "r", "configVersion": "c", "deadlineAt": "2030-01-01T00:00:00Z",
                "state": state, "error": error, "result": result,
            }))

    def admit(self, routed, *, rate_limited: bool = True):
        seen.append(routed)
        return Ticket()

    monkeypatch.setattr(Admission, "admit", admit)
    return seen


async def test_run_event_prints_only_the_reply(tmp_path, monkeypatch, capfd) -> None:
    seen = _fake_admit(monkeypatch, "completed", text="pong")
    _render(monkeypatch)
    manifest = tmp_path / "agent.yaml"
    workspace = tmp_path / "project"
    workspace.mkdir()
    rc = await run_local(
        manifest, workspace=workspace, data_dir=tmp_path / "data", log_path=tmp_path / "run.log",
        event_text="ping", ach_transport=httpx.MockTransport(_catalog),
    )
    assert rc == 0
    assert [routed.event.payload["text"] for routed in seen] == ["ping"]
    captured = capfd.readouterr()
    assert captured.out == "pong\n"  # no access log, no harness line
    assert "ach-agent: run: 0 steps, 0 tool calls" in captured.err


async def test_run_event_raises_the_run_error(tmp_path, monkeypatch, capfd) -> None:
    from ach_runtime.harness.run import RunError

    _fake_admit(monkeypatch, "failed", error="model refused")
    _render(monkeypatch)
    manifest = tmp_path / "agent.yaml"
    workspace = tmp_path / "project"
    workspace.mkdir()
    with pytest.raises(RunError, match="the run failed: model refused"):
        await run_local(
            manifest, workspace=workspace, data_dir=tmp_path / "data", log_path=tmp_path / "run.log",
            event_text="ping", ach_transport=httpx.MockTransport(_catalog),
        )
    assert capfd.readouterr().out == ""


async def test_run_without_the_launcher_is_refused(tmp_path, monkeypatch) -> None:
    from ach_runtime.harness.run import RunError

    monkeypatch.delenv("ACH_AGENT_RENDER", raising=False)
    with pytest.raises(RunError, match="start it with the ach-agent launcher"):
        await run_local(tmp_path / "agent.yaml", workspace=tmp_path, data_dir=tmp_path / "data")


HOOK = {"name": "hook", "type": "webhook", "source": "generic", "prompt": "Ticket {{ payload.ticket_id }}",
        "routing": {"workspaceKey": "t:{{ payload.ticket_id }}", "sessionKey": "t:{{ payload.ticket_id }}"},
        "webhook": {"auth": {"type": "header_token", "env": "ACH_SECRET_HOOK", "header": "x-t"}}}


async def test_run_event_channel_admits_the_body_on_that_channel(tmp_path, monkeypatch, capfd) -> None:
    seen = _fake_admit(monkeypatch, "completed", text="done")
    monkeypatch.setenv("HOOK_TOKEN", "test-hook-token")
    _render(monkeypatch, channels=[HOOK], secrets={"ACH_SECRET_HOOK": "HOOK_TOKEN"})
    workspace = tmp_path / "project"
    workspace.mkdir()
    rc = await run_local(
        tmp_path / "agent.yaml", workspace=workspace, data_dir=tmp_path / "data", log_path=tmp_path / "run.log",
        event_text='{"ticket_id": "7"}', event_channel="hook", ach_transport=httpx.MockTransport(_catalog),
    )
    assert rc == 0
    [routed] = seen
    assert (routed.channel, routed.event.type, routed.event.payload) == ("hook", "webhook", {"ticket_id": "7"})
    assert capfd.readouterr().out == "done\n"


@pytest.mark.parametrize(("channel", "body", "error"), [
    ("hook", '{"id": "7"}', r"--channel hook: .*ticket_id"),  # the routing cannot read the body
    ("hook", "[1]", "--channel hook: the event must be a JSON object"),
    ("nope", "{}", r"--channel nope: no such channel \(channels: hook\)"),
])
async def test_run_event_channel_refuses_before_starting(tmp_path, monkeypatch, channel, body, error) -> None:
    from ach_runtime.harness.run import RunError

    seen = _fake_admit(monkeypatch, "completed", text="done")
    monkeypatch.setenv("HOOK_TOKEN", "test-hook-token")
    _render(monkeypatch, channels=[HOOK], secrets={"ACH_SECRET_HOOK": "HOOK_TOKEN"})
    with pytest.raises(RunError, match=error):
        await run_local(
            tmp_path / "agent.yaml", workspace=tmp_path, data_dir=tmp_path / "data",
            event_text=body, event_channel=channel, ach_transport=httpx.MockTransport(_catalog),
        )
    assert seen == []


async def test_run_summary_counts_steps_tools_by_server_time_and_cost() -> None:
    from ach_runtime.harness.run import run_summary

    trace = [
        {"message": "run started"},
        {"message": "run step"}, {"message": "run tool", "tool": "mcp-desk_get_ticket"},
        {"message": "run step"}, {"message": "run tool", "tool": "mcp-desk_get_tickets"},
        {"message": "run tool", "tool": "read"},
        {"message": "run step"},
        {"message": "invocation completed", "duration_ms": 229400, "usage_cost_usd": 0.3124},
    ]
    assert run_summary(trace) == "3 steps, 3 tool calls (mcp-desk 2, read 1), 229 s, $0.31"
    assert run_summary([]) == "0 steps, 0 tool calls"
