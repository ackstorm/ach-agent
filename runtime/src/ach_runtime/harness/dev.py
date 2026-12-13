# SPDX-License-Identifier: Apache-2.0
"""Dev-only helpers of `ach-agent run` on an Agent CR: every channel feeds the one TUI session,
results are shown instead of delivered, and cron/queue events are fired by hand on the dev port."""

from __future__ import annotations

import json
import logging
import uuid
from collections import deque
from importlib import resources
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import uvicorn
from prometheus_client import generate_latest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ach_runtime.channels.event import Event
from ach_runtime.channels.routing import RoutingError, route
from ach_runtime.harness.admission import (
    AdmissionClosedError,
    AdmissionQueueFullError,
    AdmissionRateLimitedError,
    AdmissionTicket,
)
from ach_runtime.harness.result_delivery import ResultDelivery
from ach_runtime.manifest import TUI_CHANNEL, TUI_SESSION, TUI_WORKSPACE
from ach_runtime.observability.runs import _SafeRecordFormatter

log = logging.getLogger(__name__)


class DevRuns(dict):
    """invocation_id -> what the dev port reports about that run, in acceptance order."""


_TRACED = {"run started", "run step", "run tool", "invocation completed", "ACH operational anomaly"}
_TOTALS = ("duration_ms", "usage_input", "usage_output", "usage_cache_read", "usage_cost_usd")


class DevLog(logging.Handler):
    """The dev page's view of the log: a ring of every line the log file gets, and the run records
    of each invocation, in memory only."""

    def __init__(self, runs: DevRuns) -> None:
        super().__init__()
        self.runs = runs
        self.setFormatter(_SafeRecordFormatter())  # the redacted JSON line of the log file
        self.lines: deque[tuple[int, str]] = deque(maxlen=2000)
        self.trace: dict[str, list[dict[str, Any]]] = {}
        self._seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            self._seq += 1
            self.lines.append((self._seq, line))
            fields = json.loads(line)
            if fields["message"] not in _TRACED or not (inv := fields.get("invocation_id")):
                return
            entry = {**fields, "time": datetime.fromtimestamp(record.created, UTC).isoformat()}
            entries = self.trace.setdefault(inv, [])
            if len(entries) < 500:
                entries.append(entry)
            if fields["message"] == "invocation completed" and (run := self.runs.get(inv)) is not None:
                run.update({k: fields.get(k) for k in _TOTALS})
        except Exception:  # noqa: BLE001 - a log handler never breaks the run
            self.handleError(record)


def _settle(run: dict[str, Any], done: Any) -> None:
    if done.cancelled():
        run.update(state="cancelled", error="cancelled")
    elif (exc := done.exception()) is not None:
        run.update(state="failed", error=str(exc) or type(exc).__name__)
    else:
        status = done.result()
        result = getattr(status, "result", None)
        text = result.get("text") if isinstance(result, dict) else None
        run.update(state=getattr(status, "state", "failed"), text=text, error=getattr(status, "error", None))


def cron_event(channel: Any) -> Event:
    """A tick of `channel`, as CronScheduler._fire builds it."""
    tick = datetime.now(UTC).isoformat()
    return Event(event_id=f"{channel.name}:{tick}", channel=channel.name, type="cron", source="cron",
                 payload={"scheduled_tick": tick}, context={"cron": {"scheduledTick": tick}})


def queue_event(channel: Any, fields: dict[str, Any]) -> Event:
    """A message on `channel`, as QueueConsumer._handle_message builds it."""
    return Event(event_id=uuid.uuid4().hex, channel=channel.name, type="queue", source="queue",
                 payload=dict(fields))


def force_one_session(control: Any, runs: DevRuns) -> None:
    """Route every channel but the TUI's into the TUI's workspace and session, and record the runs."""
    admission = control.admission
    original = admission.admit

    def admit(routed, *, rate_limited: bool = True):
        if routed.channel == TUI_CHANNEL:
            return original(routed, rate_limited=rate_limited)
        forced = replace(routed, workspace_key=TUI_WORKSPACE, session_key=TUI_SESSION)
        ticket = original(forced, rate_limited=rate_limited)
        if isinstance(ticket, AdmissionTicket) and ticket.invocation_id not in runs:
            log.warning("ach-agent: %s %s workspace=%s session=%s", routed.channel, ticket.invocation_id,
                        routed.workspace_key, routed.session_key)
            runs[ticket.invocation_id] = run = {
                "invocation_id": ticket.invocation_id, "channel": routed.channel,
                "workspaceKey": routed.workspace_key, "sessionKey": routed.session_key,
                "state": "running", "text": None, "error": None, "delivery": None,
                "acceptedAt": datetime.now(UTC).isoformat(),
            }
            ticket.completed.add_done_callback(lambda done: _settle(run, done))
        return ticket

    admission.admit = admit


class ShownDelivery(ResultDelivery):
    """A channel's `delivery` in a dev run: the body is kept for the dev port, nothing is sent."""

    def __init__(self, targets: dict[str, tuple[str, dict[str, str]]], runs: DevRuns) -> None:
        super().__init__(targets)
        self._runs = runs

    async def _post(self, channel: str, invocation_id: str, target: tuple[str, dict[str, str]],
                    body: dict[str, Any]) -> None:
        url = target[0]
        if (run := self._runs.get(invocation_id)) is not None:
            run["delivery"] = {"url": url, "body": body}
        log.warning("ach-agent: delivery not sent: %s → %s", channel, url)


INGRESS = "http://127.0.0.1:8080"  # the control's ingress inside the container; `run` passes its own
_HOP = {"host", "content-length", "connection", "accept-encoding"}


def _auth(channel: Any, generated: dict[str, str]) -> tuple[str, str, str, bool]:
    """The header that carries the channel's secret, its scheme prefix, the value only when this run
    made it up, and whether the page signs the body with the secret (hmac) instead of sending it."""
    if channel.type == "webhook" and channel.webhook is not None:
        auth = channel.webhook.auth
        header = {"gitlab_token": "x-gitlab-token", "header_token": auth.header,
                  "hmac": "x-hub-signature-256"}.get(auth.type, "")
        return header, "", generated.get(auth.env, "") if header else "", auth.type == "hmac"
    if channel.type == "a2a" and channel.a2a is not None:
        return channel.a2a.auth.header, "", generated.get(channel.a2a.auth.env, ""), False
    if channel.type == "openai" and channel.openai is not None:
        return "authorization", "Bearer", generated.get(channel.openai.auth.env, ""), False
    return "", "", "", False


def dev_app(control: Any, runs: DevRuns, *, ui: bool = False, generated: dict[str, str] | None = None,
            transport: httpx.AsyncBaseTransport | None = None, ingress_url: str = INGRESS,
            devlog: DevLog | None = None) -> FastAPI:
    app = FastAPI()
    devlog = devlog or DevLog(runs)
    channels = {channel.name: channel for channel in control.config.channels}
    generated = generated or {}

    def json_only(request: Request) -> None:
        # a cross-site simple request cannot set this type without a preflight, which fails without CORS
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "send content-type: application/json")

    async def fire(name: str, kind: str, event_for) -> JSONResponse:
        channel = channels.get(name)
        if channel is None or channel.type != kind:
            raise HTTPException(404, f"no {kind} channel named {name}")
        try:
            ticket = await control.admission.accept(route(event_for(channel), channel))
        except RoutingError as exc:
            raise HTTPException(422, str(exc)) from exc
        except AdmissionRateLimitedError as exc:
            raise HTTPException(429, str(exc)) from exc
        except (AdmissionQueueFullError, AdmissionClosedError) as exc:
            raise HTTPException(503, "the request could not be admitted") from exc
        return JSONResponse({"invocation_id": ticket.invocation_id}, status_code=202)

    @app.post("/cron/{name}")
    async def cron(name: str, request: Request) -> JSONResponse:
        json_only(request)
        return await fire(name, "cron", cron_event)

    @app.post("/queue/{name}")
    async def queue(name: str, request: Request) -> JSONResponse:
        json_only(request)
        try:
            fields = await request.json()
        except ValueError:
            fields = None
        if not isinstance(fields, dict):
            raise HTTPException(400, "the body must be a JSON object")
        return await fire(name, "queue", lambda channel: queue_event(channel, fields))

    if ui:
        page = resources.files("ach_runtime.harness").joinpath("dev_ui.html").read_text(encoding="utf-8")

        @app.get("/", response_class=HTMLResponse)
        async def index() -> str:
            return page

    @app.get("/channels")
    async def list_channels() -> list[dict[str, Any]]:
        out = []
        for channel in channels.values():
            if channel.name == TUI_CHANNEL:
                continue
            header, scheme, value, sign = _auth(channel, generated)
            out.append({"name": channel.name, "type": channel.type, "source": channel.source,
                        "authHeader": header, "authScheme": scheme, "authValue": value, "sign": sign})
        return out

    @app.api_route("/ingress/{path:path}", methods=["GET", "POST"])
    async def ingress(path: str, request: Request) -> Response:
        # ponytail: buffered, no streaming; the page never asks for a stream
        if request.method == "POST":
            json_only(request)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
        async with httpx.AsyncClient(base_url=ingress_url, transport=transport, timeout=900) as client:
            try:
                answer = await client.request(request.method, "/" + path, content=await request.body(),
                                              headers=headers, params=request.query_params)
            except httpx.HTTPError as exc:
                raise HTTPException(502, f"the ingress did not answer: {exc}") from exc
        return Response(answer.content, status_code=answer.status_code,
                        media_type=answer.headers.get("content-type"))

    @app.get("/runs")
    async def list_runs() -> list[dict[str, Any]]:
        return list(reversed(runs.values()))

    @app.get("/runs/{invocation_id}")
    async def get_run(invocation_id: str) -> dict[str, Any]:
        if (run := runs.get(invocation_id)) is None:
            raise HTTPException(404, "unknown run")
        return run

    @app.get("/runs/{invocation_id}/trace")
    async def get_trace(invocation_id: str) -> list[dict[str, Any]]:
        if invocation_id not in runs:
            raise HTTPException(404, "unknown run")
        return devlog.trace.get(invocation_id, [])

    @app.get("/logs")
    async def get_logs(after: int = 0) -> dict[str, Any]:
        if after > devlog._seq:  # a cursor from a previous process
            after = 0
        lines = [{"seq": n, "line": line} for n, line in list(devlog.lines) if n > after][:500]
        return {"lines": lines, "next": lines[-1]["seq"] if lines else after}

    @app.get("/metrics")
    async def metrics() -> Response:  # the registry the ingress serves at /metrics
        return Response(generate_latest(), media_type="text/plain")

    return app


class DevServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield  # run_control owns SIGINT/SIGTERM


def dev_server(app: FastAPI, port: int) -> DevServer:
    return DevServer(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning",
                                      timeout_graceful_shutdown=5))  # noqa: S104
