# SPDX-License-Identifier: Apache-2.0
"""workspace-v3 capability block: server selection, headers, memory rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ach_runtime.config.public import public_config
from ach_runtime.config.schema import ConfigError, parse_config
from ach_runtime.config.canonical import compute_config_version

FIXTURES = Path(__file__).parent / "fixtures"


def _wire(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _parse(wire: dict):
    wire["configVersion"] = compute_config_version(wire)
    return parse_config(wire)


def test_standalone_fixture_parses_and_projects_model():
    cfg = _parse(_wire("standalone-runtime.json"))
    assert cfg.schema_version == "workspace-v3"
    assert cfg.capability.server == "standalone"
    assert cfg.model.name == "anthropic/claude-sonnet-5.5"
    assert cfg.model.type == "openai"
    assert cfg.identity_environment == cfg.agent.namespace


def test_ach_fixture_reads_environment_from_ach_server():
    cfg = _parse(_wire("pr-review-runtime.json"))
    assert cfg.capability.server == "ach"
    assert cfg.identity_environment == cfg.capability.ach.environment
    assert cfg.model.model_dump() == cfg.capability.ach.model.model_dump(exclude={"limits"})


@pytest.mark.parametrize("server,present", [("standalone", "ach"), ("ach", "standalone")])
def test_server_requires_its_block_and_forbids_the_other(server, present):
    wire = _wire("standalone-runtime.json" if server == "standalone" else "pr-review-runtime.json")
    other = _wire("pr-review-runtime.json" if server == "standalone" else "standalone-runtime.json")
    wire["capability"][present] = other["capability"][present]
    with pytest.raises(ConfigError, match="capability"):
        _parse(wire)


@pytest.mark.parametrize("name", ["Host", "x-ach-key", "X-ACH-Agent", "traceparent", "langfuse_session", "Connection"])
def test_reserved_header_names_are_rejected(name):
    wire = _wire("standalone-runtime.json")
    wire["capability"]["standalone"]["model"]["headers"] = {name: {"env": "ACH_AGENT_MODEL_H0"}}
    with pytest.raises(ConfigError, match="reserved"):
        _parse(wire)


def test_duplicate_header_names_differing_in_case_are_rejected():
    wire = _wire("standalone-runtime.json")
    wire["capability"]["standalone"]["mcpServers"][0]["headers"] = {
        "X-API-KEY": {"env": "ACH_AGENT_MCP_SERPER_H0"}, "x-api-key": {"env": "ACH_AGENT_MCP_SERPER_H1"}}
    with pytest.raises(ConfigError, match="duplicate"):
        _parse(wire)


def test_standalone_rejects_ach_memory_auth():
    wire = _wire("standalone-runtime.json")
    wire["memory"] = {"type": "ach-memory", "achMemory": {"mcpServerId": "serper", "auth": {"type": "ach"}}}
    with pytest.raises(ConfigError, match="auth.type"):
        _parse(wire)


def test_standalone_memory_server_must_be_a_standalone_mcp_server():
    wire = _wire("standalone-runtime.json")
    wire["memory"] = {"type": "ach-memory", "achMemory": {"mcpServerId": "nope"}}
    with pytest.raises(ConfigError, match="mcpServerId"):
        _parse(wire)


def test_standalone_accepts_skill_exclusions():
    wire = _wire("standalone-runtime.json")
    wire["capability"]["filter"] = {"exclude": {"skills": ["x"], "tools": [], "mcpServers": []}}
    assert _parse(wire).capability.filter.exclude.skills == ["x"]


def test_public_projection_never_carries_upstreams_or_headers():
    cfg = _parse(_wire("standalone-runtime.json"))
    dumped = json.dumps(public_config(cfg).model_dump(by_alias=True, mode="json"))
    assert "litellm.example.com" not in dumped
    assert "mcp.serper.dev" not in dumped
    assert "ACH_AGENT_" not in dumped
    assert "baseUrl" not in dumped


@pytest.mark.parametrize("bad", ["litellm", "ftp://litellm.example.com", "https://", ""])
def test_standalone_endpoints_must_be_http_urls_with_a_host(bad):
    model = _wire("standalone-runtime.json")
    model["capability"]["standalone"]["model"]["baseUrl"] = bad
    with pytest.raises(ConfigError, match="baseUrl"):
        _parse(model)
    server = _wire("standalone-runtime.json")
    server["capability"]["standalone"]["mcpServers"][0]["url"] = bad
    with pytest.raises(ConfigError, match="url"):
        _parse(server)


def _exchange_wire() -> dict:
    wire = _wire("pr-review-runtime.json")
    ach = wire["capability"]["ach"]
    ach["key"] = {"exchange": {"identity": "ai.run@example.com", "environment": ach["environment"],
                               "tokenPath": "/var/run/secrets/ach/token"}}
    return wire


def test_ach_key_accepts_an_exchange_block():
    cfg = _parse(_exchange_wire())
    exchange = cfg.capability.ach.key.exchange
    assert (exchange.identity, exchange.environment, exchange.token_path) == (
        "ai.run@example.com", "engineering-prod", "/var/run/secrets/ach/token")


@pytest.mark.parametrize("mutate,match", [
    (lambda ach: ach.update(baseUrl="http://ach.ackstorm.ai"), "https"),
    (lambda ach: ach["key"]["exchange"].update(environment="other"), "environment"),
    (lambda ach: ach["key"]["exchange"].update(tokenPath="relative/token"), "pattern"),
    (lambda ach: ach["key"].update(env="ACH_SECRET_IDENTITY"), "Extra inputs"),
])
def test_exchange_key_rules(mutate, match):
    wire = _exchange_wire()
    mutate(wire["capability"]["ach"])
    with pytest.raises(ConfigError, match=match):
        _parse(wire)
