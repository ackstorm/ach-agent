# SPDX-License-Identifier: Apache-2.0
"""`run` on `operator render --dev` output, and `assemble(memory_off=True)`."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ach_runtime.config.canonical import compute_config_version
from ach_runtime.config.schema import parse_config
from ach_runtime.harness.control import assemble
from ach_runtime.harness.run import RunError, rendered_to_wire

FIXTURES = Path(__file__).parents[1] / "config" / "fixtures"
ENV = {"ACH_SANDBOX_KEY": "harness-key", "ACH_AGENT_MODEL_H0": "model-secret-1",
       "ACH_AGENT_MCP_SERPER_H0": "serper-secret-1"}


def _doc() -> dict:
    config = json.loads((FIXTURES / "pr-review-runtime.json").read_text(encoding="utf-8"))
    config["prompt"] = {"system": {"type": "text", "text": "replaced"}, "compose": "replace"}
    return {"config": config, "secrets": {"ACH_AGENT_MCP_GITLAB_H0": "GITLAB_RW_TOKEN"}, "promptFile": "AGENTS.md"}


def test_rendered_to_wire(tmp_path) -> None:
    (tmp_path / "AGENTS.md").write_text("be brief", encoding="utf-8")
    environ = {"ACH_URL": "https://ach.example", "ACH_KEY": "key-value-1", "GITLAB_RW_TOKEN": "tok-value-1"}
    wire = rendered_to_wire(_doc(), tmp_path, environ)
    assert wire["capability"]["ach"]["baseUrl"] == "https://ach.example"
    assert wire["capability"]["ach"]["key"] == {"env": "ACH_KEY"}
    assert environ["ACH_AGENT_MCP_GITLAB_H0"] == "tok-value-1"
    assert wire["prompt"]["system"] == {"type": "text", "text": "be brief"}
    assert [c["name"] for c in wire["channels"]] == ["tui"]
    assert "infrastructure" not in wire
    assert wire["configVersion"] == compute_config_version({k: v for k, v in wire.items() if k != "configVersion"})
    parse_config(copy.deepcopy(wire))


def test_rendered_to_wire_names_an_unset_variable(tmp_path) -> None:
    (tmp_path / "AGENTS.md").write_text("x", encoding="utf-8")
    with pytest.raises(RunError, match="GITLAB_RW_TOKEN"):
        rendered_to_wire(_doc(), tmp_path, {"ACH_URL": "https://ach.example", "ACH_KEY": "key-value-1"})


def test_rendered_to_wire_names_a_missing_prompt_file(tmp_path) -> None:
    environ = {"ACH_URL": "https://ach.example", "ACH_KEY": "key-value-1", "GITLAB_RW_TOKEN": "tok-value-1"}
    with pytest.raises(RunError, match=r"dev\.prompt\.system\.file"):
        rendered_to_wire(_doc(), tmp_path, environ)


async def test_assemble_memory_off() -> None:
    wire = json.loads((FIXTURES / "standalone-runtime.json").read_text(encoding="utf-8"))
    wire["workspace"]["persistence"] = {"type": "none"}
    wire["artifacts"]["enabled"] = False
    wire["memory"] = {"type": "ach-memory", "achMemory": {"mcpServerId": "serper"}}
    wire["configVersion"] = compute_config_version(wire)
    control = await assemble(parse_config(wire), environ=ENV, memory_off=True)
    try:
        assert control.memory_facade is None
        assert control._memory_configured is False
        endpoint = SimpleNamespace(name="w")
        assert "serper" not in json.dumps(control._catalog_for(endpoint), default=str)
    finally:
        await control.close()
