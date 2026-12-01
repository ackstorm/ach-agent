# SPDX-License-Identifier: Apache-2.0
"""Task 4 wire contract: StartRequest/Started/RunStatus (contract §§3-4).

Replaces old-ach-agent's Acquire/Turn controller protocol — this is a mini-harness that
starts one event per session and reports its status, not a long-lived controller stream.
Retains `_WireModel`'s strict/frozen/extra-forbid/finite-JSON discipline from
old-ach-agent/src/ach_agent/execution/wire.py, and this repo's camelCase-wire /
alias-only-construction convention (`config/public.py`'s `validate_by_alias=True,
validate_by_name=False`); `workspace_ref`/`session_ref` are opaque strings minted by
Task 3's harness.refs — never imported here.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator


def _finite_json(value: JsonValue) -> JsonValue:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON numbers must be finite")
    if isinstance(value, dict):
        for child in value.values():
            _finite_json(child)
    elif isinstance(value, list):
        for child in value:
            _finite_json(child)
    return value


class _WireModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        validate_by_alias=True,
        validate_by_name=False,
        hide_input_in_errors=True,
    )


def _parse_iso_datetime(value: object) -> object:
    # `strict=True` blocks pydantic's usual lenient str->datetime coercion; this "before"
    # validator restores JSON-wire ISO-8601 parsing (contract wire is JSON, not a Python
    # datetime) while every other field stays strict.
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return value


def _tz_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("deadline_at must be timezone-aware")
    return value


RunState = Literal[
    "queued",
    "preparing",
    "sending",
    "running",
    "completed",
    "failed",
    "cancelled",
    # A runStart hook ended the run on purpose: no engine call, nothing for the caller.
    "skipped",
    "unknown",
]


class RunStartContext(_WireModel):
    """What `runStart.sandbox` needs from control. Sent only when the channel has that hook and
    the run is not a resume: its presence is the hook's trigger (spec §5.3)."""

    # The rendered prompt before any runtime block; `StartRequest.prompt` starts with it.
    prompt: str
    event_id: str = Field(min_length=1, alias="eventId")
    # Validated event metadata for the hook's environment.
    event_env: dict[str, str] = Field(default_factory=dict, alias="eventEnv")

    @field_validator("event_env")
    @classmethod
    def _event_names_only(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not name.startswith("ACH_EVENT_"):
                raise ValueError(f"eventEnv name {name!r} is not ACH_EVENT_*")
        return value


class StartRequest(_WireModel):
    """One admitted event, ready for its single OpenCode prompt send.

    `deadline_at` is the original UTC deadline stamped once by Admission (contract §3) —
    the mini-harness enforces it independently and never renews it on retry/restart.
    """

    invocation_id: str = Field(min_length=1, alias="invocationId")
    channel: str = Field(min_length=1)
    workspace_ref: str = Field(min_length=1, alias="workspaceRef")
    session_ref: str = Field(min_length=1, alias="sessionRef")
    # Routed keys, for scripts only (ACH_WORKSPACE_KEY / ACH_SESSION_KEY); refs stay the identity.
    workspace_key: str = Field(min_length=1, alias="workspaceKey")
    session_key: str = Field(min_length=1, alias="sessionKey")
    config_version: str = Field(pattern=r"^[0-9a-f]{64}$", alias="configVersion")
    prompt: str
    deadline_at: datetime = Field(alias="deadlineAt")
    # Root-approved single optional trusted internal field (I7): false removes only the
    # memory facade from this invocation's captured catalog; true/None leave it unchanged.
    # No generic capability state, no global lock.
    memory_available: bool | None = Field(default=None, alias="memoryAvailable")
    # True only for A2A runs: keeps the `progress` facade (`inform_user`) in this run's
    # catalog, at its per-run URL. False removes it.
    inform_user: bool = Field(default=False, alias="informUser")
    # The invocation id of the event this run recovers; a recovery is never recovered again.
    recovery_of: str | None = Field(default=None, alias="recoveryOf")
    # Only when the channel has `hooks.runStart.sandbox` and this is not a resume.
    run_start: RunStartContext | None = Field(default=None, alias="runStart")

    _deadline_parse = field_validator("deadline_at", mode="before")(_parse_iso_datetime)
    _deadline_aware = field_validator("deadline_at")(_tz_aware_utc)

    @model_validator(mode="after")
    def _prompt_starts_with_the_rendered_prompt(self) -> StartRequest:
        if self.run_start is not None and not self.prompt.startswith(self.run_start.prompt):
            raise ValueError("prompt must start with runStart.prompt")
        return self


class Started(_WireModel):
    invocation_id: str = Field(alias="invocationId")
    session_ref: str = Field(alias="sessionRef")
    run_id: str = Field(alias="runId")
    config_version: str = Field(alias="configVersion")


class RunStatus(_WireModel):
    """Enough to reconstruct permissions after a Harness restart (contract §3)."""

    invocation_id: str = Field(alias="invocationId")
    channel: str
    workspace_ref: str = Field(alias="workspaceRef")
    session_ref: str = Field(alias="sessionRef")
    run_id: str | None = Field(alias="runId")
    config_version: str = Field(alias="configVersion")
    deadline_at: datetime = Field(alias="deadlineAt")
    state: RunState
    error: str | None = Field(default=None)
    result: JsonValue = None
    workspace_key: str | None = Field(default=None, alias="workspaceKey")
    session_key: str | None = Field(default=None, alias="sessionKey")
    # The invocation id of the event this run recovers; a recovery is never recovered again.
    recovery_of: str | None = Field(default=None, alias="recoveryOf")
    # A control read this terminal outcome while able to act on it; a restart recovers only unread ones.
    observed: bool = Field(default=False)
    # The engine itself ended this run as failed; a deadline, stall, cancel or hook failure leaves it false.
    engine_failed: bool = Field(default=False, alias="engineFailed")

    _deadline_parse = field_validator("deadline_at", mode="before")(_parse_iso_datetime)
    _deadline_aware = field_validator("deadline_at")(_tz_aware_utc)


def ended_by_hook(status: RunStatus) -> bool:
    """A runStart hook ended the run (`answer` or `skip`): no engine turn holds its reply."""
    return status.state == "skipped" or (
        isinstance(status.result, dict) and status.result.get("source") == "hook")


class CancelRequest(_WireModel):
    invocation_id: str = Field(min_length=1, alias="invocationId")
    reason: str = Field(min_length=1)
