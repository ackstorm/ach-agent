# SPDX-License-Identifier: Apache-2.0
"""SessionRegistry path safety (review finding #13) and hook process-group supervision
(finding #12)."""

from __future__ import annotations

import asyncio
import tempfile

import pytest

from ach_runtime.config.schema import HookBlock, LifecycleHook
from ach_runtime.execution.sessions import (
    SESSION_STARTED_MARKER,
    SessionHookFailed,
    redact_facade_tokens,
    SessionRegistry,
    run_hook,
)
from ach_runtime.hookrun import MAX_OUTPUT_BYTES


def _hook(script: str, timeout: int = 120) -> LifecycleHook:
    return LifecycleHook(sandbox=HookBlock(script=script, timeoutSeconds=timeout))


def test_traversal_and_absolute_refs_cannot_escape_root(tmp_path) -> None:
    registry = SessionRegistry(tmp_path)
    evil = registry.get_or_create("../../../etc/passwd")
    assert tmp_path in evil.home.parents
    assert evil.home.is_relative_to(tmp_path)

    absolute = registry.get_or_create("/etc/shadow")
    assert absolute.home.is_relative_to(tmp_path)


def test_distinct_refs_never_collide_on_the_same_home(tmp_path) -> None:
    registry = SessionRegistry(tmp_path)
    a = registry.get_or_create("session-a")
    b = registry.get_or_create("session-b")
    assert a.home != b.home


def test_same_ref_always_maps_to_the_same_home(tmp_path) -> None:
    registry = SessionRegistry(tmp_path)
    first = registry.get_or_create("same-session")
    second = registry.get_or_create("same-session")
    assert first.home == second.home


async def test_scratchpad_is_under_the_temporary_directory_and_goes_at_retire(tmp_path) -> None:
    registry = SessionRegistry(tmp_path / "sessions")
    state = registry.get_or_create("s1")
    assert state.scratch.is_dir() and state.scratch.is_relative_to(tempfile.gettempdir())
    assert not state.scratch.is_relative_to(tmp_path / "sessions")
    (state.scratch / "draft.png").write_bytes(b"x")
    (state.home / ".ach-registry.json").write_text('{"sessionRef": "s1", "nativeSessionId": "n1"}')
    assert SessionRegistry(tmp_path / "sessions").inventory()[0].scratch == state.scratch
    await registry.retire("s1")
    assert not state.scratch.exists() and not state.home.exists()


async def test_clear_scratch_empties_the_scratchpad_and_keeps_the_home(tmp_path) -> None:
    registry = SessionRegistry(tmp_path / "sessions")
    state = registry.get_or_create("s1")
    (state.scratch / "clone").mkdir()
    (state.home / "opencode.db").write_text("x")
    await registry.clear_scratch(state)
    assert list(state.scratch.iterdir()) == [] and (state.home / "opencode.db").is_file()


async def test_hook_timeout_kills_the_whole_process_group(tmp_path) -> None:
    marker = tmp_path / "escaped"
    with pytest.raises(SessionHookFailed, match="hook timed out"):
        await run_hook(_hook(f"(sleep 2; touch {marker}) & sleep 30", 1), cwd=tmp_path, env={})
    await asyncio.sleep(2.5)
    assert not marker.exists(), "a backgrounded grandchild must not outlive a rejected hook"


async def test_hook_output_is_bounded(tmp_path) -> None:
    hook = _hook("yes | head -c 10000000; exit 1", 10)
    with pytest.raises(SessionHookFailed) as excinfo:
        await run_hook(hook, cwd=tmp_path, env={})
    assert len(str(excinfo.value)) < 200_000


async def test_plain_hook_tolerates_large_stdout(tmp_path) -> None:
    script = f"head -c {MAX_OUTPUT_BYTES * 2} /dev/zero"
    await run_hook(_hook(script), cwd=tmp_path, env={})



def test_facade_tokens_are_redacted() -> None:
    token = "workspace-1.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    text = f'env: {{"srv": {{"x-ach-facade-token": "{token}"}}}}; x-ach-facade-token={token} failed'
    assert token not in redact_facade_tokens(text)
    assert "<redacted>" in redact_facade_tokens(text)


def test_redaction_keeps_other_hex_digests() -> None:
    text = "sha256 " + "a" * 64
    assert redact_facade_tokens(text) == text


async def test_hook_failure_message_redacts_facade_tokens(tmp_path) -> None:
    token = "workspace-1.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    with pytest.raises(SessionHookFailed) as excinfo:
        await run_hook(_hook(f"echo '{token}' >&2; exit 2"), cwd=tmp_path, env={})
    assert token not in str(excinfo.value)
    assert "hook exited 2" in str(excinfo.value)


async def test_hook_failure_message_names_the_exit_code(tmp_path) -> None:
    with pytest.raises(SessionHookFailed) as excinfo:
        await run_hook(_hook("exit 2"), cwd=tmp_path, env={})
    assert "hook exited 2" in str(excinfo.value)


async def test_hook_timeout_covers_a_process_that_closed_its_pipes(tmp_path) -> None:
    # Closing stdout/stderr ends the drain early; the process itself must still be bounded.
    started_at = asyncio.get_running_loop().time()
    with pytest.raises(SessionHookFailed, match="timed out"):
        await run_hook(
            _hook("exec >/dev/null 2>&1; sleep 30", 1),
            cwd=tmp_path,
            env={},
        )
    assert asyncio.get_running_loop().time() - started_at < 10


async def test_lifecycle_hook_reads_an_empty_stdin(tmp_path) -> None:
    await run_hook(_hook("cat > got"), cwd=tmp_path, env={})
    assert (tmp_path / "got").read_bytes() == b""


async def test_lifecycle_hook_runs_under_sh_eu(tmp_path) -> None:
    with pytest.raises(SessionHookFailed, match="hook exited"):
        await run_hook(_hook('echo "$NOT_SET_ANYWHERE"'), cwd=tmp_path, env={})


async def test_bound_caps_the_hook_timeout(tmp_path) -> None:
    with pytest.raises(SessionHookFailed, match="timed out after 1s"):
        await run_hook(_hook("sleep 30", 120), cwd=tmp_path, env={}, bound=1)


def test_set_up_counts_either_marker(tmp_path) -> None:
    registry = SessionRegistry(tmp_path)
    fresh, old, new = (registry.get_or_create(ref) for ref in ("fresh", "old", "new"))
    (old.home / SESSION_STARTED_MARKER).touch()  # a session from before the setup marker
    registry.mark_set_up(new)
    assert (fresh.set_up, old.set_up, new.set_up) == (False, True, True)
    assert not new.started  # the engine's readiness stays its own marker
