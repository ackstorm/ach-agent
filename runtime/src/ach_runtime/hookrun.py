# SPDX-License-Identifier: Apache-2.0
"""The one runner for every hook script (spec §4.7) and the `on` decision (spec §4.6).

`/bin/sh -eu -c <script>` in its own process group, killed on timeout and on cancel; stdin is
written then closed; each stream is drained to EOF and keeps its last `MAX_OUTPUT_BYTES`. A
timeout, a launch error or an overflow of stdout the hook's result uses is a technical status
(`ScriptError`), never an exit code. Callers redact a result before using it.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ach_runtime.config.schema import RunAction
from ach_runtime.engine.base import _kill_process_group

MAX_OUTPUT_BYTES = 64 * 1024
TAIL_CHARS = 500  # of stderr in a failure reason, of stdout in a log line
KILL_CONFIRM_SECONDS = 5.0


@dataclass(frozen=True)
class ScriptResult:
    returncode: int
    stdout: str  # decoded, its last MAX_OUTPUT_BYTES
    stderr: str  # decoded, its last MAX_OUTPUT_BYTES
    stdout_overflow: bool


class ScriptError(RuntimeError):
    """Technical status: launch error, timeout, overflow of used stdout. Never an exit code."""


def tail(text: str) -> str:
    return text.strip()[-TAIL_CHARS:]


async def _drain(stream: asyncio.StreamReader) -> tuple[bytes, bool]:
    """Read a pipe to EOF (a full pipe never blocks the script), keeping its last bytes."""
    kept = bytearray()
    overflow = False
    while chunk := await stream.read(65536):
        kept += chunk
        if len(kept) > MAX_OUTPUT_BYTES:
            overflow = True
            del kept[:-MAX_OUTPUT_BYTES]
    return bytes(kept), overflow


async def run_script(
    script: str, *, cwd: Path, env: dict[str, str], bound: float, stdin: bytes = b""
) -> ScriptResult:
    if bound <= 0:
        raise ScriptError("no time left to run")
    try:
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh", "-eu", "-c", script, cwd=str(cwd), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True,
        )
    except OSError as exc:
        raise ScriptError(f"could not start: {exc}") from None
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    async def feed() -> None:
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # a script that never reads its stdin
        finally:
            proc.stdin.close()

    async def run() -> tuple[tuple[bytes, bool], tuple[bytes, bool]]:
        _, out, err = await asyncio.gather(feed(), _drain(proc.stdout), _drain(proc.stderr))
        await proc.wait()  # inside the bound: a script that closed its pipes still times out
        return out, err

    try:
        (stdout, overflow), (stderr, _) = await asyncio.wait_for(run(), timeout=bound)
    except (TimeoutError, asyncio.CancelledError) as exc:
        await _kill_process_group(proc.pid, confirm_timeout=KILL_CONFIRM_SECONDS)
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise ScriptError(f"timed out after {bound:g}s") from None
    assert proc.returncode is not None
    return ScriptResult(
        proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace"), overflow
    )


def decide(
    on: Mapping[str, RunAction], result: ScriptResult, *, stdout_used: bool
) -> tuple[RunAction, str | None]:
    """What the exit code does: the action and, for "fail", the reason. An exit code not in
    `on` fails. Raises `ScriptError` when stdout the result uses overflowed the cap."""
    action = on.get(str(result.returncode), "fail")
    if result.stdout_overflow and ((stdout_used and action == "continue") or action == "answer"):
        raise ScriptError(f"stdout exceeds {MAX_OUTPUT_BYTES} bytes")
    if action == "fail":
        reason = tail(result.stderr)
        return "fail", f"exited {result.returncode}" + (f": {reason}" if reason else "")
    if action == "answer" and not result.stdout.strip():
        return "fail", "answered with empty stdout"
    return action, None
