# SPDX-License-Identifier: Apache-2.0
"""hooks.runStart.control: the channel's script in the control role, before any sandbox."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.channels.gitlab import normalize_gitlab
from ach_runtime.config.schema import ChannelConfig, ControlEnvBlock, ControlRunStart
from ach_runtime.harness.admission import AdmissionTicket
from ach_runtime.harness.runstart import run_control_hook

SECRET = "fake-runstart-secret-value"
DECLARED = ControlEnvBlock.model_validate({
    "env": {"GREETING": "hello"},
    "secretEnv": {"HOOK_TOKEN": {"env": "ACH_SECRET_HOOK_TOKEN"}},
})
ENVIRON = {"PATH": "/bin:/usr/bin", "HOME": "/control-home", "ACH_SECRET_HOOK_TOKEN": SECRET,
           "UNDECLARED": "not-for-hooks"}
ROUTED = RoutedEvent(
    Event("evt", "hook", "push", "gitlab",
          context={"gitlab": {"projectId": "42", "projectPath": "team/service"}}),
    "gitlab:hook:42", "register",
)


def _hook(script: str, **fields) -> ControlRunStart:
    return ControlRunStart.model_validate({"script": script, "timeoutSeconds": 5, **fields})


def _ticket(routed: RoutedEvent, *, seconds: float) -> AdmissionTicket:
    loop = asyncio.get_running_loop()
    return AdmissionTicket(
        "inv", "ach", "3fa0b3b2-9c7a-4e1d-8a2f-6d1c0e9b4a77", "w" * 64, "s" * 64, routed,
        datetime.now(UTC) + timedelta(seconds=seconds), loop.create_future(), loop.create_future(),
    )


async def _run(hook, tmp_path: Path, *, routed: RoutedEvent = ROUTED, prompt: str = "the prompt",
               seconds: float = 20):
    staging = tmp_path / "staging"
    staging.mkdir()
    outcome = await run_control_hook(
        hook, prompt=prompt, event=routed.event, routed=routed, ticket=_ticket(routed, seconds=seconds),
        declared=DECLARED, environ=ENVIRON, staging=staging,
    )
    return outcome, staging


async def test_a_control_hook_gets_declared_env_run_scope_names_and_its_staging_dir(tmp_path: Path) -> None:
    hook = _hook('env > "$ACH_HANDOFF_DIR/env"; pwd -P > "$ACH_HANDOFF_DIR/cwd"', files="handoff")
    outcome, staging = await _run(hook, tmp_path)
    assert (outcome.action, outcome.staged) == ("continue", staging)
    env = dict(line.split("=", 1) for line in (staging / "env").read_text().splitlines() if "=" in line)
    names = ("ACH_CHANNEL", "ACH_EVENT_ID", "ACH_INVOCATION_ID", "ACH_WORKSPACE_KEY", "ACH_SESSION_KEY",
             "ACH_HANDOFF_DIR", "ACH_EVENT_PROJECT_PATH", "GREETING", "HOOK_TOKEN", "GIT_TERMINAL_PROMPT")
    assert {name: env[name] for name in names} == {
        "ACH_CHANNEL": "hook", "ACH_EVENT_ID": "evt", "ACH_INVOCATION_ID": "inv",
        "ACH_WORKSPACE_KEY": "gitlab:hook:42", "ACH_SESSION_KEY": "register",
        "ACH_HANDOFF_DIR": str(staging), "ACH_EVENT_PROJECT_PATH": "team/service",
        "GREETING": "hello", "HOOK_TOKEN": SECRET, "GIT_TERMINAL_PROMPT": "0",
    }
    assert "UNDECLARED" not in env and "ACH_WORKSPACE" not in env and "ACH_SESSION_REF" not in env
    assert env["HOME"] != "/control-home" and not Path(env["HOME"]).exists()
    assert (staging / "cwd").read_text().strip() == str(staging.resolve())


async def test_a_merge_request_reaches_the_hook_as_clone_variables(tmp_path: Path) -> None:
    channel = ChannelConfig.model_validate({
        "name": "gitlab-mr-review", "type": "webhook", "source": "gitlab",
        "webhook": {"auth": {"type": "none"}, "gitlabEvents": ["merge_request"]},
    })
    event = normalize_gitlab({
        "object_kind": "merge_request", "project": {"id": 42, "path_with_namespace": "team/service"},
        "object_attributes": {"iid": 7, "last_commit": {"id": "abc123"}}, "user": {"username": "alice"},
    }, {"X-Gitlab-Event-UUID": "delivery-7"}, channel)
    hook = _hook('printf "%s:%s:%s:%s" "$ACH_EVENT_PROJECT_PATH" "$ACH_EVENT_MR_IID" '
                 '"$ACH_EVENT_HEAD_SHA" "$ACH_EVENT_TARGET_TYPE" > "$ACH_HANDOFF_DIR/clone"')
    _, staging = await _run(hook, tmp_path, routed=RoutedEvent(event, "gitlab:gitlab-mr-review:42", "mr:7"))
    assert (staging / "clone").read_text() == "team/service:7:abc123:mr"


async def test_answer_replies_with_stdout_stripped_and_redacted(tmp_path: Path) -> None:
    hook = _hook('cat; echo " with $HOOK_TOKEN"', stdin="prompt", on={"0": "answer"})
    outcome, _ = await _run(hook, tmp_path, prompt="  review MR 7")
    assert (outcome.action, outcome.text, outcome.staged) == ("answer", "review MR 7 with [redacted]", None)


@pytest.mark.parametrize("script, on, action", [
    ("exit 78", {"0": "continue", "78": "skip"}, "skip"),
    ("true", {"0": "continue"}, "continue"),
    ("exit 3", {"0": "continue"}, "fail"),
])
async def test_the_exit_code_picks_the_action(script, on, action, tmp_path: Path) -> None:
    outcome, _ = await _run(_hook(script, on=on), tmp_path)
    assert outcome.action == action and outcome.staged is None


async def test_a_failure_carries_the_redacted_stderr_tail(tmp_path: Path) -> None:
    hook = _hook('echo "Cloning into repo..." >&2; echo "fatal: no access with $HOOK_TOKEN" >&2; exit 128',
                 on={"0": "continue", "128": "fail"})
    outcome, _ = await _run(hook, tmp_path)
    assert outcome.action == "fail"
    assert "Cloning into repo... | fatal: no access with [redacted]" in outcome.error
    assert SECRET not in outcome.error


async def test_a_timeout_fails_the_run_and_kills_the_hook_s_descendants(tmp_path: Path) -> None:
    # SimpleNamespace: the schema's timeoutSeconds is an integer, this test needs 0.3 s.
    hook = SimpleNamespace(script='sleep 30 & echo $! > "$ACH_HANDOFF_DIR/child.pid"; wait',
                           timeout_seconds=0.3, stdin="none", on={"0": "continue"}, files=None)
    outcome, staging = await _run(hook, tmp_path)
    assert outcome.action == "fail" and outcome.error.startswith("runStart.control: ")
    child = int((staging / "child.pid").read_text())
    for _ in range(50):
        try:
            state = Path(f"/proc/{child}/stat").read_text().split()[2]
        except FileNotFoundError:
            break
        if state == "Z":
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("the hook's descendant outlived its timeout")


async def test_a_hook_past_the_invocation_deadline_never_runs(tmp_path: Path) -> None:
    outcome, staging = await _run(_hook('touch "$ACH_HANDOFF_DIR/ran"'), tmp_path, seconds=-1)
    assert outcome.action == "fail" and not (staging / "ran").exists()
