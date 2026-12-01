# SPDX-License-Identifier: Apache-2.0
"""Real Harness component assembly for the configured mini-harness path."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
import re
import shutil
import ssl
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from typing import Any

import httpx
from fastapi import FastAPI
from starlette.routing import Mount

from ach_runtime import __version__
from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.channels.routing import route
from ach_runtime.config.public import ExecutionBootstrap, PublicConfig, public_config
from ach_runtime.config.schema import AchServer, ControlRunStart, HeaderLiteral, HeaderValue, RuntimeConfig, SecretAlias
from ach_runtime.execution.wire import CancelRequest, RunStartContext, RunStatus, StartRequest
from ach_runtime.facades._memory_client import (
    TOOLS_SPEC,
    excluded_mcp_server_ids,
    prepare_ach_memory,
    resolve_ach_memory_auth,
    resolve_endpoint,
    resolve_project,
)
from ach_runtime.facades._proxy import ProcessIdentity, with_identity_headers
from ach_runtime.facades.a2a import A2AEgressFacade
from ach_runtime.facades.mcp import McpFacade
from ach_runtime.facades.memory import AchMemoryFacade
from ach_runtime.facades.artifacts import ArtifactFacade, ArtifactOperations
from ach_runtime.facades.model import ModelFacade, public_catalog
from ach_runtime.facades.progress import TOOL_NAME as INFORM_USER_TOOL, ProgressFacade
from ach_runtime.harness.admission import (
    Admission,
    AdmissionTicket,
    ChannelRateLimit,
    RecoveredRun,
    ScriptAdmissionTicket,
    WorkspaceOwnerLost,
    _journal_call,
)
from ach_runtime.harness.refs import invocation_digest
from ach_runtime.harness.result_delivery import ResultDelivery
from ach_runtime.harness.delivery import Delivery, GatewayUnavailable, StartOutcomeUnknown
from ach_runtime.observability.metrics import WORKSPACE_START_SECONDS
from ach_runtime.observability.runs import log_started, register_secrets
from ach_runtime.harness.hydrate import (
    HydratedCatalog,
    HydrationInput,
    Hydrator,
    McpServerEntry,
    stage_context,
    standalone_catalog,
)
from ach_runtime.harness.hosted import HostedSource
from ach_runtime.harness.keys import Exchange, KeySource
from ach_runtime.harness.lifecycle import Lifecycle
from ach_runtime.harness.handoff import _event_env
from ach_runtime.harness.runstart import ControlOutcome, run_control_hook
from ach_runtime.harness.skills import SkillsError, fetch_skills
from ach_runtime.harness.scripts import run_webhook_script
from ach_runtime.harness.transfer import put_archive
from ach_runtime.storage.archive import _run_owned, pack
from ach_runtime.harness.tokens import engine_bearer, engine_verify_key, facade_token, load_harness_key
from ach_runtime.harness.tokens import WorkspaceAuthenticationFailed, authenticate_facade
from ach_runtime.harness.workspaces import (
    ReleaseMismatch,
    WorkspaceAssemblyUnavailable,
    WorkspaceEndpoint,
    WorkspaceManager,
    WorkspaceSource,
    instance_changed,
)
from ach_runtime.harness.journal import EventJournal
from ach_runtime.storage.config import records_storage_from_env, storage_from_env
from ach_runtime.storage.api import ArtifactProducer
from ach_runtime.storage.refs import StateRef

log = logging.getLogger(__name__)
_TEMPLATE = re.compile(r'\{\{\s*([A-Za-z0-9_.\-]+)(?:\s*\|\s*(?:default\(\s*"([^"]*)"\s*\)|(json)))?\s*\}\}')
_MISSING = object()
# Longest a facade call waits for adoption to publish its unit; the unit's own client timeout bounds it anyway.
_ADOPTION_WAIT_SECONDS = 30.0
RESUME_EVENT_TYPE = "resume"
RESUME_PROMPT = (
    "The ACH control restarted while you were working. Model and tool calls made during "
    "the restart may have failed with connection errors. Continue the task where you "
    "left off, and repeat any tool call whose result you did not get."
)
RETRY_NOTICE = (
    "A previous attempt at this request was interrupted when its sandbox was lost. Its "
    "actions may already have taken effect: before repeating one with side effects (a "
    "comment, a ticket, a message, a write), check whether it already happened."
)
# A Workspace object name (`refs.workspace_name`) is long enough to look like a token,
# so it is matched first, as group 1, and kept verbatim.
_SECRET = re.compile(
    r"(?i)(\bagent-[a-z0-9-]+-[0-9a-f]{20}(?![A-Za-z0-9_\-]))"
    r"|(?:://[^/\s@]*@|bearer\s+\S+|authorization\S*\s*[:=]\s*\S+"
    r"|\b\w*(?:token|secret|password|passwd|api[_-]?key|key)\w*\s*[:=]\s*\S+|\b[A-Za-z0-9_\-]{32,}\b"
    r"|\b(?:ek|sk)[-_][A-Za-z0-9_\-]+)"
)


def _failure_reason(exc: BaseException, limit: int = 300) -> str:
    """'<ExcType>: <message>' with credential-looking text redacted and length capped."""
    return _safe_reason(f"{type(exc).__name__}: {exc}", limit)


def _safe_reason(text: str, limit: int) -> str:
    text = _SECRET.sub(lambda m: m.group(1) or "[redacted]", text)
    return text if len(text) <= limit else text[:limit] + "..."


def _clock() -> datetime:
    return datetime.now(timezone.utc)


def _json_or_empty(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _alarm(
    reason: str, ticket: AdmissionTicket | ScriptAdmissionTicket | RecoveredRun | None = None
) -> None:
    from ach_runtime.observability import alarm

    known_reasons = {
        "admission queue capacity rejected": "limit_reached",
        "rate limit rejected": "limit_reached",
        "deadline exceeded while queued": "limit_reached",
        "deadline exceeded before permit wait": "limit_reached",
        "deadline exceeded while waiting for script permits": "limit_reached",
        "deadline exceeded immediately before script spawn": "limit_reached",
        "deadline exceeded while waiting for permits": "limit_reached",
        "deadline exceeded immediately before delivery": "limit_reached",
        "invocation deadline exceeded": "limit_reached",
        "deadline cancellation was not confirmed": "limit_reached",
        "recovered Started outcome is unknown": "start_outcome_unknown",
        "run start failed": "start_failed",
        "webhook script runner failed": "start_failed",
        "Workspace owner is not published; run ownership remains held": "run_outcome_unknown",
        "Workspace owner was lost; run outcome is unknown": "run_outcome_unknown",
        "run observation is unavailable; ownership remains held": "run_outcome_unknown",
        "gateway_unavailable": "gateway_unavailable",
        "lost run retried": "run_retried",
        "Harness lifecycle tick failed": "lifecycle_tick_failed",
        "Harness Workspace persistence failed": "persistence_failed",
        "Harness session persistence failed": "persistence_failed",
        "Harness suspend hook failed": "suspend_hook_failed",
    }
    if reason.startswith("recovered run observation failed:"):
        kind = "run_outcome_unknown"
    else:
        kind = known_reasons.get(reason, "run_outcome_unknown")
    alarm(
        kind,
        invocation_id=getattr(ticket, "invocation_id", None),
        workspace_ref=getattr(ticket, "workspace_ref", None),
        session_ref=getattr(ticket, "session_ref", None),
    )


def _delivery_alarm(reason: str, ticket: AdmissionTicket) -> None:
    from ach_runtime.observability import alarm

    alarm("start_outcome_unknown", invocation_id=ticket.invocation_id,
          workspace_ref=ticket.workspace_ref, session_ref=ticket.session_ref)


def _render_prompt(template: str, context: dict[str, Any]) -> str:
    """Legacy deterministic {{ }} substitution: plain, default, json; no Jinja."""
    cursor = 0
    parts: list[str] = []
    for match in _TEMPLATE.finditer(template):
        literal = template[cursor:match.start()]
        if "{{" in literal or "}}" in literal:
            raise WorkspaceAssemblyUnavailable("unsupported prompt template syntax")
        parts.append(literal)
        path, default, as_json = match.groups()
        raw: Any = context
        for segment in path.split("."):
            if isinstance(raw, dict) and segment in raw:
                raw = raw[segment]
            elif isinstance(raw, list) and segment.isdigit() and int(segment) < len(raw):
                raw = raw[int(segment)]
            else:
                raw = _MISSING
                break
        if raw is _MISSING:
            parts.append(default or "" if default is not None else "")
        elif as_json:
            parts.append(json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str))
        elif isinstance(raw, (str, int, float, bool)):
            parts.append(str(raw))
        elif default is not None:
            parts.append(default)
        else:
            parts.append("")
        cursor = match.end()
    suffix = template[cursor:]
    if "{{" in suffix or "}}" in suffix:
        raise WorkspaceAssemblyUnavailable("unsupported prompt template syntax")
    parts.append(suffix)
    return "".join(parts)


@dataclass(slots=True)
class Control:
    config: RuntimeConfig
    key: bytes
    verify_key: str
    catalog: HydratedCatalog
    public: PublicConfig
    storage: Any
    source: WorkspaceSource
    manager: WorkspaceManager
    delivery: Delivery
    admission: Admission
    model_facade: ModelFacade
    mcp_facade: McpFacade
    memory_facade: AchMemoryFacade | None
    a2a_facade: A2AEgressFacade | None
    artifact_facade: ArtifactFacade | None
    progress_facade: ProgressFacade | None
    mini_client: httpx.AsyncClient
    facade_transport: httpx.AsyncBaseTransport | None = None
    # Standalone skills, downloaded at start and packed into every session's context.
    local_context: Path | None = None
    # `ach-agent run` only: skill folders on disk, copied over the context on every transfer.
    local_skills: dict[str, Path] = field(default_factory=dict)
    facade_clients: list[httpx.AsyncClient] = field(default_factory=list)
    _prepared: dict[str, tuple[WorkspaceEndpoint, Any]] = field(default_factory=dict)
    _started_run: dict[str, str] = field(default_factory=dict)
    _stopping: bool = False
    # A hosted run lives in its own sandbox, which a stopping control leaves to the next one.
    runs_outlive_control: bool = False
    lifecycle: Lifecycle | None = None
    result_delivery: ResultDelivery | None = None
    _private_env: dict[str, str] = field(default_factory=dict, repr=False)
    ach_key: KeySource | None = field(default=None, repr=False)
    _memory_auth: Any = field(default=None, repr=False)
    # Resolved upstream header values (log redaction) and per-upstream headers for the facades.
    upstream_secrets: tuple[str, ...] = field(default=(), repr=False)
    # False when the catalog carries no per-token cost: run cost is then reported unpriced.
    _priced: bool = True
    _model_headers: dict[str, str] = field(default_factory=dict, repr=False)
    _mcp_headers: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    # I7: resolved memory endpoint/project/private headers/identity, populated by assemble
    # only -- never PublicConfig/StartRequest/catalog. `_memory_configured` distinguishes
    # "no memory block at all" (skip prepare entirely) from "configured but unresolved"
    # (still call prepare_ach_memory, which owns its own degraded text).
    _memory_configured: bool = field(default=False, repr=False)
    _memory_endpoint: str = field(default="", repr=False)
    _memory_project: str = field(default="", repr=False)
    _memory_headers: dict[str, str] = field(default_factory=dict, repr=False)
    _memory_identity: Any = field(default=None, repr=False)
    # Workspaces running a workspace hook: not yet (start) or no longer (stop) published in
    # manager._active, but their hook may call the facades (`ach-mcp`).
    _hook_endpoints: dict[str, WorkspaceEndpoint] = field(default_factory=dict, repr=False)
    # A2A event emitters per running invocation, registered by the A2A bridge while it waits.
    progress: dict[str, list[Callable[[str], Awaitable[None]]]] = field(default_factory=dict, repr=False)
    # `report_failure` reasons per running invocation; removed with the invocation's progress emitters.
    failures: dict[str, str] = field(default_factory=dict, repr=False)
    # Invocations an A2A caller cancelled: a queued one never starts, a running one is cancelled
    # in its Workspace like a run past its deadline.
    cancel_requested: set[str] = field(default_factory=set, repr=False)
    # Runs already terminal when this control adopted their Workspace, by invocation id.
    finished_runs: dict[str, Any] = field(default_factory=dict, repr=False)
    # Invocations on their one retry after a run lost with its sandbox.
    _retrying: set[str] = field(default_factory=set, repr=False)
    # Runs adopted after a restart, by invocation id: each settles to its final outcome.
    _recovery_outcomes: dict[str, asyncio.Future] = field(default_factory=dict, repr=False)
    # Accepted events kept until their run reached a sandbox; None without operator storage.
    journal: EventJournal | None = field(default=None, repr=False)
    # This attempt's prompt base and runStart.control staged dir, by invocation id, for _prepare.
    _hook_inputs: dict[str, tuple[str, Path | None]] = field(default_factory=dict, repr=False)

    async def _owned_live(self, claim: str) -> bool:
        # No I/O (spec 6.3). The only wait is for adoption of the units that already run: a
        # unit's facade call that lands before its endpoint is published is not foreign.
        if self._owned_now(claim):
            return True
        await self.manager.wait_adopted(_ADOPTION_WAIT_SECONDS)
        return self._owned_now(claim)

    def _owned_now(self, claim: str) -> bool:
        for endpoint in (*self.manager.active_endpoints().values(), *self._hook_endpoints.values()):
            if endpoint.name == claim and not self.manager.is_lost(endpoint.instance_id):
                return True
        return False

    def _session_run(self, session_ref: str) -> str:
        """The invocation running in `session_ref`, "" if none. Admission runs one at a time
        per session, so the facades address a session and its engine config stays the same
        across runs; a per-run URL would restart the engine on every run."""
        for invocation_id, (_, request) in self._prepared.items():
            if request.session_ref == session_ref:
                return invocation_id
        recovered = self.admission.recovered_session_run(session_ref)
        return recovered.invocation_id if recovered is not None else ""

    async def artifact_operations(self, token: str, session_ref: str) -> ArtifactOperations:
        """Resolve artifact ownership only from this live Workspace and run records."""
        claim = await authenticate_facade(self.key, token, owned_workspace=self._owned_live)
        endpoint = next(
            (item for item in self.manager.active_endpoints().values() if item.name == claim), None
        )
        if endpoint is None:
            raise WorkspaceAuthenticationFailed(claim)

        invocation_id = self._session_run(session_ref)
        prepared = self._prepared.get(invocation_id)
        if prepared is not None:
            prepared_endpoint, request = prepared
            if (
                request.invocation_id != invocation_id
                or request.workspace_ref != endpoint.ref.workspace_ref
                or prepared_endpoint.ref != endpoint.ref
                or prepared_endpoint.name != endpoint.name
                or prepared_endpoint.instance_id != endpoint.instance_id
                or request.deadline_at <= _clock()
            ):
                raise WorkspaceAuthenticationFailed(claim)
            session_ref = request.session_ref
        else:
            recovered = self.admission.recovered_run(invocation_id)
            if recovered is None or (
                recovered.invocation_id != invocation_id
                or recovered.workspace_ref != endpoint.ref.workspace_ref
                or recovered.instance_id != endpoint.instance_id
                or recovered.deadline_at <= _clock()
            ):
                raise WorkspaceAuthenticationFailed(claim)
            session_ref = recovered.session_ref

        owner = StateRef(
            agent=self.config.agent,
            workspace_ref=endpoint.ref.workspace_ref,
            domain="workspace",
        )
        return ArtifactOperations(
            storage=self.storage,
            owner=owner,
            producer=ArtifactProducer(session_ref=session_ref, invocation_id=invocation_id),
            policy=self.config.artifacts,
            workspace_name=claim,
            key=self.key,
            owned_workspace=self._owned_live,
        )

    async def _facade_run(self, token: str, session_ref: str) -> str | None:
        """The invocation running in `session_ref`, if it belongs to the token's Workspace."""
        claim = await authenticate_facade(self.key, token, owned_workspace=self._owned_live)
        invocation_id = self._session_run(session_ref)
        prepared = self._prepared.get(invocation_id)
        if prepared is None:
            return None
        if prepared[0].name != claim:
            raise WorkspaceAuthenticationFailed(claim)
        return invocation_id

    async def report_failure(self, token: str, session_ref: str, reason: str) -> bool:
        """Record that the run in `session_ref` failed its task; its A2A caller sees `failed`."""
        invocation_id = await self._facade_run(token, session_ref)
        if invocation_id is None:
            return False
        self.failures[invocation_id] = reason
        return True

    async def inform_user(self, token: str, session_ref: str, message: str) -> bool:
        """Send `message` to the callers (A2A or OpenAI stream) waiting on the run in
        `session_ref`, if the run belongs to the token's Workspace. False when nobody is listening."""
        invocation_id = await self._facade_run(token, session_ref)
        if invocation_id is None:
            return False
        emitters = tuple(self.progress.get(invocation_id, ()))
        for emit in emitters:
            await emit(message)
        return bool(emitters)

    def _catalog_for(self, endpoint: WorkspaceEndpoint) -> dict[str, Any]:
        facade = self.public.infrastructure.facade_endpoint.rstrip("/")
        token = facade_token(self.key, endpoint.name)
        excluded = set(self.config.capability.filter.exclude.mcp_servers)
        if self.config.memory is not None:
            params = self.config.memory.ach_memory
            servers = {item.id: item.endpoint for item in self.catalog.mcp_servers}
            excluded.update(excluded_mcp_server_ids(
                mcp_server_id=params.mcp_server_id, endpoint=params.endpoint, mcp_servers=servers
            ))
        memory_url: str | None = None
        if self.memory_facade is not None:
            memory_url = f"{facade}/memory/memory/"
        artifact_url: str | None = None
        if self.artifact_facade is not None:
            artifact_url = f"{facade}/artifacts"
        mcp_urls = {
            server.id: f"{facade}/mcp/mcp/{server.id}"
            for server in self.catalog.mcp_servers
            if server.id not in excluded
        }
        if self.a2a_facade is not None:
            mcp_urls["a2a"] = f"{facade}/a2a/a2a/"
        if self.progress_facade is not None:
            mcp_urls["progress"] = f"{facade}/progress"
        result = public_catalog(
            self.catalog,
            provider_id=self.config.model.type,
            model_url=f"{facade}/model",
            token=token,
            mcp_urls=mcp_urls,
            memory_url=memory_url,
            artifact_url=artifact_url,
        )
        if self._memory_configured:
            # I7: the active memory tools instructions; engine/config.py composes it once
            # with the resolved persona.
            result["memoryToolsSpec"] = TOOLS_SPEC
        return result

    def _headers(self, endpoint: WorkspaceEndpoint) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {engine_bearer(self.key, endpoint.name)}",
            "X-ACH-Instance-Id": endpoint.instance_id,
        }

    async def _mini_json(self, endpoint: WorkspaceEndpoint, method: str, path: str,
                         payload: dict[str, Any] | None = None, *,
                         timeout: float = 10) -> tuple[int, Any]:
        try:
            async with asyncio.timeout(timeout):
                response = await self.mini_client.request(
                    method, endpoint.base_url.rstrip("/") + path,
                    headers=self._headers(endpoint), json=payload, timeout=timeout,
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            raise WorkspaceAssemblyUnavailable("mini-harness connection failed") from exc
        if response.headers.get("X-ACH-Instance-Id") != endpoint.instance_id:
            if instance_changed(response, endpoint):
                self.manager.report_lost(endpoint)
            raise WorkspaceAssemblyUnavailable("mini-harness instance ID did not match observation")
        try:
            body = response.json()
        except ValueError as exc:
            raise WorkspaceAssemblyUnavailable("mini-harness returned invalid JSON") from exc
        return response.status_code, body

    _HEALTH_POLL_INTERVAL_SECONDS = 0.1
    _WATCH_FAST_SECONDS = 5.0
    _HEALTH_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

    async def wait_mini_health(self, base_url: str, name: str, deadline: float) -> str:
        """Poll `/healthz` until the unit answers; return the instance ID it reports.

        The ID comes from the process, never from the host (contract 5.6). Only a connection
        failure or a retryable status (408/429/500/502/503/504) is retried; anything else
        fails at once. A unit of another release is a probe failure."""
        headers = {"Authorization": f"Bearer {engine_bearer(self.key, name)}"}
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkspaceAssemblyUnavailable(f"mini-harness health check timed out for {name}")
            try:
                async with asyncio.timeout(min(10.0, remaining)):
                    response = await self.mini_client.get(base_url.rstrip("/") + "/healthz", headers=headers)
            except (httpx.TransportError, TimeoutError):
                response = None
            if response is None or response.status_code in self._HEALTH_RETRYABLE_STATUSES:
                await asyncio.sleep(min(self._HEALTH_POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
                continue
            instance_id = response.headers.get("X-ACH-Instance-Id", "")
            if response.status_code != 200 or not instance_id:
                raise WorkspaceAssemblyUnavailable(f"mini-harness health check rejected: {response.status_code}")
            body = _json_or_empty(response)
            release = body.get("release")
            if release != __version__:
                # The caller decides what this means (see ReleaseMismatch).
                raise ReleaseMismatch(
                    f"execution unit runs release {release!r}, control runs {__version__!r}", instance_id,
                )
            boot = body.get("bootSeconds")
            if isinstance(boot, (int, float)) and not isinstance(boot, bool) and boot >= 0:
                WORKSPACE_START_SECONDS.labels(phase="boot").observe(boot)
            return instance_id

    async def run_workspace_hook(self, endpoint: WorkspaceEndpoint, phase: str, *,
                                 restored: bool = False) -> None:
        """Run workspaceStart (`phase="start"`) or workspaceStop (`"stop"`) in the pod.
        A fresh pod has no config yet, so start configures it first (idempotent)."""
        hooks = self.config.hooks
        hook = hooks.workspace_start if phase == "start" else hooks.workspace_stop
        if hook is None:
            return
        key = endpoint.ref.workspace_ref
        self._hook_endpoints[key] = endpoint
        try:
            if phase == "start":
                await self.configure_workspace(endpoint)
            status, body = await self._mini_json(
                endpoint, "POST", f"/workspace/hooks/{phase}",
                {"restored": restored} if phase == "start" else None,
                timeout=hook.sandbox.timeout_seconds + 10,
            )
        finally:
            self._hook_endpoints.pop(key, None)
        if status != 200:
            message = body.get("message") if isinstance(body, dict) else None
            raise WorkspaceAssemblyUnavailable(
                f"workspace{phase.capitalize()} hook failed: {message or status}"
            )

    async def configure_workspace(self, endpoint: WorkspaceEndpoint) -> None:
        status, body = await self._mini_json(
            endpoint, "POST", "/configure",
            {"public": _public_wire(self.public),
             "catalog": self._catalog_for(endpoint)},
        )
        if status != 200 or body != {"configVersion": self.public.config_version}:
            raise WorkspaceAssemblyUnavailable("mini-harness configure did not confirm configVersion")
        status, _ = await self._mini_json(endpoint, "GET", "/readyz")
        if status != 200:
            raise WorkspaceAssemblyUnavailable("mini-harness is not ready after configure")

    async def reconnect_workspace(self, endpoint: WorkspaceEndpoint) -> None:
        if self.lifecycle is not None and self.config.workspace.persistence.type == "s3":
            writer = await self.storage.current_writer(self.lifecycle.workspace_state_ref(endpoint))
            if writer is not None and writer != endpoint.instance_id:
                # The pod was recreated outside the Harness (e.g. node loss while control was
                # down): its Workspace directory is empty. Restore exactly as for a fresh activation.
                await self.lifecycle.restore_workspace(endpoint)
        await self.configure_workspace(endpoint)
        try:
            records = await self.delivery.list_runs(endpoint)
        except Exception as exc:
            raise WorkspaceAssemblyUnavailable("mini-harness returned invalid run inventory") from exc
        identities: set[str] = set()
        for record in records:
            if record.workspace_ref != endpoint.ref.workspace_ref:
                raise WorkspaceAssemblyUnavailable("mini-harness run inventory identity did not match its owner")
            if record.invocation_id in identities:
                raise WorkspaceAssemblyUnavailable("mini-harness run inventory contained duplicate identities")
            identities.add(record.invocation_id)
        for record in records:
            if record.state in {"completed", "failed", "cancelled", "skipped"}:
                self.finished_runs[record.invocation_id] = record
                # A unit of an earlier release keeps no read mark: its records count as delivered.
                if record.observed or "observed" not in record.model_fields_set:
                    continue
                try:
                    read = await asyncio.wait_for(
                        self.delivery.status(endpoint, record.invocation_id, observe=True), timeout=5)
                except Exception:  # noqa: BLE001 - unproven: recover nothing rather than twice
                    continue
                if not read.observed:
                    self._track(record.invocation_id, self._settle(self._own_mark(read)))
                continue
            try:
                recovered = self.admission.recover(
                    invocation_id=record.invocation_id,
                    channel=record.channel,
                    workspace_ref=record.workspace_ref,
                    session_ref=record.session_ref,
                    config_version=record.config_version,
                    deadline_at=record.deadline_at,
                    instance_id=endpoint.instance_id,
                    run_id=record.run_id,
                    observer=lambda record=record: self._observe_and_keep(endpoint, record),
                )
            except (ValueError, RuntimeError) as exc:
                raise WorkspaceAssemblyUnavailable("mini-harness run inventory ownership conflicted") from exc
            self._track(record.invocation_id, self._settle_recovered(recovered))

    def _resume_invocation_id(self, channel: str, invocation_id: str) -> str:
        return invocation_digest(self.config.agent.uid, channel, f"resume:{invocation_id}")

    def _resumable(self, status: RunStatus) -> bool:
        channel = next((c for c in self.config.channels if c.name == status.channel), None)
        return (
            status.state == "failed" and status.engine_failed and status.recovery_of is None
            and bool(status.workspace_key) and bool(status.session_key)
            and channel is not None and channel.retries_lost_runs
        )

    def _delivers(self, status: RunStatus) -> bool:
        """A stopping control whose runs outlive it leaves an unobserved outcome to the next control."""
        return not (self._stopping and self.runs_outlive_control) or status.observed

    def _own_mark(self, status: RunStatus) -> RunStatus:
        """`status` as read by this control's observing read: that read set the read mark, so no
        later control delivers the outcome and this one does, even if it began stopping meanwhile."""
        return status if self._delivers(status) else status.model_copy(update={"observed": True})

    async def _settle(self, status: RunStatus) -> RunStatus:
        """A recovered run's final outcome, its own or that of its one resume, delivered once."""
        final = status
        # A stopping control does not resume: the next control resumes what it left unobserved.
        if self._resumable(status) and not self._stopping:
            event = Event(
                event_id=f"resume:{status.invocation_id}", channel=status.channel,
                type=RESUME_EVENT_TYPE, source="harness",
                payload={"text": RESUME_PROMPT, "recoveryOf": status.invocation_id},
            )
            try:
                ticket = await self.admission.accept(
                    RoutedEvent(event, status.workspace_key, status.session_key), rate_limited=False)
                log.info("resuming a run the restart broke (invocation %s)", status.invocation_id)
                resumed = await asyncio.shield(ticket.completed)
                if isinstance(resumed, RunStatus):
                    final = resumed
            except Exception as exc:  # noqa: BLE001 - the original outcome stays the answer
                log.warning("resume of invocation %s did not run: %s", status.invocation_id, exc)
        if self.result_delivery is not None and self._delivers(final):
            # A resume settled by a later control answers the event its caller sent.
            self.result_delivery.send(status.channel, status.recovery_of or status.invocation_id, final, None)
        return final

    async def _settle_recovered(self, recovered: RecoveredRun) -> RunStatus | None:
        try:
            await asyncio.shield(recovered.completed)
        except Exception:
            return None
        status = self.finished_runs.get(recovered.invocation_id)
        return await self._settle(status) if status is not None else None

    def _track(self, invocation_id: str, work: Coroutine[Any, Any, RunStatus | None]) -> None:
        # A Workspace can be reconnected twice: its run settles once.
        if invocation_id in self._recovery_outcomes:
            work.close()
            return
        task = asyncio.ensure_future(work)

        def log_failure(done: asyncio.Future[Any]) -> None:
            if not done.cancelled() and done.exception() is not None:
                log.warning("recovery of invocation %s failed: %r", invocation_id, done.exception())

        task.add_done_callback(log_failure)
        self._recovery_outcomes[invocation_id] = task

    async def recovered_outcome(self, invocation_id: str, channel: str) -> RunStatus | None:
        """The outcome a channel reports for a run adopted after a restart, `None` if unknown."""
        await self.manager.wait_adopted(timeout=60)
        await self.manager.wait_deferred_adoptions(timeout=self.config.limits.max_invocation_seconds)
        resume_id = self._resume_invocation_id(channel, invocation_id)
        if resume_id in self._recovery_outcomes or resume_id in self.finished_runs:
            return await self.recovered_outcome(resume_id, channel)
        task = self._recovery_outcomes.get(invocation_id)
        if task is not None:
            return await asyncio.shield(task)
        status = self.finished_runs.get(invocation_id)
        # A run its runStart.control ended has no unit: its durable record is the outcome.
        return status if status is not None else await self._recorded_result(invocation_id)

    async def _recorded_result(self, invocation_id: str) -> RunStatus | None:
        if self.journal is None:
            return None
        try:
            return await self.journal.result(invocation_id)
        except Exception:  # noqa: BLE001 - unreadable: treated as no record, the hook may run again
            log.warning("run result record not read (invocation %s)", invocation_id, exc_info=True)
            return None

    def recovering(self, invocation_id: str) -> bool:
        """Whether this control took `invocation_id` over at startup: adopted or replayed."""
        return invocation_id in self._recovery_outcomes

    async def replay_journal(self) -> None:
        """Admit again, oldest first, what the previous control accepted but never brought to
        a sandbox. Runs before this control accepts anything new, so a session keeps its order."""
        from ach_runtime.observability import alarm

        journal = self.journal
        if journal is None:
            return
        limit = self.config.limits.max_invocation_seconds
        try:
            entries = await journal.pending()
        except Exception:  # noqa: BLE001 - an unreadable journal never keeps the control from starting
            log.warning("journal could not be read; nothing replayed", exc_info=True)
            alarm("journal_unavailable")
            return

        def reached_a_sandbox(invocation_id: str) -> bool:
            return invocation_id in self.finished_runs or self.admission.is_recovered(invocation_id)

        adopted_all = False
        for entry in entries:
            if _clock() - entry.accepted_at > timedelta(seconds=limit):
                log.warning("journal entry expired before replay (invocation %s)", entry.invocation_id)
                alarm("journal_unavailable", invocation_id=entry.invocation_id)
                self.admission.forget(entry.invocation_id)
                continue
            recorded = await self._recorded_result(entry.invocation_id)
            if recorded is not None:
                # Its runStart.control ended it before the restart: that result, never the hook again.
                self.finished_runs[entry.invocation_id] = recorded
                if self.result_delivery is not None:
                    self.result_delivery.send(recorded.channel, entry.invocation_id, recorded, None)
                self.admission.forget(entry.invocation_id)
                continue
            if not reached_a_sandbox(entry.invocation_id) and not adopted_all:
                # A deferred adoption may still register this entry's run: wait before running it again.
                await self.manager.wait_deferred_adoptions(timeout=limit)
                adopted_all = True
            if reached_a_sandbox(entry.invocation_id):
                self.admission.forget(entry.invocation_id)
                continue
            try:
                routed = entry.routed_event
                if entry.kind == "script":
                    # A webhook-script event of the previous release, stored without routed keys:
                    # routed as its channel routes today, same invocation id and acceptance time.
                    channel = next((c for c in self.config.channels if c.name == entry.event.channel), None)
                    if channel is None:
                        raise WorkspaceAssemblyUnavailable("journaled channel is no longer configured")
                    routed = route(entry.event, channel)
                ticket = await self.admission.accept(routed, rate_limited=False,
                                                     accepted_at=entry.accepted_at)
            except Exception as exc:  # noqa: BLE001 - the entry stays for the next control
                log.warning("journal entry not replayed (invocation %s): %s", entry.invocation_id, exc)
                continue
            self._track(entry.invocation_id, self._replayed(ticket))

    @staticmethod
    async def _replayed(ticket: AdmissionTicket) -> RunStatus | None:
        """A replayed run's outcome, for a channel that reports runs taken over at startup."""
        try:
            result = await asyncio.shield(ticket.completed)
        except Exception:  # noqa: BLE001 - the run failed: no outcome to report
            return None
        return result if isinstance(result, RunStatus) else None

    async def _observe_and_keep(self, endpoint: WorkspaceEndpoint, record: RunStatus) -> RunStatus:
        """Admission drops a recovered run's outcome; keep it for the channel that waits on it."""
        status = await self._observe_run(endpoint, record)
        self.finished_runs[record.invocation_id] = status
        return status

    async def prepare(self, ticket: AdmissionTicket, endpoint: WorkspaceEndpoint):
        if self.lifecycle is None:
            return await self._prepare(ticket, endpoint)
        async with self.lifecycle.operation(endpoint.ref.workspace_ref):
            return await self._prepare(ticket, endpoint)

    def _render_prompt_base(self, ticket: AdmissionTicket) -> str:
        """The invocation's prompt before any runtime block: the channel's template rendered, else
        the payload's text, else the payload as JSON; a resume's own text. Rendered once per
        attempt, before runStart.control (its `stdin: prompt`)."""
        routed = ticket.routed_event
        event = routed.event
        if event.type == RESUME_EVENT_TYPE:
            return str(event.payload["text"])
        channel = next((c for c in self.config.channels if c.name == routed.channel), None)
        if channel is None:
            raise WorkspaceAssemblyUnavailable("admitted channel is no longer configured")
        if channel.prompt:
            return _render_prompt(channel.prompt, {
                "payload": event.payload,
                "event": {"id": event.event_id, "channel": event.channel, "type": event.type, **event.context},
                "internal": {
                    "channel": {"name": channel.name, "type": channel.type, "source": channel.source or ""},
                    "agent": {"name": self.config.agent.name},
                    "event": {"id": event.event_id},
                    "session": {"key": routed.session_key},
                    "memory": {"bank": ""},
                },
            })
        if event.payload.get("text"):
            return str(event.payload["text"])
        return json.dumps(event.payload, ensure_ascii=False, sort_keys=True)

    async def _prepare(self, ticket: AdmissionTicket, endpoint: WorkspaceEndpoint):
        from ach_runtime.execution.wire import StartRequest

        if self.lifecycle is not None:
            await self.lifecycle.restore_session(ticket, endpoint)
        await self.configure_workspace(endpoint)
        routed = ticket.routed_event
        channel = next((c for c in self.config.channels if c.name == routed.channel), None)
        if channel is None:
            raise WorkspaceAssemblyUnavailable("admitted channel is no longer configured")
        event = routed.event
        if self.local_context is not None or self.local_skills or any(
            item.download_url for item in (*self.catalog.skills, *self.catalog.prompts, *self.catalog.artifacts)
        ):
            await self._transfer_context(ticket, endpoint)
        # What this attempt's runStart.control rendered and staged; a run without one renders here.
        base, staged = self._hook_inputs.get(ticket.invocation_id, (None, None))
        if staged is not None:
            await self._ship_handoff(staged, endpoint)
            # Shipped: the clone leaves the control pod's disk now, not when the run ends.
            shutil.rmtree(staged, ignore_errors=True)
            self._hook_inputs[ticket.invocation_id] = (base, None)
        prompt = base if base is not None else self._render_prompt_base(ticket)
        run_start = None
        hooks = channel.hooks.run_start if channel.hooks is not None else None
        if hooks is not None and hooks.sandbox is not None and event.type != RESUME_EVENT_TYPE:
            # runStart.sandbox's trigger, with the prompt before any runtime block; a resume runs none.
            run_start = RunStartContext(prompt=prompt, eventId=event.event_id, eventEnv=_event_env(event))
        if event.type == RESUME_EVENT_TYPE:
            recovery_of = str(event.payload["recoveryOf"])
        else:
            recovery_of = ticket.invocation_id if ticket.invocation_id in self._retrying else None
        if ticket.invocation_id in self._retrying:
            prompt = f"{prompt}\n\n{RETRY_NOTICE}"
        if channel.type == "openai" and event.payload.get("attachments"):
            # The retained event keeps the block, not the file bytes; a re-prepare reuses it.
            event.payload["attachmentsBlock"] = await self._publish_attachments(ticket, event.payload["attachments"])
            del event.payload["attachments"]
        if channel.type == "openai" and event.payload.get("attachmentsBlock"):
            prompt = f"{prompt}\n\n{event.payload['attachmentsBlock']}"
        memory_available: bool | None = None
        if self._memory_configured:
            # I7: the one `prepare_ach_memory` call per non-script invocation, appended
            # after the rendered user prompt and before the A2A output directive.
            # `load_context` IS the reachability test -- no separate health probe.
            memory_available, memory_section = await prepare_ach_memory(
                self._memory_endpoint, self._memory_project, self._memory_headers,
                identity=self._memory_identity, auth=getattr(self, "_memory_auth", None),
            )
            prompt = f"{prompt}\n\n{memory_section}"
        if channel.type == "a2a":
            from ach_runtime.channels.a2a import (
                A2A_FAILURE_INSTRUCTIONS,
                A2A_OUTPUT_INSTRUCTIONS,
                A2A_PROGRESS_INSTRUCTIONS,
            )

            if self.progress_facade is not None:
                prompt = f"{prompt}\n\n{A2A_PROGRESS_INSTRUCTIONS}\n\n{A2A_FAILURE_INSTRUCTIONS}"
            prompt = f"{prompt}\n\n{A2A_OUTPUT_INSTRUCTIONS}"
        streamed = channel.type == "openai" and event.context.get("openai", {}).get("stream") is True
        inform_user = self.progress_facade is not None and (channel.type == "a2a" or streamed)
        if channel.type == "openai" and inform_user:
            from ach_runtime.channels.openai import OPENAI_PROGRESS_INSTRUCTIONS

            prompt = f"{prompt}\n\n{OPENAI_PROGRESS_INSTRUCTIONS}"
        request = StartRequest(
            invocationId=ticket.invocation_id, channel=event.channel,
            workspaceRef=ticket.workspace_ref, sessionRef=ticket.session_ref,
            workspaceKey=routed.workspace_key, sessionKey=routed.session_key,
            configVersion=self.public.config_version, prompt=prompt,
            deadlineAt=ticket.deadline_at, memoryAvailable=memory_available,
            informUser=inform_user, recoveryOf=recovery_of, runStart=run_start,
        )
        self._prepared[ticket.invocation_id] = (endpoint, request)
        return request

    async def _publish_attachments(self, ticket: AdmissionTicket, attachments: list[dict[str, Any]]) -> str:
        """Store an openai request's files as Workspace artifacts; the prompt block naming them."""
        owner = StateRef(agent=self.config.agent, workspace_ref=ticket.workspace_ref, domain="workspace")
        producer = ArtifactProducer(session_ref=ticket.session_ref, invocation_id=ticket.invocation_id)
        lines = []
        for index, item in enumerate(attachments):

            async def chunks(data: bytes = item["data"]) -> AsyncIterator[bytes]:
                yield data

            receipt = await self.storage.create_artifact(
                owner, producer, f"{ticket.invocation_id}:{index}", chunks(),
                mime=item["mime"], name=item["name"], policy=self.config.artifacts,
            )
            lines.append(
                f"- {item['name']} ({item['mime']}, {receipt.metadata.size} bytes): "
                f"artifact_id {receipt.artifact_id}"
            )
        return (
            "<attachments>\nThe user attached these files. Read one with the `read_artifact` "
            "tool and its artifact_id.\n" + "\n".join(lines) + "\n</attachments>"
        )

    async def _transfer_context(self, ticket: AdmissionTicket, endpoint: WorkspaceEndpoint) -> None:
        # The credential travels only in the download requests (KeyAuth), never in the archive
        # or the request body. ACH requires x-ach-environment on /content/* for a pk_ (login) key.
        ach_key = getattr(self, "ach_key", None)
        identity = ProcessIdentity(agent=self.config.agent.name, environment=self.config.identity_environment)
        with tempfile.TemporaryDirectory(prefix="ach-context-") as temporary:
            root = Path(temporary) / "context"
            root.mkdir()
            if self.local_context is None:
                async with httpx.AsyncClient(timeout=30, auth=ach_key.auth if ach_key else None,
                                             headers=with_identity_headers({}, identity)) as client:
                    await stage_context(
                        self.catalog, root, excluded_skills=self.config.capability.filter.exclude.skills,
                        excluded_instructions=self.config.capability.filter.exclude.instructions,
                        client=client,
                    )
            source = self.local_context or root
            if self.local_skills:
                await asyncio.to_thread(_overlay_skills, self.local_context, root, self.local_skills)
                source = root
            archive = Path(temporary) / "context.tar.gz"
            _, cancelled, error = await _run_owned(pack, source, archive, max_bytes=512 * 1024**2)
            if cancelled:
                raise asyncio.CancelledError()
            if error:
                raise error
            async def chunks():
                with archive.open("rb") as source:
                    while block := source.read(64 * 1024):
                        yield block
            result = await put_archive(
                self.mini_client, endpoint, self._headers(endpoint),
                "/execution/v1/sandbox/archive/hydration", chunks(),
                params={"session_ref": ticket.session_ref}, on_mismatch=self.manager.report_lost,
            )
            if result.get("status") != "imported" or result.get("sessionRef") != ticket.session_ref:
                raise WorkspaceAssemblyUnavailable("mini-harness did not confirm context hydration")

    async def _ship_handoff(self, staged: Path, endpoint: WorkspaceEndpoint) -> None:
        """Replace the workspace's `handoff/` with what runStart.control staged (`files: handoff`)."""
        with tempfile.TemporaryDirectory(prefix="ach-handoff-") as temporary:
            archive = Path(temporary) / "handoff.tar.gz"
            _, cancelled, error = await _run_owned(pack, staged, archive, max_bytes=512 * 1024**2)
            if cancelled:
                raise asyncio.CancelledError()
            if error:
                raise error
            async def chunks():
                with archive.open("rb") as source:
                    while block := source.read(64 * 1024):
                        yield block
            result = await put_archive(
                self.mini_client, endpoint, self._headers(endpoint),
                "/execution/v1/workspace/handoff", chunks(),
                params={"destination": "handoff"}, on_mismatch=self.manager.report_lost,
            )
            if result.get("status") != "imported":
                raise WorkspaceAssemblyUnavailable("mini-harness did not confirm handoff import")

    async def run_and_deliver(
        self,
        event: RoutedEvent | Event,
        ticket: AdmissionTicket | ScriptAdmissionTicket,
    ) -> RunStatus | None:
        """`run`, then POST its outcome to the channel's delivery target, if it has one.
        A stopping control whose runs outlive it leaves an unobserved outcome to the next control.
        A failure leaves no record on any unit, so it is always delivered.
        A resume delivers nothing: `_settle` posts it under the original invocation."""
        assert self.result_delivery is not None
        resume = isinstance(event, RoutedEvent) and event.event.type == RESUME_EVENT_TYPE
        try:
            status = await self.run(event, ticket)
        except Exception as exc:
            if isinstance(event, RoutedEvent) and not resume:
                self.result_delivery.send(event.event.channel, ticket.invocation_id, None, _failure_reason(exc))
            raise
        if status is not None and not resume and self._delivers(status):
            self.result_delivery.send(status.channel, ticket.invocation_id, status, None)
        return status

    async def run(
        self,
        event: RoutedEvent | Event,
        ticket: AdmissionTicket | ScriptAdmissionTicket,
    ) -> RunStatus | None:
        if isinstance(ticket, ScriptAdmissionTicket):
            if not isinstance(event, Event):
                raise WorkspaceAssemblyUnavailable("script admission did not retain a normalized Event")
            configured = next(
                (item for item in self.config.channels if item.name == event.channel), None
            )
            if configured is None or configured.type != "webhook-script" or configured.script is None:
                raise WorkspaceAssemblyUnavailable("script channel configuration is unavailable")
            environ = dict(os.environ)
            environ.update(self._private_env)
            await run_webhook_script(
                configured.script,
                event,
                ticket.deadline_at,
                environ=environ,
                on_started=ticket.mark_started,
            )
            return None
        if not isinstance(event, RoutedEvent):
            raise WorkspaceAssemblyUnavailable("agent admission did not retain a routed Event")
        if ticket.invocation_id in self.cancel_requested:
            self.cancel_requested.discard(ticket.invocation_id)
            raise RuntimeError("cancelled by the caller before it started")
        try:
            return await self._attempt(event, ticket)
        except WorkspaceOwnerLost as lost:
            if not self._retry_allowed(event, ticket, lost):
                raise
            ticket.mark_started()
            self.failures.pop(ticket.invocation_id, None)
            self._retrying.add(ticket.invocation_id)
            _alarm("lost run retried", ticket)
            try:
                return await self._attempt(event, ticket)
            finally:
                self._retrying.discard(ticket.invocation_id)

    def _retry_allowed(self, event: RoutedEvent, ticket: AdmissionTicket, lost: WorkspaceOwnerLost) -> bool:
        """One retry of a run lost with its sandbox, when its channel allows it and time is left."""
        channel = next((c for c in self.config.channels if c.name == event.channel), None)
        return (
            channel is not None
            and channel.retries_lost_runs
            and event.event.type != RESUME_EVENT_TYPE
            and not lost.cancelled
            and not self._stopping
            and ticket.deadline_at > _clock()
        )

    def _control_hook(self, channel_name: str) -> ControlRunStart | None:
        channel = next((c for c in self.config.channels if c.name == channel_name), None)
        hooks = channel.hooks.run_start if channel is not None and channel.hooks is not None else None
        return hooks.control if hooks is not None else None

    async def _attempt(self, event: RoutedEvent, ticket: AdmissionTicket) -> RunStatus:
        """One attempt: the channel's runStart.control, then the sandbox unless the hook ended the
        run. A lost-run retry is a new attempt and runs the hook again; a resume runs none."""
        hook = self._control_hook(event.channel)
        if hook is None:
            return await self._start_and_observe(event, ticket)
        if event.event.type == RESUME_EVENT_TYPE:
            # A resume runs no runStart, yet runs in the sandbox: it takes the sandbox permits.
            await ticket.enter_sandbox()
            return await self._start_and_observe(event, ticket)
        if ticket.invocation_id not in self._retrying:
            # The same event back within the idempotency window (a redelivery after a crash):
            # its recorded result answers it, the hook does not run again.
            recorded = await self._recorded_result(ticket.invocation_id)
            if recorded is not None:
                ticket.mark_started()
                if not ticket.completed.done():
                    ticket.completed.set_result(recorded)
                return recorded
        with tempfile.TemporaryDirectory(prefix="ach-runstart-") as staging:
            base = self._render_prompt_base(ticket)
            environ = dict(os.environ)
            environ.update(self._private_env)
            outcome = await self._unless_cancelled(ticket, run_control_hook(
                hook, prompt=base, event=event.event, routed=event, ticket=ticket,
                declared=self.config.control_env, environ=environ, staging=Path(staging),
            ))
            if outcome.action != "continue":
                return await self._finish_in_control(ticket, event, outcome)
            self._raise_if_cancelled(ticket)
            await ticket.enter_sandbox()
            self._hook_inputs[ticket.invocation_id] = (base, outcome.staged)
            try:
                return await self._start_and_observe(event, ticket)
            finally:
                self._hook_inputs.pop(ticket.invocation_id, None)

    def _raise_if_cancelled(self, ticket: AdmissionTicket) -> None:
        if ticket.invocation_id in self.cancel_requested:
            self.cancel_requested.discard(ticket.invocation_id)
            raise RuntimeError("cancelled by the caller")

    async def _unless_cancelled(self, ticket: AdmissionTicket, work: Any) -> Any:
        """Await `work`, cancelling it (its script's process group is killed) when the caller
        cancels the run meanwhile."""
        task = asyncio.ensure_future(work)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.25)
                if done:
                    return task.result()
                if ticket.invocation_id in self.cancel_requested:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    self._raise_if_cancelled(ticket)
        finally:
            if not task.done():
                task.cancel()

    async def _finish_in_control(self, ticket: AdmissionTicket, routed: RoutedEvent,
                                 outcome: ControlOutcome) -> RunStatus:
        """The one terminal path of a run its runStart.control answered, skipped or failed: no
        sandbox; both admission futures settle (`started` successfully, a declared failure too)."""
        state = {"answer": "completed", "skip": "skipped"}.get(outcome.action, "failed")
        status = RunStatus(
            invocationId=ticket.invocation_id, channel=routed.channel,
            workspaceRef=ticket.workspace_ref, sessionRef=ticket.session_ref, runId=None,
            configVersion=self.public.config_version, deadlineAt=ticket.deadline_at, state=state,
            error=outcome.error if state == "failed" else None,
            result={"text": outcome.text, "source": "hook"} if state == "completed" else None,
            workspaceKey=routed.workspace_key, sessionKey=routed.session_key,
            # No unit holds this outcome: this control delivers it, whatever its stop state.
            observed=True,
        )
        if self.journal is not None:
            # Before `completed` settles, which forgets the journal entry: a replay of the entry
            # finds this result and does not run the hook again.
            expires_at = _clock() + timedelta(seconds=self.config.limits.idempotency_window_seconds)
            await _journal_call("record_result", ticket.invocation_id,
                                self.journal.record_result(ticket.invocation_id, status, expires_at=expires_at))
        self._record_run(status, status, None, routed.event)
        ticket.mark_started()
        if not ticket.completed.done():
            ticket.completed.set_result(status)
        return status

    async def _start_and_observe(self, event: RoutedEvent, ticket: AdmissionTicket) -> RunStatus:
        from ach_runtime.execution.wire import StartRequest

        started = None
        try:
            started = await self.delivery.start(ticket)
            if ticket.invocation_id not in self._retrying:
                ready = time.monotonic() - ticket.admitted_at
                WORKSPACE_START_SECONDS.labels(phase="ready").observe(ready)
                log_started(ticket.invocation_id, duration_ms=ready * 1000)
        except StartOutcomeUnknown:
            # Delivery has exhausted its same-pod cached-start recovery. Keep the ticket
            # and permits while observing the pinned pod; never replay a possibly-sent
            # prompt or release uncertain active work.
            pass  # Delivery's fixed anomaly adapter counted this ambiguous Start once.
        except GatewayUnavailable:
            _alarm("gateway_unavailable", ticket)
            self._prepared.pop(ticket.invocation_id, None)
            raise
        except Exception as exc:
            if isinstance(exc, TimeoutError) and ticket.deadline_at <= _clock():
                _alarm("invocation deadline exceeded", ticket)
            else:
                _alarm("run start failed", ticket)
                reason = _failure_reason(exc)
                # The control process prints only the message text, so the reason goes in it.
                log.error(
                    "run start failed: %s (channel %s, event %s)",
                    reason, event.event.channel, event.event.event_id,
                    extra={"invocation_id": ticket.invocation_id, "reason": reason},
                )
            self._prepared.pop(ticket.invocation_id, None)
            raise
        prepared = self._prepared.get(ticket.invocation_id)
        if prepared is None:
            raise WorkspaceAssemblyUnavailable(
                "Delivery completed preparation without retaining its request"
            )
        endpoint, request = prepared
        if started is not None:
            ticket.mark_started()
            # The run is in its sandbox: the next control adopts it instead of replaying the event.
            self.admission.forget(ticket.invocation_id)
            self._started_run[ticket.invocation_id] = started.run_id
        if not isinstance(request, StartRequest):
            raise WorkspaceAssemblyUnavailable("Delivery retained an invalid StartRequest")
        status = await self._observe_run(
            endpoint, request, started_run_id=started.run_id if started else None,
            event=event.event,
        )
        # A run observed to its end reached the engine, even when Start was ambiguous.
        if started is None:
            self.admission.forget(ticket.invocation_id)
        ticket.mark_started()
        return status

    async def _observe_run(self, endpoint: WorkspaceEndpoint, expected: StartRequest | RunStatus,
                           *, started_run_id: str | None = None, event: Event | None = None) -> RunStatus:
        from ach_runtime.harness.delivery import DeliveryError

        cancel_sent = False
        warned = False
        warned_owner = False
        # Poll every 0.25 s for the first seconds of a run, then back off towards 1 s; an
        # observed state change resets to 0.25 s, and a sleep never crosses the deadline.
        fast_until = _clock() + timedelta(seconds=self._WATCH_FAST_SECONDS)
        delay = 0.25
        last_state: str | None = None

        def check_published_owner() -> bool:
            nonlocal warned_owner
            current = self.manager.active_endpoint(endpoint.ref.workspace_ref)
            if self.manager.is_lost(endpoint.instance_id) or (
                current is not None and current.instance_id != endpoint.instance_id
            ):
                self._prepared.pop(expected.invocation_id, None)
                self._started_run.pop(expected.invocation_id, None)
                cancelled = expected.invocation_id in self.cancel_requested
                self.cancel_requested.discard(expected.invocation_id)
                _alarm("Workspace owner was lost; run outcome is unknown", expected)
                self._record_run(expected, None, started_run_id, event, outcome="unknown")
                raise WorkspaceOwnerLost("Workspace owner lost; run outcome is unknown", cancelled=cancelled)
            if current is None:
                if not warned_owner:
                    _alarm("Workspace owner is not published; run ownership remains held", expected)
                    warned_owner = True
                return False
            return True

        while True:
            if _clock() >= expected.deadline_at:
                reason = "invocation deadline exceeded"
            elif expected.invocation_id in self.cancel_requested:
                reason = "cancelled by the caller"
            else:
                reason = None
            if reason is not None and not cancel_sent:
                cancel_sent = True
                if reason == "invocation deadline exceeded":
                    _alarm(reason, expected)
                try:
                    await self.delivery.cancel(endpoint, CancelRequest(
                        invocationId=expected.invocation_id, reason=reason))
                except Exception:
                    pass
            if not check_published_owner():
                await asyncio.sleep(0.25)
                continue
            try:
                observe = not (self._stopping and self.runs_outlive_control)
                status = await asyncio.wait_for(
                    self.delivery.status(endpoint, expected.invocation_id, observe=observe), timeout=5
                )
                self.delivery._validate_status(status, expected)
                if started_run_id is not None and status.run_id != started_run_id:
                    raise DeliveryError("RunStatus runId did not match Started")
                if status.state == "unknown" and cancel_sent:
                    # The unit could not prove how the run ended, and the cancel was the
                    # last thing that could change its answer: the run ends as failed.
                    status = status.model_copy(update={"state": "failed"})
                if status.state in {"completed", "failed", "cancelled", "skipped"}:
                    # Delivery verified the response's instance header, so a terminal status
                    # is trustworthy even if the instance was lost in the meantime (T09).
                    self._prepared.pop(expected.invocation_id, None)
                    self._started_run.pop(expected.invocation_id, None)
                    self.cancel_requested.discard(expected.invocation_id)
                    self._record_run(expected, status, started_run_id, event)
                    return self._own_mark(status) if observe else status
                if not check_published_owner():
                    await asyncio.sleep(0.25)
                    continue
                if status.state == "unknown":
                    raise DeliveryError("mini-harness reported unknown run state")
                if status.state != last_state:
                    last_state = status.state
                    delay = 0.25
                elif _clock() >= fast_until:
                    delay = min(delay * 2, 1.0)
            except WorkspaceOwnerLost:
                raise
            except Exception:
                if not warned:
                    _alarm("run observation is unavailable; ownership remains held", expected)
                    warned = True
            pause = delay
            if not cancel_sent:
                pause = max(0.0, min(delay, (expected.deadline_at - _clock()).total_seconds()))
            await asyncio.sleep(pause)

    def _record_run(
        self,
        expected: StartRequest | RunStatus,
        status: RunStatus | None,
        started_run_id: str | None,
        event: Event | None,
        *,
        outcome: str | None = None,
    ) -> None:
        from ach_runtime.observability import RunRecord, RunUsage, record_run

        result = status.result if status is not None and isinstance(status.result, dict) else None
        reporting = result.get("reporting") if isinstance(result, dict) else None
        duration = reporting.get("duration_ms") if isinstance(reporting, dict) else None
        if not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration < 0:
            duration = None
        usage = None
        raw_usage = reporting.get("usage") if isinstance(reporting, dict) else None
        if isinstance(raw_usage, dict) and raw_usage.get("source") in ("opencode", "pi") and raw_usage.get("basis") == "engine_estimate":
            try:
                usage = RunUsage(
                    source=raw_usage["source"], basis="engine_estimate", input=raw_usage.get("input"),
                    output=raw_usage.get("output"), reasoning=raw_usage.get("reasoning"),
                    cache_read=raw_usage.get("cache_read"), cache_write=raw_usage.get("cache_write"),
                    cost_usd=raw_usage.get("cost_usd"), steps=raw_usage.get("steps"),
                )
            except (TypeError, ValueError):
                usage = None
        if usage is not None and not getattr(self, "_priced", True):
            usage = replace(usage, cost_usd=None)
        record_run(RunRecord(
            agent=self.config.agent.name,
            environment=self.config.identity_environment,
            invocation_id=expected.invocation_id,
            run_id=(status.run_id if status is not None else started_run_id or getattr(expected, "run_id", None)),
            actor=event.actor if event is not None else None,
            event_id=event.event_id if event is not None else None,
            channel=expected.channel,
            workspace_ref=expected.workspace_ref,
            session_ref=expected.session_ref,
            config_version=expected.config_version,
            model=f"{self.public.model.type}/{self.public.model.name}",
            duration_ms=duration,
            outcome=outcome or (status.state if status is not None else "unknown"),
            usage=usage,
        ))
        if status is not None and status.state == "failed" and status.error:
            # The completion record carries no free text; the reason gets its own line, in the
            # message because the control process prints only the message text.
            reason = _safe_reason(status.error, 500)
            log.warning(
                "run failed: %s (channel %s, event %s)",
                reason, expected.channel, event.event_id if event is not None else None,
                extra={"invocation_id": expected.invocation_id, "reason": reason},
            )

    def begin_stopping(self) -> None:
        """Mark the control as stopping: no retry, resume, observing read or delivery for runs
        that outlive it, and no unit replacement."""
        self._stopping = True
        self.manager.stop()

    async def close(self) -> None:
        self.begin_stopping()
        for outcome in self._recovery_outcomes.values():
            outcome.cancel()
        self.source.close()
        self.manager.cancel_adoption()
        errors: list[BaseException] = []
        closers = [self.admission.close]
        if self.lifecycle is not None:
            closers.append(self.lifecycle.close)
        if self.a2a_facade is not None:
            closers.append(self.a2a_facade.aclose)
        closers.extend((self.delivery.close, self.mini_client.aclose))
        if self.result_delivery is not None:
            closers.append(self.result_delivery.close)
        ach_key = getattr(self, "ach_key", None)
        if ach_key is not None:
            closers.append(ach_key.close)
        for closer in closers:
            try:
                await closer()
            except BaseException as exc:
                errors.append(exc)
        for client in self.facade_clients:
            try:
                await client.aclose()
            except BaseException as exc:
                errors.append(exc)
        if self.local_context is not None:
            shutil.rmtree(self.local_context, ignore_errors=True)
        if errors:
            raise errors[0]


def create_facade_app(control: Control) -> FastAPI:
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette

    apps = [control.model_facade.app(), control.mcp_facade.app()]
    memory_app = None
    artifact_app = None
    a2a_app = None
    progress_app = None
    if control.memory_facade is not None:
        memory_app = control.memory_facade.app()
        apps.append(memory_app)
    if control.artifact_facade is not None:
        artifact_app = control.artifact_facade.app()
        apps.append(artifact_app)
    if control.a2a_facade is not None:
        a2a_app = control.a2a_facade.app()
        apps.append(a2a_app)
    if control.progress_facade is not None:
        progress_app = control.progress_facade.app()
        apps.append(progress_app)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            for child in apps:
                await stack.enter_async_context(child.router.lifespan_context(child))
            yield

    app = FastAPI(lifespan=lifespan)
    app.router.routes.clear()
    app.router.routes.extend([
        Mount("/facades/model", app=apps[0]),
        Mount("/facades/mcp", app=apps[1]),
    ])
    if memory_app is not None:
        app.router.routes.append(Mount("/facades/memory", app=memory_app))
    if artifact_app is not None:
        app.router.routes.append(Mount("/facades/artifacts", app=artifact_app))
    if a2a_app is not None:
        app.router.routes.append(Mount("/facades/a2a", app=a2a_app))
    if progress_app is not None:
        app.router.routes.append(Mount("/facades/progress", app=progress_app))
    return app


def resolve_headers(
    headers: Mapping[str, HeaderValue], env: Mapping[str, str]
) -> tuple[dict[str, str], list[str]]:
    """Resolve configured upstream headers: (all headers, the env-derived secret values).
    An env alias that is unset fails assembly; a literal is not a secret."""
    resolved: dict[str, str] = {}
    secrets: list[str] = []
    for name, header in headers.items():
        if isinstance(header, HeaderLiteral):
            resolved[name] = header.value
            continue
        value = env.get(header.env, "")
        if not value:
            raise WorkspaceAssemblyUnavailable(f"upstream header {name} needs env {header.env}, which is unset")
        resolved[name] = value
        secrets.append(value)
    return resolved, secrets


def merge_headers(base: Mapping[str, str], over: Mapping[str, str]) -> dict[str, str]:
    """`over` wins over `base` on the same header name, compared case-insensitively."""
    names = {name.lower() for name in over}
    return {name: value for name, value in base.items() if name.lower() not in names} | dict(over)


async def _ach_key(ach: AchServer, env: Mapping[str, str],
                   transport: httpx.AsyncBaseTransport | None) -> KeySource:
    """The static ek_ named by the env alias, or a credential exchanged for the pod's projected
    ServiceAccount token. A refused exchange raises ExchangeRefused with ACH's code."""
    if isinstance(ach.key, SecretAlias):
        value = env.get(ach.key.env, "")
        if not value:
            raise WorkspaceAssemblyUnavailable("ACH identity credential is not configured")
        return KeySource(value)
    params = ach.key.exchange
    key = KeySource(exchange=Exchange(ach.base_url, params.identity, params.environment, params.token_path),
                    client=httpx.AsyncClient(transport=transport, timeout=30))
    try:
        await key.start()
    except BaseException:
        await key.close()
        raise
    return key


def execution_verify(env: Mapping[str, str]) -> ssl.SSLContext | bool:
    """TLS trust of the sandbox service path: only the OpenShell gateway CA named by
    ACH_AGENT_EXECUTION_CA_PEM when it is set, else httpx's default trust."""
    pem = env.get("ACH_AGENT_EXECUTION_CA_PEM")
    return ssl.create_default_context(cadata=pem) if pem else True


def _overlay_skills(base: Path | None, root: Path, skills: dict[str, Path]) -> None:
    """Copies `base` into `root`, then each skill folder to `root/skills/<name>`, replacing a
    downloaded skill of the same name."""
    if base is not None:
        shutil.copytree(base, root, dirs_exist_ok=True)
    for name, folder in skills.items():
        target = root / "skills" / name
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(folder, target)


async def assemble(
    config: RuntimeConfig,
    *,
    environ: dict[str, str] | None = None,
    ach_transport: httpx.AsyncBaseTransport | None = None,
    mini_transport: httpx.AsyncBaseTransport | None = None,
    facade_transport: httpx.AsyncBaseTransport | None = None,
    source_factory: Callable[[ExecutionBootstrap, str], WorkspaceSource] | None = None,
) -> Control:
    facade_endpoint = config.infrastructure.facade_endpoint
    if facade_endpoint is None:
        raise WorkspaceAssemblyUnavailable("infrastructure.facadeEndpoint is required for the control role")
    env = dict(os.environ if environ is None else environ)
    raw_key = load_harness_key().decode("utf-8") if environ is None else env.get("ACH_SANDBOX_KEY")
    if not raw_key:
        raise RuntimeError("ACH_SANDBOX_KEY is required and must not be empty")
    key = raw_key.encode("utf-8")
    verify_key = engine_verify_key(key)
    local_context: Path | None = None
    own_servers: frozenset[str] = frozenset()  # MCP servers that carry their own headers, never the ACH key
    if config.capability.ach is not None:
        ach = config.capability.ach
        extra = {item.name: resolve_headers(item.headers, env) for item in ach.mcp_servers}
        ach_key = await _ach_key(ach, env, ach_transport)
        ach_client = httpx.AsyncClient(transport=ach_transport, timeout=30)
        hydrator = Hydrator(resolve_ek=ach_key.current, client=ach_client)
        try:
            catalog = await hydrator.load(HydrationInput.from_config(config))
            if clash := sorted(extra.keys() & {item.id for item in catalog.mcp_servers}):
                raise WorkspaceAssemblyUnavailable(
                    f"capability.ach.mcpServers {', '.join(clash)}: the ACH environment already has that MCP server"
                )
        except BaseException:
            await ach_key.close()
            raise
        finally:
            await ach_client.aclose()
        prefix = {"openai": "v1", "gemini": "gemini/v1beta", "anthropic": "anthropic"}[config.model.type]
        model_endpoint = f"{ach.base_url.rstrip('/')}/{prefix}"
        # The ACH credential is set per request by ach_key.auth, never fixed in a header dict.
        model_headers: dict[str, str] = {}
        mcp_headers = {item.id: {} for item in catalog.mcp_servers} | {name: h for name, (h, _) in extra.items()}
        catalog = replace(catalog, mcp_servers=(
            *catalog.mcp_servers, *(McpServerEntry(id=item.name, endpoint=item.url) for item in ach.mcp_servers)))
        own_servers = frozenset(extra)
        upstream_secrets = (
            *((ach_key.current(),) if isinstance(ach.key, SecretAlias) else ()),
            *(value for _, secrets in extra.values() for value in secrets),
        )
    else:
        server = config.capability.standalone
        ach_key = None
        catalog = standalone_catalog(server, config.identity_environment)
        model_endpoint = server.model.base_url
        model_headers, model_secrets = resolve_headers(server.model.headers, env)
        resolved_mcp = {item.name: resolve_headers(item.headers, env) for item in server.mcp_servers}
        mcp_headers = {name: headers for name, (headers, _) in resolved_mcp.items()}
        upstream_secrets = (*model_secrets, *(value for _, secrets in resolved_mcp.values() for value in secrets))
        if server.skills:
            skills_dir = tempfile.mkdtemp(prefix="ach-skills-context-")
            try:
                async with httpx.AsyncClient() as skills_client:
                    installed = await fetch_skills(
                        server.skills, env, Path(skills_dir),
                        excluded=config.capability.filter.exclude.skills, client=skills_client)
            except SkillsError as exc:
                shutil.rmtree(skills_dir, ignore_errors=True)
                raise WorkspaceAssemblyUnavailable(str(exc)) from exc
            except BaseException:
                shutil.rmtree(skills_dir, ignore_errors=True)
                raise
            upstream_secrets += tuple(
                value for item in server.skills for value in resolve_headers(item.headers, env)[1])
            log.info("standalone skills installed: %s", ", ".join(installed))
            local_context = Path(skills_dir)
    identity = ProcessIdentity(agent=config.agent.name, environment=config.identity_environment)
    public = public_config(config, config.engine.env)
    storage = storage_from_env(config, env)
    mcp_servers = {item.id: item.endpoint for item in catalog.mcp_servers}
    excluded = frozenset(config.capability.filter.exclude.mcp_servers)
    memory: AchMemoryFacade | None = None
    memory_excluded: set[str] = set()
    memory_configured = config.memory is not None
    memory_endpoint = ""
    memory_project = ""
    memory_headers: dict[str, str] = {}
    memory_auth_secrets: tuple[str, ...] = ()
    memory_auth = None
    if config.memory is not None:
        params = config.memory.ach_memory
        memory_endpoint = resolve_endpoint(endpoint=params.endpoint, mcp_server_id=params.mcp_server_id,
                                           mcp_servers=mcp_servers)
        memory_project = resolve_project(params, config.agent.name, namespace=config.agent.namespace)
        ok, headers = resolve_ach_memory_auth(params.auth, ach_key.current() if ach_key else None,
                                              resolve_secret=lambda alias: env.get(alias))
        if ok and params.auth is not None and params.auth.type == "ach":
            headers, memory_auth = {}, ach_key.auth
        if ok:
            memory_headers = headers
            memory_auth_secrets = tuple(headers.values())
            # A server stated on the Agent keeps its own headers (hydrated servers have none).
            if params.mcp_server_id in mcp_headers:
                memory_headers = merge_headers(mcp_headers[params.mcp_server_id], headers)
        memory_excluded = excluded_mcp_server_ids(
            mcp_server_id=params.mcp_server_id, endpoint=params.endpoint, mcp_servers=mcp_servers)
        if ok and memory_endpoint:
            memory = AchMemoryFacade(
                endpoint=memory_endpoint, headers=memory_headers, project=memory_project,
                key=key, owned_workspace=lambda claim: control._owned_live(claim), identity=identity,
                exclude_tools=frozenset(config.capability.filter.exclude.tools), auth=memory_auth,
            )
    # Facades close over Control for the owned-live check, so construct the bundle first.
    execution_tls = execution_verify(env)
    mini_client = httpx.AsyncClient(transport=mini_transport, timeout=10, verify=execution_tls)
    bootstrap = ExecutionBootstrap(bootstrapVersion="workspace-v3", agent=config.agent, facadeEndpoint=facade_endpoint, engine=config.engine.type)
    source = source_factory(bootstrap, verify_key) if source_factory else HostedSource(bootstrap, verify_key=verify_key)
    manager = WorkspaceManager(
        config, source,
        restore_workspace=(
            _missing_transfer if config.workspace.persistence.type == "s3" else _noop_restore
        ),
        commit_workspace=(
            _missing_transfer if config.workspace.persistence.type == "s3" else _noop_commit
        ),
        reconnect_workspace=_noop_reconnect,
    )
    # Facade callbacks are bound after bundle construction; the manager is replaced with
    # an otherwise identical instance whose reconnect callback owns the real HTTP handshake.
    control = Control.__new__(Control)
    control.config, control.key, control.verify_key = config, key, verify_key
    control.catalog, control.public, control.storage = catalog, public, storage
    journal_storage = storage or records_storage_from_env(env)
    control.journal = (
        EventJournal(journal_storage, agent=config.agent.name) if journal_storage else None)
    control._private_env = dict(env)
    control.ach_key, control._memory_auth = ach_key, memory_auth
    control.upstream_secrets = upstream_secrets
    control.local_context = local_context
    control.local_skills = {}
    control._model_headers, control._mcp_headers = model_headers, mcp_headers
    control.source, control.manager, control.delivery = source, manager, None
    control.admission, control.model_facade, control.mcp_facade = None, None, None
    control.memory_facade, control.mini_client = memory, mini_client
    control.a2a_facade = None
    control.artifact_facade = None
    control.progress_facade = None
    control.progress = {}
    control.failures = {}
    control.finished_runs = {}
    control.cancel_requested = set()
    control._retrying = set()
    control._recovery_outcomes = {}
    control._hook_inputs = {}
    control.facade_transport = facade_transport
    control.facade_clients = []
    control._prepared, control._started_run, control._stopping = {}, {}, False
    control.runs_outlive_control = False
    control._hook_endpoints = {}
    control.lifecycle = None
    manager.bind_callbacks(reconnect=control.reconnect_workspace, wait_mini_health=control.wait_mini_health)
    delivery = Delivery(manager, key=key, public=public, prepare=control.prepare,
                        clock=_clock, alarm=_delivery_alarm, transport=mini_transport, verify=execution_tls)
    control.delivery = delivery
    control.admission = Admission(
        namespace=config.agent.namespace, agent_uid=config.agent.uid,
        max_concurrent_invocations=config.limits.max_concurrent_invocations,
        max_queued_total=config.limits.max_queued_total,
        idempotency_window_seconds=config.limits.idempotency_window_seconds,
        max_invocation_seconds=config.limits.max_invocation_seconds,
        workspace_max_concurrent_sessions=config.workspace.max_concurrent_sessions,
        channel_concurrency={channel.name: channel.concurrency for channel in config.channels},
        max_concurrent_scripts=config.limits.max_concurrent_scripts,
        rate_limits={
            channel.name: ChannelRateLimit(
                max_per_hour=channel.rate_limit.max_per_hour,
                per_key=tuple(limit.max_per_hour for limit in channel.rate_limit.per_key),
            )
            for channel in config.channels
            if channel.rate_limit is not None
        },
        control_hook_channels=[
            channel.name for channel in config.channels
            if channel.hooks is not None and channel.hooks.run_start is not None
            and channel.hooks.run_start.control is not None
        ],
        clock=_clock, runner=control.run_and_deliver, alarm=_alarm,
    )
    control.admission.journal = control.journal
    facade_timeout = httpx.Timeout(None, connect=30.0)
    mcp_client = httpx.AsyncClient(transport=facade_transport, timeout=facade_timeout)
    model_client = httpx.AsyncClient(transport=facade_transport, timeout=facade_timeout)
    control.facade_clients.extend((mcp_client, model_client))
    try:
        mcp = McpFacade(
            servers=mcp_servers, server_headers=mcp_headers, key=key, owned_workspace=control._owned_live,
            exclude=excluded | frozenset(memory_excluded),
            exclude_tools=frozenset(config.capability.filter.exclude.tools),
            include_tools=frozenset(config.capability.filter.include.tools), identity=identity,
            client=mcp_client, auth=ach_key.auth if ach_key else None, own_servers=own_servers,
        )
    except ValueError as exc:
        raise WorkspaceAssemblyUnavailable(str(exc)) from exc
    model = ModelFacade(
        endpoint=model_endpoint, headers=model_headers, api=config.model.type, model=config.model.name,
        key=key,
        owned_workspace=control._owned_live, identity=identity,
        client=model_client, auth=ach_key.auth if ach_key else None,
    )
    control.model_facade, control.mcp_facade = model, mcp
    control.memory_facade = memory
    control._memory_configured = memory_configured
    control._memory_endpoint = memory_endpoint
    control._memory_project = memory_project
    control._memory_headers = memory_headers
    control._memory_identity = identity
    if catalog.a2a_agents:
        control.a2a_facade = A2AEgressFacade(
            agents=catalog.a2a_agents,
            auth=ach_key.auth if ach_key else None,
            identity=identity,
            key=key,
            owned_workspace=control._owned_live,
            exclude_tools=frozenset(config.capability.filter.exclude.tools),
        )
    if config.artifacts.enabled:
        control.artifact_facade = ArtifactFacade(
            key=key,
            owned_workspace=control._owned_live,
            operations=control.artifact_operations,
            exclude_tools=frozenset(config.capability.filter.exclude.tools),
        )
    if (any(channel.type in ("a2a", "openai") for channel in config.channels)
            and INFORM_USER_TOOL not in config.capability.filter.exclude.tools):
        control.progress_facade = ProgressFacade(
            key=key, owned_workspace=control._owned_live, inform=control.inform_user,
            report_failure=control.report_failure,
        )
    metadata = catalog.model.metadata
    control._priced = metadata is not None and metadata.input_cost_per_token is not None
    delivery_targets: dict[str, tuple[str, dict[str, str]]] = {}
    delivery_secrets: list[str] = []
    for channel in config.channels:
        if channel.delivery is not None:
            delivery_headers, secrets = resolve_headers(channel.delivery.headers, env)
            delivery_targets[channel.name] = (channel.delivery.url, delivery_headers)
            delivery_secrets.extend(secrets)
    control.result_delivery = ResultDelivery(delivery_targets)
    register_secrets((*upstream_secrets, *memory_auth_secrets, *delivery_secrets))
    lifecycle = Lifecycle(control)
    control.lifecycle = lifecycle
    return control


# Hook keys added after 0.1.12. A warm workspace pod keeps its image until it closes and an
# execution pod rejects unknown /configure keys, so these are omitted while unset: a newer
# control must still configure an older execution pod during a rollout.
_ADDED_HOOK_KEYS = ("workspaceStart", "workspaceStop")


def _public_wire(public: Any) -> dict[str, Any]:
    wire = public.model_dump(by_alias=True, mode="json")
    hooks = wire.get("hooks")
    if isinstance(hooks, dict):
        for key in _ADDED_HOOK_KEYS:
            if hooks.get(key) is None:
                hooks.pop(key, None)
    # Added in 0.1.18 with a default: sent only when the config sets it explicitly.
    if "max_stall_seconds" not in public.limits.model_fields_set:
        wire["limits"].pop("maxStallSeconds", None)
    # Added in 0.1.22: sent only when set, so a warm older execution pod still parses it.
    if not public.engine.deny_tools:
        wire["engine"].pop("denyTools", None)
    # Sent only when set: an older execution pod's filter has no `include`.
    if not public.capability.filter.include.tools:
        wire["capability"]["filter"].pop("include", None)
    # Sent only when a channel has hooks.runStart.sandbox: an older execution pod rejects the key.
    if public.run_start is None:
        wire.pop("runStart", None)
    return wire


async def _noop_restore(endpoint: WorkspaceEndpoint) -> None:
    return None


async def _noop_commit(endpoint: WorkspaceEndpoint):
    return None


async def _noop_reconnect(endpoint: WorkspaceEndpoint) -> None:
    return None


async def _missing_transfer(endpoint: WorkspaceEndpoint):
    raise WorkspaceAssemblyUnavailable("persistent Workspace transfer is not available in this integration task")
