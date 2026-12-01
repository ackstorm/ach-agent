# SPDX-License-Identifier: Apache-2.0
"""`hooks.runStart.control`: the channel's script in the control role, before any sandbox exists.

It gets the Agent's declared env (secrets included) and the run-scope `ACH_*` names, runs in its
empty staging directory (`$ACH_HANDOFF_DIR`) with a throwaway HOME, and its exit code picks what
the run does next (`on`)."""
from __future__ import annotations

import logging
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.harness.handoff import _event_env
from ach_runtime.hookrun import RunAction, ScriptError, decide, run_script
from ach_runtime.observability.runs import redact

log = logging.getLogger(__name__)
_INHERITED = ("PATH", "SHELL", "LANG", "LANGUAGE", "TZ", "TMPDIR")
_TAIL_LINES = 3
_TAIL_CHARS = 240  # fits whole in control._failure_reason (300)


@dataclass
class ControlOutcome:
    action: RunAction
    text: str | None  # answer text
    error: str | None  # fail reason (redacted)
    staged: Path | None  # files: handoff + continue: the directory prepare ships


def _scrub(text: str, secrets: list[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return redact(text)


def _tail(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    text = " | ".join(lines[-_TAIL_LINES:])
    return text if len(text) <= _TAIL_CHARS else "..." + text[-_TAIL_CHARS:]


async def run_control_hook(cfg: Any, *, prompt: str, event: Event, routed: RoutedEvent, ticket: Any,
                           declared: Any, environ: Mapping[str, str], staging: Path) -> ControlOutcome:
    env = {key: environ[key] for key in _INHERITED if key in environ}
    secrets: list[str] = []
    if declared is not None:
        env.update(declared.env)
        for name, alias in declared.secret_env.items():
            if value := environ.get(alias.env):
                env[name] = value
                secrets.append(value)
    env.update(_event_env(event))
    env.update({
        "ACH_CHANNEL": event.channel,
        "ACH_EVENT_ID": event.event_id,
        "ACH_INVOCATION_ID": ticket.invocation_id,
        "ACH_WORKSPACE_KEY": routed.workspace_key,
        "ACH_SESSION_KEY": routed.session_key,
        "ACH_HANDOFF_DIR": str(staging),
        "GIT_TERMINAL_PROMPT": "0",
    })
    remaining = (ticket.deadline_at - datetime.now(timezone.utc)).total_seconds()
    bound = min(float(cfg.timeout_seconds), remaining)
    if bound <= 0:
        return ControlOutcome("fail", None, "runStart.control: invocation deadline expired before it ran", None)
    stdin = prompt.encode() if cfg.stdin == "prompt" else b""
    with tempfile.TemporaryDirectory(prefix="ach-runstart-home-") as home:
        env["HOME"] = home
        try:
            raw = await run_script(cfg.script, cwd=staging, env=env, bound=bound, stdin=stdin)
            result = replace(raw, stdout=_scrub(raw.stdout, secrets), stderr=_tail(_scrub(raw.stderr, secrets)))
            action, reason = decide(cfg.on, result, stdout_used=False)
        except ScriptError as exc:
            return ControlOutcome("fail", None, _scrub(f"runStart.control: {exc}", secrets), None)
    log.info("runStart.control exited %d: %s (channel %s, event %s)",
             result.returncode, _tail(result.stdout), event.channel, event.event_id)
    if action == "answer":
        return ControlOutcome("answer", result.stdout.strip(), None, None)
    if action == "fail":
        return ControlOutcome("fail", None, reason, None)
    if action == "skip":
        return ControlOutcome("skip", None, None, None)
    return ControlOutcome("continue", None, None, staging if cfg.files == "handoff" else None)
