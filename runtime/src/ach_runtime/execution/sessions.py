# SPDX-License-Identifier: Apache-2.0
"""Session-keyed private HOME/XDG registry + agent session hooks (contract §§4,6).

Each `session_ref` gets one private HOME and one scratchpad, reserved exclusively via a
per-key `asyncio.Lock` (adapted from old-ach-agent's `engine/base/pool.py` keyed-reservation
idea, without the alive-process-reuse-ignoring-new-config branch the contract explicitly
retires). Hook success markers live inside that private directory — never a Workspace-wide
marker — matching old `execution/service.py:SESSION_STARTED_MARKER`.

`session_ref` is an opaque string (contract: minted by Task 3's harness.refs, never parsed
here) — review finding #13: an opaque string is not automatically a safe path component, so
every directory is named from its SHA-256 digest, never the raw ref.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

from ach_runtime.config.schema import LifecycleHook
from ach_runtime.hookrun import ScriptError, ScriptResult, decide, run_script, tail
from ach_runtime.storage.archive import _owned

log = logging.getLogger(__name__)

SESSION_STARTED_MARKER = ".ach-session-started"
# sessionStart succeeded (or there is none) — apart from the engine's readiness, which
# `SESSION_STARTED_MARKER` keeps recording (`initialized` in the session info).
SESSION_SETUP_MARKER = ".ach-session-setup"
# Root path ruling: a fixed image/CLI default, not a new CR field — Task 9 composes roots.
DEFAULT_SESSIONS_ROOT = Path("/sandbox/ach/sessions")


_FACADE_TOKEN = re.compile(r"[^\s\"'/=]+\.[0-9a-f]{64}\b")


def redact_facade_tokens(text: str) -> str:
    """A facade token (`<claim>.<hmac>`) works as a bearer credential and hooks hold one in
    `ACH_MCP_HEADERS`: never let it reach errors, logs or A2A replies."""
    return _FACADE_TOKEN.sub("<redacted>", text)


class SessionHookFailed(RuntimeError):
    """A lifecycle hook exited non-zero, timed out, or could not start."""


def _safe_dir_name(session_ref: str) -> str:
    return hashlib.sha256(session_ref.encode("utf-8")).hexdigest()


@dataclass
class SessionState:
    session_ref: str
    home: Path
    scratch: Path
    native_session_id: str | None = None
    started: bool = False
    suspend_hook_failed: bool | None = None
    suspended: bool = False  # its manifest covers every turn run so far

    @property
    def set_up(self) -> bool:
        """sessionStart has nothing left to do here. A session from before the setup marker
        counts as set up once its engine started."""
        return any((self.home / marker).is_file() for marker in (SESSION_SETUP_MARKER, SESSION_STARTED_MARKER))


class SessionRegistry:
    """Reserves one private HOME per `session_ref` under `root` and one scratchpad under the
    process's temporary directory (`/tmp` in a sandbox): never on `/sandbox`, whose volume is a
    node's disk outside the pod's ephemeral-storage limit, or the Workspace PVC with type volume.
    The scratchpad goes with the container, whatever the persistence type."""

    def __init__(self, root: Path = DEFAULT_SESSIONS_ROOT) -> None:
        self._root = root
        self._scratch_root = Path(tempfile.gettempdir()) / "ach" / "scratch"
        self._sessions: dict[str, SessionState] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, session_ref: str) -> asyncio.Lock:
        lock = self._locks.get(session_ref)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_ref] = lock
        return lock

    def lock(self, session_ref: str) -> asyncio.Lock:
        """Exclusive reservation for this session — held through native settlement, not
        merely through admission (review finding #3)."""
        return self._lock_for(session_ref)

    def get_or_create(self, session_ref: str) -> SessionState:
        state = self._sessions.get(session_ref)
        if state is None:
            safe = _safe_dir_name(session_ref)
            home = self._root / safe / "home"
            scratch = self._scratch_root / safe
            home.mkdir(parents=True, exist_ok=True)
            scratch.mkdir(parents=True, exist_ok=True)
            state = SessionState(
                session_ref=session_ref,
                home=home,
                scratch=scratch,
                started=(home / SESSION_STARTED_MARKER).exists(),
            )
            self._sessions[session_ref] = state
        return state

    def get(self, session_ref: str) -> SessionState | None:
        return self._sessions.get(session_ref)

    def inventory(self) -> list[SessionState]:
        """Return known sessions and cold sessions described by their HOME manifest."""
        if self._root.is_dir():
            for home in self._root.glob("*/home"):
                manifest_path = home / ".ach-registry.json"
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    session_ref = manifest["sessionRef"]
                    native_session_id = manifest["nativeSessionId"]
                    if not isinstance(session_ref, str) or _safe_dir_name(session_ref) != home.parent.name:
                        continue
                    state = self._sessions.get(session_ref)
                    if state is None:
                        state = SessionState(
                            session_ref=session_ref,
                            home=home,
                            scratch=self._scratch_root / home.parent.name,
                            native_session_id=native_session_id,
                        )
                        self._sessions[session_ref] = state
                    elif native_session_id:
                        state.native_session_id = native_session_id
                    state.started = (home / SESSION_STARTED_MARKER).is_file()
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        return list(self._sessions.values())

    async def prune(self, retention_days: int) -> int:
        """Delete the session roots unused for `retention_days`, with their scratchpads; returns
        how many were deleted. With persistence type volume the sessions root is
        on the Workspace PVC and outlives the sandbox. A session's last use is the mtime of its
        manifest (written at every suspend), else of its HOME. A session reserved by work in
        this process is left alone."""
        if not self._root.is_dir():
            return 0
        cutoff = time.time() - retention_days * 86400
        refs = {_safe_dir_name(ref): ref for ref in self._sessions}
        pruned = 0
        for session_dir in list(self._root.iterdir()):
            if session_dir.is_symlink() or not session_dir.is_dir():
                continue
            ref = refs.get(session_dir.name)
            if ref is not None and self._lock_for(ref).locked():
                continue
            home = session_dir / "home"
            manifest = home / ".ach-registry.json"
            stamp = manifest if manifest.is_file() else home if home.is_dir() else session_dir
            if stamp.stat().st_mtime < cutoff:
                await asyncio.to_thread(shutil.rmtree, session_dir)
                await asyncio.to_thread(shutil.rmtree, self._scratch_root / session_dir.name, ignore_errors=True)
                if ref is not None:
                    del self._sessions[ref]
                pruned += 1
        return pruned

    async def clear_scratch(self, state: SessionState) -> None:
        """Empty a closing session's scratchpad: it never outlives the conversation, and a kept
        HOME must not pile up scratchpads against the pod's ephemeral-storage limit."""
        await _owned(shutil.rmtree, state.scratch, ignore_errors=True)
        state.scratch.mkdir(parents=True, exist_ok=True)

    def mark_started(self, state: SessionState) -> None:
        (state.home / SESSION_STARTED_MARKER).touch()
        state.started = True

    def mark_set_up(self, state: SessionState) -> None:
        (state.home / SESSION_SETUP_MARKER).touch()

    async def retire(self, session_ref: str) -> None:
        """Delete this session's private HOME root and scratchpad after a durable close receipt
        (I6). Refuses a symlinked or escaped root rather than deleting the wrong tree.
        Preserves `self._locks` (a retire caller is holding that exact lock) and the
        registry entry is removed only once deletion succeeds."""
        if session_ref not in self._sessions:
            return
        session_dir = self._root / _safe_dir_name(session_ref)
        if session_dir.is_symlink():
            raise RuntimeError(f"refusing to retire a symlinked session root: {session_dir}")
        if session_dir.exists():
            if session_dir.resolve().parent != self._root.resolve():
                raise RuntimeError(f"refusing to retire an escaped session root: {session_dir}")
            await _owned(shutil.rmtree, session_dir)
        await _owned(shutil.rmtree, self._scratch_root / session_dir.name, ignore_errors=True)
        del self._sessions[session_ref]


def redacted(result: ScriptResult) -> ScriptResult:
    """`result` with facade tokens redacted from both streams, before anything logs or uses them."""
    return replace(
        result, stdout=redact_facade_tokens(result.stdout), stderr=redact_facade_tokens(result.stderr)
    )


async def run_hook(
    hook: LifecycleHook | None, *, cwd: Path, env: dict[str, str], bound: float | None = None
) -> None:
    """Run one lifecycle hook (spec §4.6): it passes or fails. A non-zero exit or a technical
    error raises `SessionHookFailed`; `bound` caps its `timeoutSeconds`; its stdout is logged."""
    if hook is None:
        return
    limit = float(hook.sandbox.timeout_seconds)
    if bound is not None:
        limit = min(limit, bound)
    try:
        result = redacted(await run_script(hook.sandbox.script, cwd=cwd, env={**env, "HOME": str(cwd)}, bound=limit))
    except ScriptError as exc:
        raise SessionHookFailed(f"hook {exc}") from None
    if result.stdout.strip():
        log.info("lifecycle hook stdout: %s", tail(result.stdout))
    action, reason = decide({"0": "continue"}, result, stdout_used=False)
    if action != "continue":
        raise SessionHookFailed(f"hook {reason}")
