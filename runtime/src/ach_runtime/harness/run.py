# SPDX-License-Identifier: Apache-2.0
"""The `run` role: an Agent CR in one process, with the engine's TUI attached, or
answering one `--event` request on stdout.

Single-unit topology (see harness/agent.py): not for production. The workspace is the
caller's directory; the TUI is the engine's own (opencode attaches to the session's server, pi takes the
session over once its RPC process has stopped).
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import secrets
import signal
import time
import uuid
from collections import Counter
from collections.abc import MutableMapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.channels.openai import _retrieve
from ach_runtime.channels.routing import RoutingError, route
from ach_runtime.channels.webhook import normalize_webhook
from ach_runtime.harness.agent import AGENT_FACADE_PORT, SINGLE_UNIT_WARNING, make_agent_assembly
from ach_runtime.harness.boot import run_control
from ach_runtime.harness.dev import (
    DevLog, DevRuns, ShownDelivery, cron_event, dev_app, dev_server, force_one_session, queue_event,
)
from ach_runtime.harness.local import LocalRoutingTransport, LocalSource
from ach_runtime.harness.refs import session_ref, workspace_name, workspace_ref
from ach_runtime.config.canonical import compute_config_version
from ach_runtime.config.schema import parse_config
from ach_runtime.observability.runs import configure_logging
from ach_runtime.manifest import (
    _TUI_CHANNEL, KEY_ENV, KEY_FILE_ENV, LOCAL_NAMESPACE, TUI_CHANNEL, TUI_SESSION, TUI_TOKEN_ENV, TUI_WORKSPACE, URL_ENV,
    local_skill_dirs,
)

log = logging.getLogger(__name__)

STARTUP_TIMEOUT_SECONDS = 180  # hydration + first engine start
SHUTDOWN_TIMEOUT_SECONDS = 60
INGRESS_PORT = 8080  # the launcher publishes it on the host
DEV_PORT = 8090
WARMUP_PROMPT = "A developer attached a local terminal to this session. Reply with one word: ready."


class RunError(RuntimeError):
    """`run` could not bring the agent up, or its `--event` run failed."""


def token_expiry(key: str) -> datetime | None:
    """The `exp` of a JWT-shaped key (an ach-cli login session token), read without
    verification and only for a warning; None for an `ek-` key or anything unreadable."""
    parts = key.split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        return datetime.fromtimestamp(int(claims["exp"]), tz=UTC)
    except (ValueError, KeyError, TypeError):
        return None


def _outcome_error(outcome: asyncio.Future[Any]) -> str:
    """Why a finished warm-up run produced no session: its exception, or its RunStatus error."""
    if outcome.cancelled():
        return "cancelled"
    if (exc := outcome.exception()) is not None:
        return str(exc) or type(exc).__name__
    status = outcome.result()
    return getattr(status, "error", None) or f"state {getattr(status, 'state', 'unknown')}"


def rendered_to_wire(
    doc: dict, base_dir: Path, environ: MutableMapping[str, str], notes: list[str] | None = None,
    generated: dict[str, str] | None = None,
) -> dict:
    """The wire config for `operator render --dev`'s output: what only the host knows is added here.
    An `optional` alias whose variable is unset gets a random value, reported in `notes`."""
    wire = doc["config"]
    if wire["capability"]["server"] == "ach":
        wire["capability"]["ach"].update(baseUrl=environ[URL_ENV], key={"env": KEY_ENV})
    optional = set(doc.get("optional", []))
    required = {var for alias, var in doc["secrets"].items() if alias not in optional}
    if missing := sorted(var for var in required if not environ.get(var)):
        raise RunError(f"unset variables: {', '.join(missing)}")
    for alias, var in doc["secrets"].items():
        if alias in optional and not environ.get(var):
            environ[alias] = secrets.token_urlsafe(24)
            if generated is not None:
                generated[alias] = environ[alias]
            if notes is not None:
                notes.append(f"{var} unset; this run uses {environ[alias]}")
        else:
            environ[alias] = environ[var]
    if file := doc.get("promptFile"):
        try:
            text = (base_dir / file).read_text(encoding="utf-8")
        except OSError as exc:
            raise RunError(f"dev.prompt.system.file: {exc}") from exc
        wire["prompt"] = {**wire.get("prompt", {}), "system": {"type": "text", "text": text}}
    wire["channels"] = [*wire.get("channels", []), copy.deepcopy(_TUI_CHANNEL)]
    wire.pop("infrastructure", None)  # make_agent_assembly sets the local facade
    wire.pop("configVersion", None)
    wire["configVersion"] = compute_config_version(wire)
    parse_config(wire)
    return wire


def channel_event(channels: Sequence[Any], name: str, body: str) -> RoutedEvent:
    """`body` as channel `name`'s own source would deliver it, routed by that channel: what
    `--event <body> --channel <name>` admits. A cron channel ignores the body."""
    channel = next((c for c in channels if c.name == name and c.name != TUI_CHANNEL), None)
    if channel is None:
        names = ", ".join(c.name for c in channels if c.name != TUI_CHANNEL) or "none"
        raise RunError(f"--channel {name}: no such channel (channels: {names})")
    if channel.type not in {"webhook", "queue", "cron"}:
        raise RunError(f"--channel {name}: a {channel.type} channel takes --event without --channel")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise RunError(f"--channel {name}: the event is not JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise RunError(f"--channel {name}: the event must be a JSON object")
    try:
        if channel.type == "cron":
            event = cron_event(channel)
        elif channel.type == "queue":
            event = queue_event(channel, payload)
        elif (event := normalize_webhook(payload, {}, channel)) is None:
            raise RunError(f"--channel {name}: the {channel.source} source ignores this event")
        return route(event, channel)
    except (RoutingError, ValueError) as exc:
        raise RunError(f"--channel {name}: {exc}") from None


def run_summary(trace: Sequence[dict[str, Any]]) -> str:
    """One line from a run's records: steps, tool calls by server, seconds and cost."""
    steps = sum(1 for e in trace if e.get("message") == "run step")
    tools = Counter(str(e.get("tool")).split("_", 1)[0] for e in trace if e.get("message") == "run tool")
    line = f"{steps} steps, {sum(tools.values())} tool calls"
    if tools:
        line += " (" + ", ".join(f"{server} {n}" for server, n in tools.most_common()) + ")"
    done = next((e for e in trace if e.get("message") == "invocation completed"), {})
    if isinstance(ms := done.get("duration_ms"), (int, float)):
        line += f", {ms / 1000:.0f} s"
    if isinstance(cost := done.get("usage_cost_usd"), (int, float)):
        line += f", ${cost:.2f}"
    return line


async def _wait(predicate, what: str, control: asyncio.Task[None], deadline: float):
    """Poll `predicate` until it returns a truthy value; fail if control dies or time runs out."""
    while time.monotonic() < deadline:
        if control.done():
            control.result()  # re-raises the control failure
            raise RunError(f"the agent stopped before {what}")
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.5)
    raise RunError(f"timed out waiting for {what}")


async def _reply(ticket: Any, control: asyncio.Task[None], stdout: int) -> int:
    """Wait for the one `--event` run and write its final reply to `stdout`."""
    await asyncio.wait({ticket.completed, control}, return_when=asyncio.FIRST_COMPLETED)
    outcome = ticket.completed
    if not outcome.done():
        control.result()  # re-raises the control failure
        raise RunError("the agent stopped before the run finished")
    status = None if outcome.cancelled() or outcome.exception() is not None else outcome.result()
    if getattr(status, "state", None) != "completed":
        raise RunError(f"the run failed: {_outcome_error(outcome)}")
    text = status.result.get("text") if isinstance(status.result, dict) else None
    os.write(stdout, f"{text or ''}\n".encode())
    return 0


async def run_local(
    manifest_path: Path, *, workspace: Path, data_dir: Path,
    tui: Sequence[str] | None = None, log_path: Path | None = None, event_text: str | None = None,
    event_channel: str | None = None, ui: bool = False, with_tui: bool = True,
    **assembly_kwargs: Any,
) -> int:
    """Run the agent with its TUI attached. With `event_text`, the request replaces the warm-up turn,
    no TUI starts, and the final reply is written to stdout; with `event_channel` too, `event_text` is
    that channel's body and goes through its routing and prompt. `ui` serves the dev page; without `with_tui`
    there is no TUI and no warm-up turn, and the run lasts until SIGINT/SIGTERM."""
    if not (rendered := os.environ.get("ACH_AGENT_RENDER")):
        raise RunError("ach-agent run: start it with the ach-agent launcher")
    generated: dict[str, str] = {}
    base_dir = manifest_path.resolve().parent
    notes: list[str] = []
    doc = json.loads(rendered)
    if doc["config"]["capability"]["server"] == "ach" and (not os.environ.get(KEY_ENV) or not os.environ.get(URL_ENV)):
        raise RunError(f"no ACH credential: set {URL_ENV} and {KEY_ENV} or run `ach-cli login`")
    wire = rendered_to_wire(doc, base_dir, os.environ, notes, generated)
    # Checked before anything starts: a body the channel cannot route fails at once.
    routed = channel_event(parse_config(wire).channels, event_channel, event_text) if event_channel else None
    name = wire["agent"]["name"]
    local_skills = local_skill_dirs(doc.get("skills", []), base_dir)
    assembly_kwargs["memory_off"] = True
    assembly_kwargs["extra_environments"] = tuple(doc.get("environments", ()))
    hidden = set(doc["secrets"]) | set(doc["secrets"].values())
    notes.append("WARN profile not loaded; local defaults used")
    if event_text is None and with_tui:
        notes += ["NOTE text typed in the TUI while an event runs joins that run",
                  "NOTE an event waiting behind a typed turn is charged that turn's time"]
    if "memory" in wire:
        notes.append("WARN memory not loaded in a dev run")
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = data_dir / "config.json"
    config_path.write_text(json.dumps(wire), encoding="utf-8")
    os.environ.setdefault("ACH_SANDBOX_KEY", secrets.token_urlsafe(32))
    os.environ[TUI_TOKEN_ENV] = secrets.token_urlsafe(32)

    def say(message: str) -> None:
        os.write(terminal, f"ach-agent: {message}\n".encode())

    created: list[LocalSource] = []
    controls: list[Any] = []
    runs = DevRuns()
    devlog = DevLog(runs)  # the page's view, and the records an --event run's summary reads
    configure_logging()  # first, or the handler on root hides the warning from lastResort
    logging.getLogger().addHandler(devlog)
    dev: Any = None
    dev_task: asyncio.Task[None] | None = None
    task: asyncio.Task[None] | None = None
    proc: asyncio.subprocess.Process | None = None
    terminal = os.dup(2)
    stdout = os.dup(1)
    try:
        if log_path is not None:  # the TUI owns the terminal: harness and engine logs go to the file
            log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.dup2(log_fd, 2)
            if event_text is not None:  # stdout carries the reply alone; uvicorn's access log goes to fd 1
                os.dup2(log_fd, 1)
            os.close(log_fd)
        for note in notes:
            say(note)
        log.warning(SINGLE_UNIT_WARNING)
        inner = make_agent_assembly(
            data_dir, LocalRoutingTransport(), created, workspace_dir=workspace, **assembly_kwargs
        )

        async def assembly(config):
            controls.append(control := await inner(config))
            control.local_skills = local_skills
            control.single_session = True
            force_one_session(control, runs)
            targets = {c.name: (c.delivery.url, {}) for c in config.channels if c.delivery is not None}
            await control.result_delivery.close()
            control.result_delivery = ShownDelivery(targets, runs)
            return control

        # Listen like the prod control; the launcher publishes the ports on the host's loopback.
        bind = {"host": "0.0.0.0", "ingress_port": INGRESS_PORT, "facade_host": "127.0.0.1"}  # noqa: S104
        task = asyncio.create_task(run_control(
            config_path, facade_port=AGENT_FACADE_PORT, host_api=False, assembly=assembly,
            start_sources=False, **bind,
        ))
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{INGRESS_PORT}", timeout=10) as client:

            async def ready() -> bool:
                try:
                    return (await client.get("/readyz")).status_code == 200
                except httpx.TransportError:
                    return False

            await _wait(ready, "the harness to be ready", task, deadline)
        if event_text is None:
            dev = dev_server(dev_app(controls[0], runs, ui=ui, generated=generated, devlog=devlog, ingress_url=f"http://127.0.0.1:{INGRESS_PORT}"), DEV_PORT)
            dev_task = asyncio.create_task(dev.serve())

        if not with_tui and event_text is None:  # the page and the channels are the whole run
            say(f"{name} ready")
            await asyncio.wait({task})
            if not task.cancelled() and task.exception() is not None:
                say(f"the agent stopped: {task.exception()}")
                return 1
            return 0
        say(f"{name} ready; starting the session")
        if routed is None:
            event = Event(event_id=f"tui:{uuid.uuid4().hex}", channel=TUI_CHANNEL, type="webhook",
                          source="generic", payload={"text": WARMUP_PROMPT if event_text is None else event_text})
            routed = RoutedEvent(event=event, workspace_key=TUI_WORKSPACE, session_key=TUI_SESSION)
        ticket = controls[0].admission.admit(routed)
        # Admission owns both outcomes; retrieve a failure so it is never "unretrieved".
        ticket.started.add_done_callback(_retrieve)
        ticket.completed.add_done_callback(_retrieve)
        if event_text is not None:
            try:
                return await _reply(ticket, task, stdout)
            finally:
                say(f"run: {run_summary(devlog.trace.get(ticket.invocation_id, []))}")

        wref = workspace_ref(LOCAL_NAMESPACE, wire["agent"]["uid"], TUI_WORKSPACE)
        unit, sref = workspace_name(name, wref), session_ref(wref, TUI_SESSION)

        async def target():
            for source in created:
                engine = source.engine(unit)
                if engine is not None and (found := await engine.tui_command(sref)) is not None:
                    return found
            if (done := ticket.completed).done():  # the warm-up run ended with no session to attach to
                raise RunError(f"the warm-up run failed: {_outcome_error(done)}")
            return None

        command = await _wait(target, "the TUI session to start", task, deadline)
        if KEY_FILE_ENV not in os.environ and (expires := token_expiry(os.environ.get(KEY_ENV, ""))) is not None:
            minutes = int((expires - datetime.now(UTC)).total_seconds() // 60)
            say(f"warning: the ACH session token expires at {expires:%H:%M} UTC (in {minutes} min); "
                "restart ach-agent run after that")
        say(f"workspace {workspace}; quit the TUI to stop the agent")
        # the TUI talks only to the session's server: `hidden` stays out of its environment
        env = {k: v for k, v in os.environ.items() if not k.startswith("ACH_") and k not in hidden}
        env.update(command.env)
        env["HOME"] = str(data_dir / "tui-home")
        Path(env["HOME"]).mkdir(exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            *(tui or command.program), *command.args, env=env, cwd=workspace, stderr=terminal,
        )
        # The TUI ends the run, and so does the harness stopping under it (docker stop, a crash).
        tui_exit = asyncio.ensure_future(proc.wait())
        await asyncio.wait({tui_exit, task}, return_when=asyncio.FIRST_COMPLETED)
        if tui_exit.done():
            return tui_exit.result()
        cause = None if task.cancelled() else task.exception()
        say(f"the agent stopped under the TUI: {cause or 'shut down'}")
        return 1
    finally:
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                proc.kill()
        if dev is not None:
            dev.should_exit = True
            await asyncio.gather(dev_task, return_exceptions=True)
        if task is not None and not task.done():
            os.kill(os.getpid(), signal.SIGTERM)  # run_control owns SIGTERM: graceful drain
            try:
                await asyncio.wait_for(task, SHUTDOWN_TIMEOUT_SECONDS)
            except Exception:
                task.cancel()
        for source in created:  # stops engine processes; the workspace directory is kept
            await source.aclose()
        logging.getLogger().removeHandler(devlog)
        say("stopped")
        if log_path is not None:
            os.dup2(terminal, 2)
            if event_text is not None:
                os.dup2(stdout, 1)
        os.close(terminal)
        os.close(stdout)
