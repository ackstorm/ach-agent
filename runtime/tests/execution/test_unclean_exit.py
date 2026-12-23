# SPDX-License-Identifier: Apache-2.0
"""Saving a session whose engine did not exit cleanly: a dead engine is a permanent refusal,
a stop that had to be forced is worth asking again."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from ach_runtime.execution.app import _error_response
from ach_runtime.execution.service import ExecutionService
from ach_runtime.execution.sessions import SessionRegistry
from ach_runtime.execution.snapshots import export_session

REF = "se" * 16


class _Engine:
    family = "opencode"

    def __init__(self, *, alive: bool, clean_once_stopped: bool) -> None:
        self.native = SimpleNamespace(alive=alive, sid="ses_1")
        self._sessions = {REF: self.native}
        self.clean_once_stopped = clean_once_stopped

    async def suspend(self, session_ref):
        if self.native.alive:
            self.native.alive = False  # forced
            return False
        return self.clean_once_stopped

    async def snapshot(self, session_ref, **kwargs):
        return None


def _service(tmp_path: Path, public, engine: _Engine) -> ExecutionService:
    service = ExecutionService(engine=engine, sessions=SessionRegistry(tmp_path / "sessions"),
                               workspace_dir=tmp_path / "workspace", workspace_ref="ws-ref")
    service.configure(public)
    service._sessions.get_or_create(REF)
    return service


async def _status(service: ExecutionService) -> int:
    with pytest.raises(RuntimeError, match="clean exit") as raised:
        await export_session(service, REF)
    return _error_response(raised.value).status_code


async def test_a_dead_engine_is_refused_for_good(tmp_path, public_config_fixture) -> None:
    service = _service(tmp_path, public_config_fixture, _Engine(alive=False, clean_once_stopped=False))
    assert await _status(service) == 422


async def test_a_forced_stop_is_asked_again_and_then_refused(tmp_path, public_config_fixture) -> None:
    service = _service(tmp_path, public_config_fixture, _Engine(alive=True, clean_once_stopped=False))
    assert await _status(service) == 502
    assert await _status(service) == 422


async def test_an_engine_that_can_be_saved_after_a_forced_stop_is(tmp_path, public_config_fixture) -> None:
    service = _service(tmp_path, public_config_fixture, _Engine(alive=True, clean_once_stopped=True))
    assert await _status(service) == 502
    assert (await export_session(service, REF)).is_file()
