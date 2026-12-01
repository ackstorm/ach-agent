# SPDX-License-Identifier: Apache-2.0
"""workspace-v3 RuntimeConfig — the resolved wire contract (docs/schemas/ach-runtime-contract-v3.md).

Models the complete resolved camelCase wire object the operator emits at
`/etc/ach-runtime/config.json` (contract §5/§11): `agent`, `configVersion`, `capability`,
`engine`, `limits`, `workspace`, `artifacts`, `channels`, `prompt`, `hooks`, `memory`,
`infrastructure`. Every block carries `ConfigDict(extra="forbid")` — unknown keys hard-fail.

This is workspace-v3, independent of the old runtime's `schemaVersion: "1"` contract
(old-ach-agent/src/ach_agent/config/schema.py) — reused here only where the contract marks a
surface compatible (model/thinking/prompt/ach-memory/cron/queue/a2a shapes). Routing, Pi,
placement, session none/auto/custom and the old infra knobs are NOT ported: see contract §10.
"""

from __future__ import annotations

import re
import uuid as _uuid
from functools import cached_property
from pathlib import PurePosixPath
from urllib.parse import quote
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator

from ach_runtime.config.canonical import (
    CanonicalizationError,
    compute_config_version,
    validate_json_value,
)

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    """Raised by parse_config on a wire/schema/configVersion mismatch."""


# ---------------------------------------------------------------------------
# Shared leaf blocks
# ---------------------------------------------------------------------------


class SecretAlias(BaseModel):
    """A private environment-variable NAME the Harness/control pod resolves — never a value.

    Wire shape for `capability.ach.key` (static key) and `handoff.secretEnv.<name>`: `{"env": "ACH_SECRET_..."}`.
    """

    model_config = ConfigDict(extra="forbid")

    env: str

    @field_validator("env")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not _ENV_NAME_RE.match(v):
            raise ValueError(f"not a valid environment variable name alias: {v!r}")
        return v


class ExchangeKeyParams(BaseModel):
    """`capability.ach.key.exchange`: the control pod exchanges its projected ServiceAccount
    token, read from `tokenPath`, at `{baseUrl}/platform/keys/exchange` for a short-lived ACH
    credential granted to `identity` in `environment`."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    identity: str = Field(min_length=1)
    environment: str = Field(min_length=1)
    token_path: str = Field(alias="tokenPath", pattern=r"^/")


class ExchangeKey(BaseModel):
    """Wire shape `{"exchange": {...}}` of `capability.ach.key`."""

    model_config = ConfigDict(extra="forbid")

    exchange: ExchangeKeyParams


class AgentIdentity(BaseModel):
    """`agent.{name,namespace,uid}` — namespace is an opaque, stable, host-assigned scope;
    uid is the canonical lowercase UUID."""

    model_config = ConfigDict(extra="forbid")

    name: str
    namespace: str
    # The pattern is schema-representable (review I2) and catches most malformed input (wrong
    # case, braces, missing hyphens); the field_validator below additionally parses it as a
    # real UUID, which the regex alone cannot: it also rejects an otherwise-shaped-but-invalid
    # 32-hex-digit value and is the actual source of truth.
    uid: str = Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )

    @field_validator("uid")
    @classmethod
    def _canonical_uuid(cls, v: str) -> str:
        try:
            parsed = _uuid.UUID(v)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError(f"agent.uid must be a canonical UUID: {v!r}") from exc
        if str(parsed) != v:
            raise ValueError(f"agent.uid must be the lowercase canonical UUID form: {v!r}")
        return v


# ---------------------------------------------------------------------------
# capability filter (contract §5: capability.filter.exclude)
# ---------------------------------------------------------------------------


class AchCapabilityFilterExclude(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    tools: list[str] = Field(default_factory=list)
    mcp_servers: list[str] = Field(default_factory=list, alias="mcpServers")
    skills: list[str] = Field(default_factory=list)
    instructions: list[str] = Field(default_factory=list)


class AchCapabilityFilterInclude(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # `<server>.<tool>`: a server with an entry exposes only its listed tools.
    tools: list[str] = Field(default_factory=list)

    @field_validator("tools")
    @classmethod
    def _check_tools(cls, v: list[str]) -> list[str]:
        for name in v:
            server, dot, tool = name.partition(".")
            if not (server and dot and tool):
                raise ValueError(f"capability.filter.include.tools entry {name!r} must be <server>.<tool>")
        if len(set(v)) != len(v):
            raise ValueError("capability.filter.include.tools has duplicate names")
        return v


class AchCapabilityFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include: AchCapabilityFilterInclude = Field(default_factory=AchCapabilityFilterInclude)
    exclude: AchCapabilityFilterExclude = Field(default_factory=AchCapabilityFilterExclude)


class AchCapabilityBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filter: AchCapabilityFilter = Field(default_factory=AchCapabilityFilter)


# ---------------------------------------------------------------------------
# model block (contract §10: conservar; reused verbatim from old-ach-agent)
# ---------------------------------------------------------------------------


class ThinkingBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None

    @model_validator(mode="after")
    def _effort_requires_enabled(self) -> ThinkingBlock:
        if self.effort is not None and not self.enabled:
            raise ValueError("model.thinking.effort requires model.thinking.enabled=true")
        return self


class ModelBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    name: str
    type: Literal["openai", "gemini", "anthropic"]
    params: dict[str, Any] = Field(default_factory=dict)
    thinking: ThinkingBlock = Field(default_factory=ThinkingBlock)


# Same shape as ENDPOINT_PATTERN (defined with the infrastructure block, further down).
_ENDPOINT_PATTERN = r"^https?://[^/\s]+"
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_RESERVED_HEADER_NAMES = frozenset({
    "host", "content-length", "transfer-encoding", "connection",
    "traceparent", "tracestate", "x-litellm-session-id", "x-litellm-trace-id",
})
_RESERVED_HEADER_PREFIXES = ("x-ach-", "langfuse_")


class HeaderLiteral(BaseModel):
    """A literal upstream header value. Not a secret: it is never registered for redaction."""

    model_config = ConfigDict(extra="forbid")

    value: str


# `{"env": NAME}` (secret, resolved from the control pod's env) or `{"value": "..."}` (literal).
HeaderValue = SecretAlias | HeaderLiteral


def _check_headers(headers: dict[str, HeaderValue], where: str) -> None:
    seen: set[str] = set()
    for name in headers:
        lowered = name.lower()
        if not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError(f"{where}: invalid header name {name!r}")
        if lowered in _RESERVED_HEADER_NAMES or lowered.startswith(_RESERVED_HEADER_PREFIXES):
            raise ValueError(f"{where}: header {name!r} is reserved")
        if lowered in seen:
            raise ValueError(f"{where}: duplicate header {name!r}")
        seen.add(lowered)


class ModelLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    context: int = Field(gt=0)
    output: int = Field(gt=0)


class AchModel(ModelBlock):
    # Wins over the limits ACH reports, for a model whose real window differs.
    limits: ModelLimits | None = None


class StandaloneModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    name: str
    type: Literal["openai", "gemini", "anthropic"]
    base_url: str = Field(alias="baseUrl", pattern=_ENDPOINT_PATTERN)
    headers: dict[str, HeaderValue] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    thinking: ThinkingBlock = Field(default_factory=ThinkingBlock)
    limits: ModelLimits | None = None

    @model_validator(mode="after")
    def _headers_are_valid(self) -> StandaloneModel:
        _check_headers(self.headers, "capability.standalone.model.headers")
        return self


class StandaloneMcpServer(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    url: str = Field(pattern=_ENDPOINT_PATTERN)
    headers: dict[str, HeaderValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _headers_are_valid(self) -> StandaloneMcpServer:
        _check_headers(self.headers, f"capability.standalone.mcpServers[{self.name}].headers")
        return self


class StandaloneSkill(BaseModel):
    """One archive of skills. `type` only builds the archive URL; `headers` are sent as written."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    type: Literal["url", "gitlab", "github", "bitbucket"] = "url"
    url: str | None = Field(default=None, pattern=_ENDPOINT_PATTERN)
    repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)+$")
    ref: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._/-]+$")
    base_url: str | None = Field(default=None, alias="baseUrl", pattern=_ENDPOINT_PATTERN)
    headers: dict[str, HeaderValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _shape(self) -> StandaloneSkill:
        where = f"capability.standalone.skills[{self.name}]"
        _check_headers(self.headers, f"{where}.headers")
        if self.type == "url":
            if self.url is None or self.repo or self.ref or self.base_url:
                raise ValueError(f"{where}: type url takes url only")
        elif self.repo is None or self.url is not None:
            raise ValueError(f"{where}: type {self.type} takes repo, not url")
        elif self.type == "bitbucket" and self.base_url:
            raise ValueError(f"{where}: type bitbucket is Bitbucket Cloud; use type url for a server")
        return self

    def archive_url(self) -> str:
        if self.type == "url":
            return self.url or ""
        repo = self.repo or ""
        if self.type == "gitlab":
            base = (self.base_url or "https://gitlab.com").rstrip("/")
            query = f"?sha={quote(self.ref, safe='')}" if self.ref else ""
            return f"{base}/api/v4/projects/{quote(repo, safe='')}/repository/archive.tar.gz{query}"
        if self.type == "github":
            base = (self.base_url or "https://api.github.com").rstrip("/")
            return f"{base}/repos/{repo}/tarball" + (f"/{self.ref}" if self.ref else "")
        return f"https://bitbucket.org/{repo}/get/{self.ref or 'HEAD'}.tar.gz"


class StandaloneServer(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    model: StandaloneModel
    mcp_servers: list[StandaloneMcpServer] = Field(default_factory=list, alias="mcpServers")
    skills: list[StandaloneSkill] = Field(default_factory=list)

    @model_validator(mode="after")
    def _names_are_unique(self) -> StandaloneServer:
        names = [server.name for server in self.mcp_servers]
        if len(names) != len(set(names)):
            raise ValueError("capability.standalone.mcpServers: duplicate name")
        skill_names = [skill.name for skill in self.skills]
        if len(skill_names) != len(set(skill_names)):
            raise ValueError("capability.standalone.skills: duplicate name")
        return self


class AchServer(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    base_url: str = Field(alias="baseUrl")
    environment: str
    key: SecretAlias | ExchangeKey
    model: AchModel
    # Added to the environment's MCP servers; never sent the ACH credential.
    mcp_servers: list[StandaloneMcpServer] = Field(default_factory=list, alias="mcpServers")

    @model_validator(mode="after")
    def _exchange_rules(self) -> AchServer:
        names = [server.name for server in self.mcp_servers]
        if len(names) != len(set(names)):
            raise ValueError("capability.ach.mcpServers: duplicate name")
        if isinstance(self.key, ExchangeKey):
            if not self.base_url.startswith("https://"):
                raise ValueError("capability.ach.key.exchange needs an https:// baseUrl")
            if self.key.exchange.environment != self.environment:
                raise ValueError("capability.ach.key.exchange.environment must equal capability.ach.environment")
        return self


class CapabilityBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    server: Literal["standalone", "ach"]
    standalone: StandaloneServer | None = None
    ach: AchServer | None = None
    filter: AchCapabilityFilter = Field(default_factory=AchCapabilityFilter)

    @model_validator(mode="after")
    def _server_selects_its_block(self) -> CapabilityBlock:
        chosen, other = (
            (self.standalone, self.ach) if self.server == "standalone" else (self.ach, self.standalone)
        )
        if chosen is None or other is not None:
            raise ValueError(
                f"capability: server {self.server!r} requires capability.{self.server} "
                "and no other server block"
            )
        return self


# ---------------------------------------------------------------------------
# engine block — reserved forwardEnv names (contract §5/§11, task-2 dispatch)
# ---------------------------------------------------------------------------

# OPENCODE_* process-loader / catalog / project-discovery names observed in the Task 1
# spike (spikes/opencode-v2/probe.mjs, serve-fixture.mjs) plus the server password var.
_RESERVED_ENGINE_ENV_EXACT = frozenset(
    {
        "HOME",
        "OPENCODE_SERVER_PASSWORD",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
        "OPENCODE_DISABLE_MODELS_FETCH",
        "OPENCODE_MODELS_URL",
        "OPENCODE_BIN",
    }
)
_RESERVED_ENGINE_ENV_PREFIXES = ("ACH_", "XDG_", "OPENCODE_CONFIG", "PI_", "PIG_")

PI_NATIVE_TOOLS = frozenset(
    {"read", "bash", "edit", "write", "grep", "find", "ls", "codemode", "tool_search"}
)


def _check_engine_env_name(name: str) -> None:
    if name in _RESERVED_ENGINE_ENV_EXACT or any(
        name.startswith(p) for p in _RESERVED_ENGINE_ENV_PREFIXES
    ):
        raise ValueError(f"engine.env name {name!r} is reserved")
    if not _ENV_NAME_RE.match(name):
        raise ValueError(f"engine.env name {name!r} is not a valid environment variable name")


class CompactionKeepBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(gt=0)


class CompactionBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto: bool
    keep: CompactionKeepBlock
    buffer: int = Field(ge=0)


class EngineBlock(BaseModel):
    """Resolved `engine` — CR `forwardEnv` names have already become literal values.

    `env` carries only approved literal (non-secret) values selected by the operator from
    `spec.env`; SecretRefs never reach this map (contract §5: "en v1 solo valores literales
    pueden llegar por engine.forwardEnv").
    """

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    type: Literal["opencode", "pi"] = "opencode"
    env: dict[str, str] = Field(default_factory=dict)
    startup_timeout_seconds: int = Field(default=30, gt=0, alias="startupTimeoutSeconds")
    compaction: CompactionBlock
    # Native engine tools hidden from the model: each name becomes a permission deny rule
    # on the managed agent. MCP tools are governed by `capability.filter.exclude.tools`.
    deny_tools: list[str] = Field(default_factory=list, alias="denyTools")

    @field_validator("deny_tools")
    @classmethod
    def _check_deny_tools(cls, v: list[str]) -> list[str]:
        for name in v:
            if not name or "." in name:
                raise ValueError(
                    f"engine.denyTools entry {name!r} must be a native engine tool name; "
                    "MCP tools go in capability.filter.exclude.tools"
                )
        if len(set(v)) != len(v):
            raise ValueError("engine.denyTools has duplicate names")
        return v

    @model_validator(mode="after")
    def _deny_tools_match_the_engine(self) -> EngineBlock:
        if self.type == "pi" and (unknown := sorted(set(self.deny_tools) - PI_NATIVE_TOOLS)):
            raise ValueError(f"engine.denyTools: {unknown} are not pi tools")
        return self

    @field_validator("env")
    @classmethod
    def _check_env(cls, v: dict[str, str]) -> dict[str, str]:
        for name in v:
            _check_engine_env_name(name)
        return v


# ---------------------------------------------------------------------------
# limits block (contract §3 — all finite, maxSteps/maxInvocationSeconds mandatory positive)
# ---------------------------------------------------------------------------


class LimitsBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    max_active_workspaces: int = Field(gt=0, alias="maxActiveWorkspaces")
    max_concurrent_invocations: int = Field(gt=0, alias="maxConcurrentInvocations")
    max_concurrent_scripts: int | None = Field(default=None, gt=0, alias="maxConcurrentScripts")
    max_invocation_seconds: int = Field(gt=0, alias="maxInvocationSeconds")
    max_queued_total: int = Field(gt=0, alias="maxQueuedTotal")
    idempotency_window_seconds: int = Field(ge=0, alias="idempotencyWindowSeconds")
    max_steps: int = Field(gt=0, alias="maxSteps")
    # A running invocation with no engine progress (no new message part or tool-state
    # change) for this long fails with reason `stalled`, freeing its invocation slot.
    max_stall_seconds: int = Field(default=300, gt=0, alias="maxStallSeconds")


# ---------------------------------------------------------------------------
# workspace / artifacts blocks (contract §7/§8)
# ---------------------------------------------------------------------------


class PersistenceBlock(BaseModel):
    """Where the Workspace files and its session HOMEs survive the sandbox (one type for both):
    nowhere (none), the install-wide S3 store (s3), or the Workspace's PVC (volume, which the
    operator owns; its size and class are not on the wire)."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    type: Literal["none", "s3", "volume"]
    retention_days: int | None = Field(default=None, gt=0, alias="retentionDays")

    @model_validator(mode="after")
    def _type_rules(self) -> PersistenceBlock:
        if (self.type == "none") != (self.retention_days is None):
            raise ValueError(
                "workspace.persistence.retentionDays is required unless type is none, and forbidden with none"
            )
        return self


class SessionPolicyBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    # Unset: the default of the channel the session last ran on (session_idle_timeout).
    # 0 saves and closes a session as soon as its run ends.
    idle_timeout_seconds: int | None = Field(default=None, ge=0, alias="idleTimeoutSeconds")
    # Read through WorkspaceBlock.session_retention_days, which applies the default.
    retention_days: int | None = Field(default=None, gt=0, alias="retentionDays")


# A cron tick or a webhook script never gets a follow-up in its session, so keeping the
# session alive only holds the sandbox; conversational channels keep it for the next message.
_SESSION_IDLE_BY_CHANNEL_TYPE = {"cron": 0, "webhook-script": 0}
DEFAULT_SESSION_IDLE_SECONDS = 60


def session_idle_timeout(workspace: Any, channel_type: str | None) -> int:
    """Seconds a settled session stays alive: the configured value, else its channel's default."""
    configured = workspace.session.idle_timeout_seconds
    if configured is not None:
        return configured
    return _SESSION_IDLE_BY_CHANNEL_TYPE.get(channel_type or "", DEFAULT_SESSION_IDLE_SECONDS)


class WorkspaceBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    # 0 closes the Workspace as soon as it holds no work; -1 never closes it for idleness.
    idle_timeout_seconds: int = Field(ge=-1, alias="idleTimeoutSeconds")
    shutdown_timeout_seconds: int = Field(gt=0, alias="shutdownTimeoutSeconds")
    ready_timeout_seconds: int = Field(default=30, gt=0, alias="readyTimeoutSeconds")
    max_concurrent_sessions: int = Field(gt=0, alias="maxConcurrentSessions")
    persistence: PersistenceBlock
    session: SessionPolicyBlock

    @model_validator(mode="after")
    def _session_retention_bound(self) -> WorkspaceBlock:
        session, workspace = self.session.retention_days, self.persistence.retention_days
        if session is not None and workspace is not None and session > workspace:
            raise ValueError(
                "workspace.session.retentionDays must not exceed workspace.persistence.retentionDays"
            )
        return self

    @property
    def session_retention_days(self) -> int | None:
        """Session snapshot retention: `session.retentionDays`, else `persistence.retentionDays`.

        A property, not a filled-in field: assigning the default would mark it set and change
        the `exclude_unset` round trip of the wire."""
        if self.session.retention_days is not None:
            return self.session.retention_days
        return self.persistence.retention_days


class ArtifactsBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    enabled: bool
    max_artifact_bytes: int = Field(gt=0, alias="maxArtifactBytes")
    retention_days: int = Field(ge=0, alias="retentionDays")


# ---------------------------------------------------------------------------
# prompt block (contract §10: conservar; reused verbatim from old-ach-agent)
# ---------------------------------------------------------------------------


class SystemText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text"]
    text: str


class SystemFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["file"]
    file: str

    @field_validator("file")
    @classmethod
    def _no_escape(cls, v: str) -> str:
        p = PurePosixPath(v)
        if p.is_absolute() or ".." in p.parts:
            raise ValueError("prompt.system.file must be a relative path, no '..'")
        return v


class SystemAch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["ach"]
    ach: str
    file: str = ""

    @field_validator("ach", "file")
    @classmethod
    def _no_escape(cls, v: str) -> str:
        if not v:
            return v
        p = PurePosixPath(v)
        if p.is_absolute() or ".." in p.parts:
            raise ValueError("prompt.system ach/file must be a relative path, no '..'")
        return v

    @field_validator("ach")
    @classmethod
    def _ach_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("prompt.system.ach must be a non-empty prompt name")
        return v


SystemPrompt = Annotated[SystemText | SystemFile | SystemAch, Field(discriminator="type")]


class PromptBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system: SystemPrompt | None = None
    compose: Literal["append", "replace"] = "append"


# ---------------------------------------------------------------------------
# hooks — `hooks.<moment>.<place>`: lifecycle moments at Agent level, `runStart` per channel
# ---------------------------------------------------------------------------


class HookBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    script: str
    timeout_seconds: int = Field(default=120, gt=0, le=3600, alias="timeoutSeconds")

    @model_validator(mode="after")
    def _check(self) -> HookBlock:
        if not self.script.strip():
            raise ValueError("hook: 'script' must not be empty")
        return self


class LifecycleHook(BaseModel):
    """`hooks.<moment>`: a lifecycle moment runs in the sandbox and passes or fails (spec §4.6)."""

    model_config = ConfigDict(extra="forbid")

    sandbox: HookBlock


class HooksBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    # Workspace hooks run in the Workspace directory: start after the workspace is restored on a fresh or
    # reactivated pod, stop on a clean idle close before the workspace snapshot.
    workspace_start: LifecycleHook | None = Field(default=None, alias="workspaceStart")
    session_start: LifecycleHook | None = Field(default=None, alias="sessionStart")
    session_restore: LifecycleHook | None = Field(default=None, alias="sessionRestore")
    session_suspend: LifecycleHook | None = Field(default=None, alias="sessionSuspend")
    workspace_stop: LifecycleHook | None = Field(default=None, alias="workspaceStop")


RunAction = Literal["continue", "answer", "skip", "fail"]
# An exit code in canonical decimal, 0-255: "0" and "00" cannot both be keys of one `on` map.
_ExitCode = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])$")]


class SandboxRunStart(HookBlock):
    """`channels[].hooks.runStart.sandbox`: runs in the sandbox, after sessionStart, before the
    prompt reaches the engine. `stdout: prompt` appends what `continue` printed to the prompt."""

    stdin: Literal["none", "prompt"] = "none"
    stdout: Literal["log", "prompt"] = "log"
    on: dict[_ExitCode, RunAction] = Field(default_factory=lambda: {"0": "continue"})


class ControlRunStart(HookBlock):
    """`channels[].hooks.runStart.control`: runs in the control role with `controlEnv`, before
    any sandbox; `files: handoff` ships what it staged to the workspace's `handoff/`."""

    stdin: Literal["none", "prompt"] = "none"
    on: dict[_ExitCode, RunAction] = Field(default_factory=lambda: {"0": "continue"})
    files: Literal["handoff"] | None = None


class RunStartHooks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    control: ControlRunStart | None = None
    sandbox: SandboxRunStart | None = None


class ChannelHooks(BaseModel):
    """`channels[].hooks`: what runs for each event of this channel."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    run_start: RunStartHooks | None = Field(default=None, alias="runStart")


# ---------------------------------------------------------------------------
# memory block — ach-memory only (contract §10: codemem is out of the first pass)
# ---------------------------------------------------------------------------


class AchMemoryAuthAch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["ach"]


class AchMemoryAuthBearer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["bearer"]
    env: str = Field(default="")
    header: str = Field(default="Authorization", pattern=r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")


AchMemoryAuth = Annotated[AchMemoryAuthAch | AchMemoryAuthBearer, Field(discriminator="type")]


class AchMemoryParams(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    endpoint: str = ""
    mcp_server_id: str = Field(default="", alias="mcpServerId")
    auth: AchMemoryAuth | None = None
    project: str = ""

    @model_validator(mode="after")
    def _one_location(self) -> AchMemoryParams:
        if bool(self.endpoint) == bool(self.mcp_server_id):
            raise ValueError("memory.achMemory needs exactly one of `endpoint` or `mcpServerId`")
        return self


class AchMemoryMemory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["ach-memory"]
    ach_memory: AchMemoryParams = Field(alias="achMemory")


# ---------------------------------------------------------------------------
# channels block — routing optional (contract §2), handoff/hooks (contract §6)
# ---------------------------------------------------------------------------

CONVERSATIONAL_GITLAB_EVENTS = frozenset({"merge_request", "issue", "note"})
ChannelType = Literal["webhook", "webhook-script", "cron", "queue", "a2a", "openai"]

# Env names the Harness pins for every control script (contract §6). A config entry with one
# of these names would be silently discarded — reject it instead.
_RESERVED_HANDOFF_ENV = frozenset(
    {"ACH_WORKSPACE_KEY", "ACH_SESSION_KEY", "ACH_EVENT_ID", "ACH_CHANNEL", "ACH_HANDOFF_DIR",
     "ACH_INVOCATION_ID", "HOME"}
)
_RESERVED_HANDOFF_ENV_PREFIX = "ACH_EVENT_"


class RoutingBlock(BaseModel):
    """`channels[].routing` (contract §2) — both overrides optional and independent.

    An omitted override keeps the adapter default (generic webhook and queue have no default
    session and require `sessionKey`); a present one must be a non-empty template string.
    `workspaceKey: session` is a reserved keyword: one workspace per session.
    Template syntax/rendering is an adapter concern (Task 3), not validated here.
    """

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    workspace_key: str | None = Field(default=None, alias="workspaceKey")
    session_key: str | None = Field(default=None, alias="sessionKey")

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_null(cls, data: Any) -> Any:
        """A KEY PRESENT with value null is not the same as an OMITTED key (contract §2) —
        by the time a field validator runs, both already look like Python `None`, so this
        must inspect the raw wire dict before Pydantic merges in the field default (review I7).
        """
        if isinstance(data, dict):
            for key in ("workspaceKey", "sessionKey"):
                if key in data and data[key] is None:
                    raise ValueError(
                        f"routing.{key} is present but null — omit it to keep the adapter "
                        "default, or supply a non-empty template string"
                    )
        return data

    @field_validator("workspace_key", "session_key")
    @classmethod
    def _nonempty_if_present(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("routing override must be a non-empty template string")
        return v


class RateLimitKeyBlock(BaseModel):
    """One `channels[].rateLimit.perKey` entry: at most `maxPerHour` invocations per rendered key."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    key: str
    max_per_hour: int = Field(gt=0, alias="maxPerHour")

    @field_validator("key")
    @classmethod
    def _nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("rateLimit.perKey[].key must be a non-empty template string")
        return v


class RateLimitBlock(BaseModel):
    """`channels[].rateLimit`: invocations admitted per sliding hour. `maxPerHour` caps the
    whole channel; each `perKey` entry caps one rendered key template (same {{ }} context as
    routing). Every limit is optional and counted on its own."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    max_per_hour: int | None = Field(default=None, gt=0, alias="maxPerHour")
    per_key: list[RateLimitKeyBlock] = Field(default_factory=list, alias="perKey")


class WebhookAuthBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    type: Literal["gitlab_token", "hmac", "header_token", "none"] = "hmac"
    env: str | None = None
    header: str = ""

    @model_validator(mode="after")
    def _check(self) -> WebhookAuthBlock:
        if self.type != "none":
            if not self.env:
                raise ValueError(f"webhook.auth.env is required for type={self.type!r}")
            if not _ENV_NAME_RE.match(self.env):
                raise ValueError(f"webhook.auth.env is not a valid env alias: {self.env!r}")
        elif self.env is not None:
            raise ValueError("webhook.auth.env must be omitted when type='none'")
        return self


class WebhookBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    auth: WebhookAuthBlock = Field(default_factory=WebhookAuthBlock)
    gitlab_events: (
        list[
            Literal[
                "merge_request",
                "issue",
                "note",
                "push",
                "project_create",
                "project_rename",
                "project_transfer",
                "project_update",
                "repository_update",
            ]
        ]
        | None
    ) = Field(default=None, alias="gitlabEvents")
    bot_username: str | None = Field(default=None, alias="botUsername")
    trigger_users: list[str] | None = Field(default=None, alias="triggerUsers")
    merge_requests_only: bool = Field(default=False, alias="mergeRequestsOnly")


class A2AAuthBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    header: str = Field(default="x-a2a-custom-api-key")
    env: str

    @field_validator("env")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not _ENV_NAME_RE.match(v):
            raise ValueError(f"a2a.auth.env is not a valid env alias: {v!r}")
        return v


class A2ABlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["async"] = "async"
    auth: A2AAuthBlock


class OpenAIAuthBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    env: str

    @field_validator("env")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not _ENV_NAME_RE.match(v):
            raise ValueError(f"openai.auth.env is not a valid env alias: {v!r}")
        return v


class OpenAIBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auth: OpenAIAuthBlock


class CronBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule: str
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone: {v!r}") from exc
        return v


class QueueBlock(BaseModel):
    """Contract §3: the adapter confirms delivery on `Started`, never on completion.

    `ackMode` was a legacy `onComplete` selector (old-ach-agent) with no equivalent here —
    there is exactly one ACK semantic contract-wide, so it is not a configurable field.
    """

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    type: Literal["redis"] = "redis"
    key: str


def _check_declared_env(env: dict[str, str], secret_env: dict[str, SecretAlias], where: str) -> None:
    for name in (*env, *secret_env):
        if not _ENV_NAME_RE.match(name):
            raise ValueError(f"{where}: not a valid environment variable name: {name!r}")
        if name in _RESERVED_HANDOFF_ENV or name.startswith(_RESERVED_HANDOFF_ENV_PREFIX):
            raise ValueError(f"{where}: env name '{name}' is reserved by the harness")
    clash = set(env) & set(secret_env)
    if clash:
        raise ValueError(f"{where}: env name(s) in both env and secretEnv: {sorted(clash)}")


class ScriptBlock(BaseModel):
    """`channels[].script` (webhook-script handler).

    `env` carries literal selected values; `secretEnv` carries private alias NAMES only
    (contract §11: "Handoff/script env contiene literales seleccionados" /
    "secretEnv.<nombre>: {env: ...} contienen solo aliases privados").
    """

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    script: str
    env: dict[str, str] = Field(default_factory=dict)
    secret_env: dict[str, SecretAlias] = Field(default_factory=dict, alias="secretEnv")
    timeout_seconds: int = Field(default=120, gt=0, le=3600, alias="timeoutSeconds")

    @model_validator(mode="after")
    def _check(self) -> ScriptBlock:
        if not self.script.strip():
            raise ValueError("script: 'script' must not be empty")
        _check_declared_env(self.env, self.secret_env, "script")
        return self


class ControlEnvBlock(BaseModel):
    """`controlEnv`: the Agent's declared env for control hooks (spec §4.4) — literals in `env`,
    secret aliases in `secretEnv`. The resolved secrets are also what their output is redacted with."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    env: dict[str, str] = Field(default_factory=dict)
    secret_env: dict[str, SecretAlias] = Field(default_factory=dict, alias="secretEnv")

    @model_validator(mode="after")
    def _check(self) -> ControlEnvBlock:
        _check_declared_env(self.env, self.secret_env, "controlEnv")
        return self


class DeliveryBlock(BaseModel):
    """`channels[].delivery`: where the final result of a run is POSTed."""

    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    url: str = Field(pattern=_ENDPOINT_PATTERN)
    headers: dict[str, HeaderValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _headers_are_valid(self) -> DeliveryBlock:
        _check_headers(self.headers, "channels[].delivery.headers")
        return self


class ChannelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=False)

    name: str
    type: ChannelType
    concurrency: int = Field(default=1, gt=0)
    source: Literal["gitlab", "github", "generic"] | None = None
    routing: RoutingBlock | None = None
    rate_limit: RateLimitBlock | None = Field(default=None, alias="rateLimit")
    retry_lost_runs: bool | None = Field(default=None, alias="retryLostRuns")
    prompt: str | None = None
    webhook: WebhookBlock | None = None
    hooks: ChannelHooks | None = None
    script: ScriptBlock | None = None
    cron: CronBlock | None = None
    queue: QueueBlock | None = None
    a2a: A2ABlock | None = None
    openai: OpenAIBlock | None = None
    delivery: DeliveryBlock | None = None

    @property
    def retries_lost_runs(self) -> bool:
        """A run lost with its sandbox or its control is retried or resumed once, unless set false."""
        return self.type != "webhook-script" and self.retry_lost_runs is not False

    @model_validator(mode="after")
    def _check_type_block_coherence(self) -> ChannelConfig:
        t = self.type
        if t == "webhook-script":
            if self.webhook is None:
                raise ValueError(f"channel '{self.name}': webhook-script requires a webhook block")
            if self.script is None:
                raise ValueError(f"channel '{self.name}': webhook-script requires a script block")
            for field, wire_name in (("prompt", "prompt"), ("hooks", "hooks"), ("rate_limit", "rateLimit"),
                                     ("retry_lost_runs", "retryLostRuns")):
                if getattr(self, field) is not None:
                    raise ValueError(f"channel '{self.name}': webhook-script forbids '{wire_name}'")
            if self.source != "gitlab":
                raise ValueError(f"channel '{self.name}': webhook-script requires source=gitlab")
            if self.webhook.gitlab_events is None:
                raise ValueError(
                    f"channel '{self.name}': webhook-script requires webhook.gitlabEvents"
                )
        elif getattr(self, t) is None:
            article = "an" if t in ("a2a", "openai") else "a"
            raise ValueError(f"channel '{self.name}': type='{t}' requires {article} '{t}' block")

        if t in ("webhook", "webhook-script") and self.source is None:
            raise ValueError(f"channel '{self.name}': type='{t}' requires 'source'")
        if (t == "webhook" and self.webhook is not None and self.webhook.gitlab_events
                and (self.routing is None or self.routing.session_key is None)):
            extra = sorted(set(map(str, self.webhook.gitlab_events)) - CONVERSATIONAL_GITLAB_EVENTS)
            if extra:
                raise ValueError(
                    f"channel '{self.name}': type='webhook' routes {extra} only with routing.sessionKey "
                    "(project/system events carry no merge request or issue)"
                )
        needs_session = t == "queue" or (t == "webhook" and self.source == "generic")
        if needs_session and (self.routing is None or self.routing.session_key is None):
            raise ValueError(
                f"channel '{self.name}': routing.sessionKey is required "
                "(this source has no standard conversation identity)"
            )
        for foreign in ("webhook", "cron", "queue", "a2a", "openai"):
            allowed = foreign == t or (t == "webhook-script" and foreign == "webhook")
            if not allowed and getattr(self, foreign) is not None:
                raise ValueError(f"channel '{self.name}': type='{t}' forbids '{foreign}' block")
        if t == "openai" and self.routing is not None and self.routing.session_key is not None:
            raise ValueError(
                f"channel '{self.name}': type='openai' forbids routing.sessionKey "
                "(the session comes from the conversation)"
            )
        if t != "webhook-script" and self.script is not None:
            raise ValueError(f"channel '{self.name}': type='{t}' forbids 'script' block")
        if self.delivery is not None and t not in ("webhook", "cron", "queue"):
            raise ValueError(f"channel '{self.name}': type='{t}' forbids 'delivery'")
        return self


# ---------------------------------------------------------------------------
# infrastructure block (contract v2 §3.1 — facadeEndpoint only; the host owns the rest)
# ---------------------------------------------------------------------------

# Review I5: the dispatch requires "TLS endpoints" and "bounded emptyDir" — these are typed
# strings today with no invariant enforced. Shared leaf checks, reused by the
# endpoint field below AND by PublicConfig/ExecutionBootstrap's own independent
# leaf models in public.py (imported from here, not redefined — those two are validated as
# standalone documents in their own right, not merely copied from an already-checked
# RuntimeConfig, so they need the same checks applied to their own fields).

# Single source for BOTH the Python check and the RAW Pydantic JSON Schema export (via
# `Field(json_schema_extra={"pattern": ENDPOINT_PATTERN})` below) — fix-2's gap C re-check:
# patching a schema dict in a test fixture after the fact is not the same as the actual
# `Model.model_json_schema()` export already carrying the constraint, which is what an
# external consumer (ACH, or anyone else calling it directly) actually gets. No
# `(?!...)`/`(?=...)` — plain anchored-at-start pattern, RE2-safe.
#
# Task-1 scope reset: the control/execution endpoints are plain in-cluster Service DNS
# (`http://agent-<agent name>.<namespace>.svc:8081`, `/facades`) — compulsory HTTPS implied an
# issuer-dependent transport this boundary no longer owns (D2 covers authenticated
# application calls separately). Validation now only requires an ordinary http(s) endpoint
# with a host, not a specific scheme.
ENDPOINT_PATTERN = r"^https?://[^/\s]+"
_ENDPOINT_RE = re.compile(ENDPOINT_PATTERN)


def _require_endpoint(v: str, field: str) -> str:
    if not _ENDPOINT_RE.match(v):
        raise ValueError(f"{field} must be an http(s):// endpoint with a host, not {v!r}")
    return v


class InfrastructureBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    facade_endpoint: str | None = Field(
        default=None, alias="facadeEndpoint", json_schema_extra={"pattern": ENDPOINT_PATTERN}
    )

    @field_validator("facade_endpoint")
    @classmethod
    def _check_endpoint(cls, v: str | None) -> str | None:
        return None if v is None else _require_endpoint(v, "infrastructure.facadeEndpoint")


# ---------------------------------------------------------------------------
# Root RuntimeConfig
# ---------------------------------------------------------------------------


class RuntimeConfig(BaseModel):
    """The complete resolved wire object `W` (contract §5/§11) minus no field at all.

    `configVersion` IS a member of this model (and of W) — compute_config_version() only
    excludes it from the bytes being hashed, it is not absent from the schema.
    """

    model_config = ConfigDict(
        extra="forbid", strict=True, validate_by_alias=True, validate_by_name=False
    )

    schema_version: Literal["workspace-v3"] = Field(alias="schemaVersion")
    agent: AgentIdentity
    config_version: str = Field(alias="configVersion", pattern=r"^[0-9a-f]{64}$")
    capability: CapabilityBlock
    engine: EngineBlock
    limits: LimitsBlock
    workspace: WorkspaceBlock
    artifacts: ArtifactsBlock
    channels: list[ChannelConfig] = Field(default_factory=list)
    prompt: PromptBlock | None = None
    hooks: HooksBlock = Field(default_factory=HooksBlock)
    control_env: ControlEnvBlock | None = Field(default=None, alias="controlEnv")
    memory: AchMemoryMemory | None = None
    infrastructure: InfrastructureBlock = Field(default_factory=InfrastructureBlock)

    @cached_property
    def model(self) -> ModelBlock:
        """The selected server's model as the runtime's provider-neutral block."""
        if self.capability.ach is not None:
            m = self.capability.ach.model
            return ModelBlock.model_validate(
                {"name": m.name, "type": m.type, "params": m.params, "thinking": m.thinking.model_dump()}
            )
        m = self.capability.standalone.model
        return ModelBlock.model_validate(
            {"name": m.name, "type": m.type, "params": m.params, "thinking": m.thinking.model_dump()}
        )

    @cached_property
    def identity_environment(self) -> str:
        """Metrics/run-record environment label: the ACH environment, else the namespace."""
        if self.capability.ach is not None:
            return self.capability.ach.environment
        return self.agent.namespace

    @model_validator(mode="after")
    def _pi_takes_openai_models_only(self) -> RuntimeConfig:
        if self.engine.type == "pi" and self.model.type != "openai":
            raise ValueError(
                f"engine.type 'pi' does not support model.type {self.model.type!r}: pi takes openai models only"
            )
        return self

    @model_validator(mode="after")
    def _memory_fits_the_capability_server(self) -> RuntimeConfig:
        if self.memory is None:
            return self
        params = self.memory.ach_memory
        if self.capability.ach is not None:
            extra = {server.name for server in self.capability.ach.mcp_servers}
            if params.mcp_server_id in extra and params.auth is not None and params.auth.type == "ach":
                raise ValueError(
                    f"memory.achMemory.auth.type 'ach' would send the ACH credential to "
                    f"capability.ach.mcpServers {params.mcp_server_id!r}"
                )
            return self
        if params.auth is not None and params.auth.type == "ach":
            raise ValueError("memory.achMemory.auth.type 'ach' requires capability.server 'ach'")
        names = {server.name for server in self.capability.standalone.mcp_servers}
        if params.mcp_server_id and params.mcp_server_id not in names:
            raise ValueError(
                f"memory.achMemory.mcpServerId {params.mcp_server_id!r} "
                "is not a capability.standalone.mcpServers name"
            )
        return self

    @model_validator(mode="after")
    def _shared_handoff_requires_single_session(self) -> RuntimeConfig:
        replaces_handoff = any(
            c.hooks is not None and c.hooks.run_start is not None
            and c.hooks.run_start.control is not None and c.hooks.run_start.control.files == "handoff"
            for c in self.channels
        )
        if replaces_handoff and self.workspace.max_concurrent_sessions != 1:
            raise ValueError(
                "hooks.runStart.control.files: handoff replaces the shared Workspace directory: "
                "workspace.maxConcurrentSessions must be 1"
            )
        return self

    @model_validator(mode="after")
    def _hook_and_handoff_timeouts_fit_the_lane(self) -> RuntimeConfig:
        limit = self.limits.max_invocation_seconds
        for channel in self.channels:
            run_start = channel.hooks.run_start if channel.hooks is not None else None
            blocks = {
                "script": channel.script,
                "hooks.runStart.control": run_start.control if run_start is not None else None,
                "hooks.runStart.sandbox": run_start.sandbox if run_start is not None else None,
            }
            for field, block in blocks.items():
                if block is not None and block.timeout_seconds > limit:
                    raise ValueError(
                        f"channel '{channel.name}': {field}.timeoutSeconds "
                        f"({block.timeout_seconds}) exceeds limits.maxInvocationSeconds ({limit})"
                    )
        for hook_name in ("session_start", "session_restore"):
            hook = getattr(self.hooks, hook_name)
            if hook is not None and hook.sandbox.timeout_seconds > limit:
                raise ValueError(
                    f"hooks.{hook_name}.timeoutSeconds ({hook.sandbox.timeout_seconds}) exceeds "
                    f"limits.maxInvocationSeconds ({limit})"
                )
        return self


def parse_config(raw: dict[str, Any]) -> RuntimeConfig:
    """Validate an already-decoded resolved wire dict and verify its configVersion.

    Hashes/validates the ORIGINAL wire `raw` before Pydantic fills any default or normalizes
    presence (contract §5: "el consumidor verifica ese mismo objeto antes de aplicar defaults
    internos"). Does not detect duplicate keys — ordinary JSON decoding never does (a later
    key wins), whether `raw` arrived as bytes via load_config_json or already as a dict.

    Raises `ConfigError` for every rejection on this boundary — ingress (Unicode/numeric),
    hash mismatch and schema validation alike (review M1: these used to leak
    `CanonicalizationError` for the first kind and `ConfigError` for the rest, so a caller
    catching only `ConfigError` missed ingress failures).
    """
    if not isinstance(raw, dict):
        raise ConfigError("config root must be an object")
    if raw.get("schemaVersion") in ("workspace-v1", "workspace-v2"):
        raise ConfigError(
            f"{raw['schemaVersion']} is not supported; see docs/schemas/ach-runtime-contract-v3.md"
        )
    try:
        validate_json_value(raw)
    except CanonicalizationError as exc:
        raise ConfigError(str(exc)) from exc

    supplied = raw.get("configVersion")
    if not isinstance(supplied, str) or not re.fullmatch(r"[0-9a-f]{64}", supplied):
        raise ConfigError(f"configVersion must be 64 lowercase hex characters: {supplied!r}")
    try:
        expected = compute_config_version(raw)
    except CanonicalizationError as exc:
        raise ConfigError(str(exc)) from exc
    if supplied != expected:
        raise ConfigError(f"configVersion mismatch: supplied {supplied!r}, computed {expected!r}")

    try:
        # strict=True at call time, not just in RuntimeConfig.model_config: Pydantic v2 does
        # NOT propagate a model's own `strict` config into independently-configured nested
        # models (LimitsBlock, WorkspaceBlock, ...) — only the call-time override does, and
        # without it `maxSteps: true` / `idleTimeoutSeconds: "300"` would silently coerce.
        return RuntimeConfig.model_validate(raw, strict=True)
    except ValidationError as exc:
        raise ConfigError(str(exc)) from exc
