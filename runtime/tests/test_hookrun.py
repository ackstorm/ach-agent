# SPDX-License-Identifier: Apache-2.0
"""The one hook runner (spec §4.7) and the `on` decision (spec §4.6)."""

from __future__ import annotations

import asyncio

import pytest

from ach_runtime.hookrun import MAX_OUTPUT_BYTES, TAIL_CHARS, ScriptError, ScriptResult, decide, run_script


async def test_returns_the_exit_code_and_both_streams(tmp_path) -> None:
    result = await run_script("echo hi; echo oops >&2; exit 78", cwd=tmp_path, env={}, bound=5)
    assert result == ScriptResult(78, "hi\n", "oops\n", False)


async def test_runs_under_sh_eu(tmp_path) -> None:
    unset = await run_script('echo "$NOT_SET_ANYWHERE"', cwd=tmp_path, env={}, bound=5)
    failed = await run_script("false; echo after", cwd=tmp_path, env={}, bound=5)
    assert unset.returncode != 0
    assert (failed.returncode, failed.stdout) == (1, "")


async def test_env_and_cwd_are_exactly_what_the_caller_passes(tmp_path) -> None:
    result = await run_script('echo "$ONLY ${HOME:-nohome}"; pwd', cwd=tmp_path, env={"ONLY": "this"}, bound=5)
    assert result.stdout.splitlines() == ["this nohome", str(tmp_path.resolve())]


async def test_stdin_is_written_then_closed(tmp_path) -> None:
    fed = await run_script("cat", cwd=tmp_path, env={}, bound=5, stdin=b"the prompt")
    empty = await run_script("cat", cwd=tmp_path, env={}, bound=5)
    assert (fed.stdout, empty.stdout) == ("the prompt", "")


async def test_a_script_that_ignores_a_large_stdin_still_finishes(tmp_path) -> None:
    result = await run_script("echo done", cwd=tmp_path, env={}, bound=5, stdin=b"x" * 1_000_000)
    assert (result.returncode, result.stdout) == (0, "done\n")


async def test_each_stream_keeps_its_tail_within_the_cap(tmp_path) -> None:
    script = (
        f"head -c {MAX_OUTPUT_BYTES} /dev/zero | tr '\\0' x; echo END; "
        f"head -c {MAX_OUTPUT_BYTES} /dev/zero | tr '\\0' y >&2; echo LAST >&2"
    )
    result = await run_script(script, cwd=tmp_path, env={}, bound=10)
    assert result.stdout_overflow
    assert len(result.stdout) == MAX_OUTPUT_BYTES and result.stdout.endswith("END\n")
    assert len(result.stderr) == MAX_OUTPUT_BYTES and result.stderr.endswith("LAST\n")


async def test_stdout_at_the_cap_is_not_an_overflow(tmp_path) -> None:
    result = await run_script(f"head -c {MAX_OUTPUT_BYTES} /dev/zero | tr '\\0' x", cwd=tmp_path, env={}, bound=10)
    assert (len(result.stdout), result.stdout_overflow) == (MAX_OUTPUT_BYTES, False)


async def test_timeout_kills_the_whole_process_group(tmp_path) -> None:
    marker = tmp_path / "escaped"
    with pytest.raises(ScriptError, match="timed out after 1s"):
        await run_script(f"(sleep 2; touch {marker}) & sleep 30", cwd=tmp_path, env={}, bound=1)
    await asyncio.sleep(2.5)
    assert not marker.exists(), "a backgrounded grandchild must not outlive a killed hook"


async def test_timeout_covers_a_script_that_closed_its_pipes(tmp_path) -> None:
    started = asyncio.get_running_loop().time()
    with pytest.raises(ScriptError, match="timed out"):
        await run_script("exec >/dev/null 2>&1; sleep 30", cwd=tmp_path, env={}, bound=1)
    assert asyncio.get_running_loop().time() - started < 10


async def test_cancel_kills_the_group_and_propagates(tmp_path) -> None:
    marker = tmp_path / "escaped"
    task = asyncio.create_task(
        run_script(f"(sleep 2; touch {marker}) & sleep 30", cwd=tmp_path, env={}, bound=60)
    )
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(2.5)
    assert not marker.exists()


async def test_a_launch_error_is_a_script_error(tmp_path) -> None:
    with pytest.raises(ScriptError, match="could not start"):
        await run_script("true", cwd=tmp_path / "missing", env={}, bound=5)


async def test_no_time_left_is_a_script_error(tmp_path) -> None:
    with pytest.raises(ScriptError, match="no time left"):
        await run_script("true", cwd=tmp_path, env={}, bound=0)


def _result(code: int = 0, stdout: str = "", stderr: str = "", overflow: bool = False) -> ScriptResult:
    return ScriptResult(code, stdout, stderr, overflow)


def test_decide_maps_the_exit_code() -> None:
    on = {"0": "continue", "78": "skip", "3": "answer", "4": "fail"}
    assert decide(on, _result(0), stdout_used=False) == ("continue", None)
    assert decide(on, _result(78), stdout_used=False) == ("skip", None)
    assert decide(on, _result(3, "the reply"), stdout_used=False) == ("answer", None)
    assert decide(on, _result(4, stderr="bad\n"), stdout_used=False) == ("fail", "exited 4: bad")
    assert decide(on, _result(4), stdout_used=False) == ("fail", "exited 4")


def test_decide_fails_an_unlisted_code_with_the_stderr_tail() -> None:
    stderr = "x" * (TAIL_CHARS + 10) + "END\n"
    action, reason = decide({"0": "continue"}, _result(2, stderr=stderr), stdout_used=False)
    assert action == "fail"
    assert reason == "exited 2: " + stderr.strip()[-TAIL_CHARS:]


def test_decide_fails_an_answer_with_empty_stdout() -> None:
    assert decide({"0": "answer"}, _result(0, " \n"), stdout_used=False) == ("fail", "answered with empty stdout")


@pytest.mark.parametrize(("on", "used"), [({"0": "continue"}, True), ({"0": "answer"}, False)])
def test_decide_raises_on_an_overflow_of_stdout_it_uses(on, used) -> None:
    with pytest.raises(ScriptError, match="exceeds"):
        decide(on, _result(0, "x", overflow=True), stdout_used=used)


def test_decide_ignores_an_overflow_of_logged_stdout() -> None:
    assert decide({"0": "continue"}, _result(0, "x", overflow=True), stdout_used=False) == ("continue", None)


def test_decide_ignores_an_overflow_when_the_exit_code_does_not_use_stdout() -> None:
    on = {"0": "continue", "78": "skip"}
    assert decide(on, _result(78, "x", overflow=True), stdout_used=True) == ("skip", None)
