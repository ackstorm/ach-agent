# SPDX-License-Identifier: Apache-2.0
"""RuntimeConfig / parse_config — contract docs/schemas/ach-workspace-contract-v1.md.

Covers the surface required by
.superpowers/sdd/2026-09-30-workspace-runtime/task-2-runtime-dispatch.md: the complete
representative PR fixture accepted; maxSteps missing/0/negative rejected; reserved engine env
and SecretRef-shaped values rejected; invalid keys/duplicates/destination/shared-handoff
concurrency rejected; strict unknown fields; explicit false/empty/maps surviving roundtrip;
wrong supplied hash failing; parse->roundtrip preserving canonical bytes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ach_runtime.config.canonical import canonical_config_bytes, compute_config_version
from ach_runtime.config.schema import ChannelConfig, ConfigError, QueueBlock, RuntimeConfig, parse_config


def _resign(wire: dict[str, Any]) -> dict[str, Any]:
    """Recompute configVersion after a test mutates the wire, so parse_config reaches the
    real field validator under test instead of failing earlier on a stale hash."""
    wire["configVersion"] = compute_config_version(wire)
    return wire


# ---------------------------------------------------------------------------
# The complete representative PR fixture
# ---------------------------------------------------------------------------


def test_pr_review_fixture_is_accepted(pr_review_wire: dict[str, Any]) -> None:
    cfg = parse_config(pr_review_wire)
    assert cfg.schema_version == "workspace-v3"
    assert cfg.agent.name == "gitlab-reviewer"
    assert cfg.limits.max_steps == 30
    assert cfg.channels[0].hooks.run_start.control.files == "handoff"
    assert set(cfg.control_env.secret_env) == {"GITLAB_TOKEN"}


def test_pr_review_fixture_configVersion_is_computed_not_arbitrary(
    pr_review_wire: dict[str, Any],
) -> None:
    supplied = pr_review_wire["configVersion"]
    assert supplied != "0" * 64
    assert supplied == compute_config_version(pr_review_wire)


def test_wrong_supplied_hash_fails(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["configVersion"] = "0" * 64
    with pytest.raises(ConfigError, match="configVersion mismatch"):
        parse_config(pr_review_wire)


def test_malformed_supplied_hash_fails(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["configVersion"] = "not-hex"
    with pytest.raises(ConfigError, match="64 lowercase hex"):
        parse_config(pr_review_wire)


def test_parse_roundtrip_preserves_canonical_bytes(pr_review_wire: dict[str, Any]) -> None:
    cfg = parse_config(pr_review_wire)
    dumped = cfg.model_dump(mode="json", by_alias=True, exclude_unset=True)
    dumped["configVersion"] = pr_review_wire["configVersion"]
    assert canonical_config_bytes(dumped) == canonical_config_bytes(pr_review_wire)


def test_explicit_false_empty_maps_survive_roundtrip(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["capability"]["ach"]["model"]["thinking"]["enabled"] = False
    pr_review_wire["capability"]["filter"]["exclude"]["tools"] = []
    pr_review_wire["engine"]["env"] = {}
    _resign(pr_review_wire)
    cfg = parse_config(pr_review_wire)
    dumped = cfg.model_dump(mode="json", by_alias=True, exclude_unset=True)
    assert dumped["capability"]["ach"]["model"]["thinking"]["enabled"] is False
    assert dumped["capability"]["filter"]["exclude"]["tools"] == []
    assert dumped["engine"]["env"] == {}


# ---------------------------------------------------------------------------
# maxSteps / deadline — mandatory positive
# ---------------------------------------------------------------------------


def test_maxSteps_missing_rejected(pr_review_wire: dict[str, Any]) -> None:
    del pr_review_wire["limits"]["maxSteps"]
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


@pytest.mark.parametrize("bad", [0, -1, -30])
def test_maxSteps_non_positive_rejected(pr_review_wire: dict[str, Any], bad: int) -> None:
    pr_review_wire["limits"]["maxSteps"] = bad
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


@pytest.mark.parametrize("bad", [0, -1])
def test_maxInvocationSeconds_deadline_non_positive_rejected(
    pr_review_wire: dict[str, Any], bad: int
) -> None:
    pr_review_wire["limits"]["maxInvocationSeconds"] = bad
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_maxInvocationSeconds_missing_rejected(pr_review_wire: dict[str, Any]) -> None:
    del pr_review_wire["limits"]["maxInvocationSeconds"]
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


# ---------------------------------------------------------------------------
# Strict nested validation: RuntimeConfig.model_config(strict=True) does NOT propagate to
# independently-configured nested models (LimitsBlock, WorkspaceBlock, ...) on its own —
# parse_config must pass strict=True at call time, or `maxSteps: true` / a numeric string
# would silently coerce instead of hard-failing.
# ---------------------------------------------------------------------------


def test_maxSteps_bool_rejected_not_coerced_to_int(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["limits"]["maxSteps"] = True
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_idleTimeoutSeconds_numeric_string_rejected_not_coerced(
    pr_review_wire: dict[str, Any],
) -> None:
    pr_review_wire["workspace"]["idleTimeoutSeconds"] = "300"
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)



@pytest.mark.parametrize(("workspace", "session", "ok"), [
    (0, 0, True), (-1, 300, True), (-2, 300, False), (600, -1, False),
])
def test_idle_timeouts_accept_zero_and_workspace_minus_one(
    pr_review_wire: dict[str, Any], workspace: int, session: int, ok: bool,
) -> None:
    pr_review_wire["workspace"]["idleTimeoutSeconds"] = workspace
    pr_review_wire["workspace"]["session"]["idleTimeoutSeconds"] = session
    _resign(pr_review_wire)
    if ok:
        parse_config(pr_review_wire)
    else:
        with pytest.raises(ConfigError):
            parse_config(pr_review_wire)


def test_session_idle_timeout_defaults_by_channel_type_unless_configured(
    pr_review_wire: dict[str, Any],
) -> None:
    from ach_runtime.config.schema import session_idle_timeout

    del pr_review_wire["workspace"]["session"]["idleTimeoutSeconds"]
    _resign(pr_review_wire)
    workspace = parse_config(pr_review_wire).workspace
    assert [session_idle_timeout(workspace, t) for t in ("cron", "webhook-script", "a2a", "webhook", None)] == [
        0, 0, 60, 60, 60,
    ]
    pr_review_wire["workspace"]["session"]["idleTimeoutSeconds"] = 900
    _resign(pr_review_wire)
    workspace = parse_config(pr_review_wire).workspace
    assert session_idle_timeout(workspace, "cron") == 900

def test_runtime_config_model_validate_without_strict_kwarg_would_coerce(
    pr_review_wire: dict[str, Any],
) -> None:
    """Documents the footgun parse_config's call-time strict=True avoids: a bare
    RuntimeConfig.model_validate(raw) (no strict kwarg) silently coerces bool -> int in a
    nested model, because RuntimeConfig's own strict=True config does not propagate."""
    pr_review_wire["limits"]["maxSteps"] = True
    cfg = RuntimeConfig.model_validate(pr_review_wire)
    assert cfg.limits.max_steps == 1

    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate(pr_review_wire, strict=True)


# ---------------------------------------------------------------------------
# Reserved engine env / SecretRef-shaped values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "ACH_TOKEN",
        "HOME",
        "XDG_CONFIG_HOME",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_SERVER_PASSWORD",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
        "OPENCODE_DISABLE_MODELS_FETCH",
        "OPENCODE_MODELS_URL",
        "OPENCODE_BIN",
    ],
)
def test_reserved_engine_env_name_rejected(pr_review_wire: dict[str, Any], name: str) -> None:
    pr_review_wire["engine"]["env"][name] = "x"
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_opencode_enable_exa_is_allowed(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["engine"]["env"]["OPENCODE_ENABLE_EXA"] = "true"
    _resign(pr_review_wire)
    parse_config(pr_review_wire)  # must not raise


def test_malformed_engine_env_name_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["engine"]["env"]["BAD-NAME"] = "x"
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_non_string_engine_env_value_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["engine"]["env"]["SELECTED_NAME"] = 7
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


@pytest.mark.parametrize(
    "name",
    [
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AZURE_CLIENT_ID",
        "AZURE_TENANT_ID",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GCE_METADATA_HOST",
        "SSL_CERT_FILE",
        "NODE_OPTIONS",
        "LD_PRELOAD",
        "HTTPS_PROXY",
    ],
)
def test_explicitly_selected_engine_env_names_are_accepted(
    pr_review_wire: dict[str, Any], name: str
) -> None:
    pr_review_wire["engine"]["env"][name] = "public-fixture-value"
    _resign(pr_review_wire)
    parse_config(pr_review_wire)  # must not raise


def test_secretref_shaped_engine_env_value_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["engine"]["env"]["SOME_VAR"] = {"env": "ACH_SECRET_SOMETHING"}
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


# ---------------------------------------------------------------------------
# Invalid keys / duplicates / destination / shared handoff concurrency
# ---------------------------------------------------------------------------


def test_strict_unknown_top_level_field_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["unexpectedField"] = "x"
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_strict_unknown_nested_field_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["limits"]["unexpectedField"] = 1
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_shared_handoff_with_concurrency_above_one_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["workspace"]["maxConcurrentSessions"] = 2
    _resign(pr_review_wire)
    with pytest.raises(ConfigError, match="maxConcurrentSessions must be 1"):
        parse_config(pr_review_wire)


def test_handoff_with_maxConcurrentSessions_one_is_accepted(pr_review_wire: dict[str, Any]) -> None:
    assert pr_review_wire["workspace"]["maxConcurrentSessions"] == 1
    parse_config(pr_review_wire)  # must not raise


def _run_start(wire: dict[str, Any]) -> dict[str, Any]:
    return wire["channels"][0]["hooks"]["runStart"]


def test_run_start_defaults(pr_review_wire: dict[str, Any]) -> None:
    _run_start(pr_review_wire)["sandbox"] = {"script": "true"}
    run_start = parse_config(_resign(pr_review_wire)).channels[0].hooks.run_start
    control, sandbox = run_start.control, run_start.sandbox
    assert (control.timeout_seconds, control.stdin, control.on, control.files) == (
        300, "none", {"0": "continue"}, "handoff")
    assert (sandbox.timeout_seconds, sandbox.stdin, sandbox.stdout, sandbox.on) == (
        120, "none", "log", {"0": "continue"})


@pytest.mark.parametrize("code", ["0", "1", "9", "78", "99", "100", "199", "249", "255"])
def test_run_start_on_accepts_canonical_exit_codes(pr_review_wire: dict[str, Any], code: str) -> None:
    _run_start(pr_review_wire)["control"]["on"] = {code: "answer"}
    assert parse_config(_resign(pr_review_wire)).channels[0].hooks.run_start.control.on == {code: "answer"}


@pytest.mark.parametrize("code", ["00", "01", "256", "300", "-1", " 1", "1.0", ""])
def test_run_start_on_rejects_non_canonical_exit_codes(pr_review_wire: dict[str, Any], code: str) -> None:
    _run_start(pr_review_wire)["control"]["on"] = {code: "continue"}
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


def test_run_start_on_rejects_an_unknown_action(pr_review_wire: dict[str, Any]) -> None:
    _run_start(pr_review_wire)["control"]["on"] = {"0": "retry"}
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


@pytest.mark.parametrize(("place", "key", "value"), [
    ("control", "stdout", "prompt"),   # only the sandbox appends to the prompt
    ("sandbox", "files", "handoff"),   # only control stages handoff files
])
def test_run_start_places_take_only_their_fields(
    pr_review_wire: dict[str, Any], place: str, key: str, value: str
) -> None:
    _run_start(pr_review_wire).setdefault(place, {"script": "true"})[key] = value
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


def test_run_start_timeout_must_fit_the_invocation(pr_review_wire: dict[str, Any]) -> None:
    _run_start(pr_review_wire)["sandbox"] = {"script": "true", "timeoutSeconds": 901}
    with pytest.raises(ConfigError, match="exceeds limits.maxInvocationSeconds"):
        parse_config(_resign(pr_review_wire))


def test_run_start_without_handoff_files_allows_concurrent_sessions(pr_review_wire: dict[str, Any]) -> None:
    del _run_start(pr_review_wire)["control"]["files"]
    pr_review_wire["workspace"]["maxConcurrentSessions"] = 2
    parse_config(_resign(pr_review_wire))  # must not raise


def test_channel_handoff_is_no_longer_accepted(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["handoff"] = {"script": "true", "destination": "handoff"}
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


def test_hooks_forbidden_on_webhook_script(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0].update(
        type="webhook-script", prompt=None,
        script={"script": "x", "env": {}, "secretEnv": {}, "timeoutSeconds": 10})
    with pytest.raises(ConfigError, match="webhook-script forbids 'hooks'"):
        parse_config(_resign(pr_review_wire))


def test_control_env_secret_clashing_with_env_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["controlEnv"]["secretEnv"]["GITLAB_REPO_BASEURL"] = {"env": "ACH_SECRET_CLASH"}
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


@pytest.mark.parametrize("name", ["ACH_SESSION_KEY", "ACH_INVOCATION_ID", "ACH_EVENT_FOO", "HOME"])
def test_control_env_reserved_name_rejected(pr_review_wire: dict[str, Any], name: str) -> None:
    pr_review_wire["controlEnv"]["env"][name] = "x"
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


# ---------------------------------------------------------------------------
# Routing — optional, independent overrides (contract §2)
# ---------------------------------------------------------------------------


def test_routing_absent_is_accepted(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["routing"] = None
    _resign(pr_review_wire)
    parse_config(pr_review_wire)  # must not raise


def test_routing_partial_override_keeps_other_default(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["routing"] = {"workspaceKey": "{{ event.gitlab.projectId }}"}
    _resign(pr_review_wire)
    cfg = parse_config(pr_review_wire)
    routing = cfg.channels[0].routing
    assert routing is not None
    assert routing.workspace_key == "{{ event.gitlab.projectId }}"
    assert routing.session_key is None


def test_routing_empty_string_override_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["routing"] = {"sessionKey": ""}
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_routing_whitespace_only_override_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["routing"] = {"sessionKey": "   "}
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_rate_limit_parsed(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["rateLimit"] = {
        "maxPerHour": 100,
        "perKey": [{"key": "{{ payload.ticket_id }}", "maxPerHour": 3}],
    }
    _resign(pr_review_wire)
    limit = parse_config(pr_review_wire).channels[0].rate_limit
    assert limit is not None and limit.max_per_hour == 100
    assert [(k.key, k.max_per_hour) for k in limit.per_key] == [("{{ payload.ticket_id }}", 3)]


def test_rate_limit_forbidden_on_webhook_script(pr_review_wire: dict[str, Any]) -> None:
    channel = pr_review_wire["channels"][0]
    channel.pop("hooks")
    channel.update(type="webhook-script", prompt=None, rateLimit={"maxPerHour": 5},
                   script={"script": "x", "env": {}, "secretEnv": {}, "timeoutSeconds": 10})
    _resign(pr_review_wire)
    with pytest.raises(ConfigError, match="webhook-script forbids 'rateLimit'"):
        parse_config(pr_review_wire)


def test_retry_lost_runs_defaults_to_true(pr_review_wire: dict[str, Any]) -> None:
    config = parse_config(pr_review_wire)
    assert config.channels[0].retry_lost_runs is None
    assert config.channels[0].retries_lost_runs is True


def test_retry_lost_runs_false_is_kept(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["retryLostRuns"] = False
    _resign(pr_review_wire)
    assert parse_config(pr_review_wire).channels[0].retries_lost_runs is False


def test_retry_lost_runs_forbidden_on_webhook_script(pr_review_wire: dict[str, Any]) -> None:
    channel = pr_review_wire["channels"][0]
    channel.pop("hooks")
    channel.update(type="webhook-script", prompt=None, retryLostRuns=True,
                   script={"script": "x", "env": {}, "secretEnv": {}, "timeoutSeconds": 10})
    _resign(pr_review_wire)
    with pytest.raises(ConfigError, match="webhook-script forbids 'retryLostRuns'"):
        parse_config(pr_review_wire)


@pytest.mark.parametrize("rate_limit", [
    {"maxPerHour": 0},
    {"perKey": [{"key": "{{ payload.x }}", "maxPerHour": 0}]},
    {"perKey": [{"key": "  ", "maxPerHour": 1}]},
    {"perKey": [{"maxPerHour": 1}]},
])
def test_rate_limit_invalid_rejected(pr_review_wire: dict[str, Any], rate_limit: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["rateLimit"] = rate_limit
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_routing_empty_object_is_accepted(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["routing"] = {}
    _resign(pr_review_wire)
    cfg = parse_config(pr_review_wire)
    routing = cfg.channels[0].routing
    assert routing is not None
    assert routing.workspace_key is None
    assert routing.session_key is None


@pytest.mark.parametrize("key", ["workspaceKey", "sessionKey"])
def test_routing_each_one_sided_override_accepted(pr_review_wire: dict[str, Any], key: str) -> None:
    pr_review_wire["channels"][0]["routing"] = {key: "{{ event.gitlab.projectId }}"}
    _resign(pr_review_wire)
    parse_config(pr_review_wire)  # must not raise


@pytest.mark.parametrize("key", ["workspaceKey", "sessionKey"])
def test_routing_explicit_null_override_rejected(pr_review_wire: dict[str, Any], key: str) -> None:
    """review I7: a KEY PRESENT with value null is not the same as an omitted key — the
    contract requires every present override to be a non-empty template string."""
    pr_review_wire["channels"][0]["routing"] = {key: None}
    _resign(pr_review_wire)
    with pytest.raises(ConfigError, match="present but null"):
        parse_config(pr_review_wire)


def test_routing_both_overrides_explicit_null_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["channels"][0]["routing"] = {"workspaceKey": None, "sessionKey": None}
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


# ---------------------------------------------------------------------------
# agent.uid canonical form
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_uid",
    ["3FA0B3B2-9C7A-4E1D-8A2F-6D1C0E9B4A77", "not-a-uuid", "{3fa0b3b2-9c7a-4e1d-8a2f-6d1c0e9b4a77}"],
)
def test_agent_uid_non_canonical_rejected(pr_review_wire: dict[str, Any], bad_uid: str) -> None:
    pr_review_wire["agent"]["uid"] = bad_uid
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


# ---------------------------------------------------------------------------
# QueueBlock — Started is the only ACK semantic (contract §3); no legacy ackMode selector
# ---------------------------------------------------------------------------


def test_queue_block_has_no_ack_mode_field() -> None:
    assert "ack_mode" not in QueueBlock.model_fields
    with pytest.raises(ValidationError):
        QueueBlock.model_validate({"type": "redis", "key": "k", "ackMode": "onComplete"})


def test_queue_block_accepts_minimal_shape() -> None:
    QueueBlock.model_validate({"type": "redis", "key": "k"})


# ---------------------------------------------------------------------------
# Infrastructure invariants (review I5): distinct SAs, endpoints with a host, version-tagged
# nonempty image, positive bounded storage, typed/valid scheduling.
# ---------------------------------------------------------------------------


def test_workspace_v1_is_rejected_naming_contract_v3(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["schemaVersion"] = "workspace-v1"
    _resign(pr_review_wire)
    with pytest.raises(ConfigError) as exc:
        parse_config(pr_review_wire)
    assert "workspace-v1" in str(exc.value)
    assert "ach-runtime-contract-v3" in str(exc.value)


@pytest.mark.parametrize("key", ["control", "execution"])
def test_infrastructure_control_and_execution_are_rejected(
    pr_review_wire: dict[str, Any], key: str
) -> None:
    pr_review_wire["infrastructure"][key] = {"serviceAccount": "x"}
    _resign(pr_review_wire)
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_infrastructure_facade_endpoint_only(pr_review_wire: dict[str, Any]) -> None:
    cfg = parse_config(pr_review_wire)
    assert set(pr_review_wire["infrastructure"]) == {"facadeEndpoint"}
    assert cfg.infrastructure.facade_endpoint == pr_review_wire["infrastructure"]["facadeEndpoint"]


def test_absent_infrastructure_block_parses(pr_review_wire: dict[str, Any]) -> None:
    del pr_review_wire["infrastructure"]
    _resign(pr_review_wire)
    assert parse_config(pr_review_wire).infrastructure.facade_endpoint is None


@pytest.mark.parametrize("bad", ["ach-control.ach.svc:8081", "ftp://ach-control.ach.svc:8081", "https://"])
def test_facade_endpoint_without_http_s_scheme_or_host_rejected(
    pr_review_wire: dict[str, Any], bad: str
) -> None:
    pr_review_wire["infrastructure"]["facadeEndpoint"] = bad
    _resign(pr_review_wire)
    with pytest.raises(ConfigError, match="http"):
        parse_config(pr_review_wire)


def test_http_and_https_facade_endpoints_both_accepted(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["infrastructure"]["facadeEndpoint"] = "https://host.example:8081/facades"
    _resign(pr_review_wire)
    parse_config(pr_review_wire)  # must not raise


def test_agent_namespace_stays_opaque(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["agent"]["namespace"] = "Not_DNS 1123!"
    _resign(pr_review_wire)
    assert parse_config(pr_review_wire).agent.namespace == "Not_DNS 1123!"


# ---------------------------------------------------------------------------
# M1: parse_config raises ConfigError for every rejection on this boundary, not a mix of
# ConfigError and CanonicalizationError.
# ---------------------------------------------------------------------------


def test_ingress_unicode_failure_raises_configerror_not_canonicalizationerror(
    pr_review_wire: dict[str, Any],
) -> None:
    # Ingress validation runs before the configVersion check, so an unrecomputed (now stale)
    # hash does not mask this — the lone surrogate must fail first either way.
    pr_review_wire["capability"]["ach"]["model"]["params"]["bad"] = "\ud800"  # lone surrogate
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_ingress_numeric_failure_raises_configerror_not_canonicalizationerror(
    pr_review_wire: dict[str, Any],
) -> None:
    pr_review_wire["capability"]["ach"]["model"]["params"]["bad"] = float("nan")
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


def test_surrogate_object_key_raises_configerror_not_unicodeencodeerror(
    pr_review_wire: dict[str, Any],
) -> None:
    # validate_json_value only checks keys are str, so a lone surrogate key reaches the
    # canonicalization dumps boundary (I2), not the earlier ingress check (I1's sibling).
    pr_review_wire["capability"]["ach"]["model"]["params"]["\ud800"] = 1
    with pytest.raises(ConfigError):
        parse_config(pr_review_wire)


# ---------------------------------------------------------------------------
# load_config_json(bytes) -> dict, parse_config(dict) -> RuntimeConfig, end to end
# ---------------------------------------------------------------------------


def test_load_config_json_then_parse_config_end_to_end(pr_review_wire: dict[str, Any]) -> None:
    import json

    raw = json.dumps(pr_review_wire).encode("utf-8")
    from ach_runtime.config.canonical import load_config_json

    decoded = load_config_json(raw)
    cfg = parse_config(decoded)
    assert isinstance(cfg, RuntimeConfig)


# ---------------------------------------------------------------------------
# review I6: the fixture's prompt must be the COMPLETE authoring example, not a shortened
# demonstration — asserted against the actual YAML source, not eyeballed.
# ---------------------------------------------------------------------------


def test_fixture_system_prompt_matches_yaml_source_exactly(pr_review_wire: dict[str, Any]) -> None:
    import yaml

    examples_path = Path(__file__).parent.parent.parent / "examples" / "gitlab-pr.yaml"
    with examples_path.open(encoding="utf-8") as f:
        source = yaml.safe_load(f)
    source_text = source["spec"]["prompt"]["system"]["text"]
    fixture_text = pr_review_wire["prompt"]["system"]["text"]
    assert fixture_text == source_text
    # A regression that silently truncated the fixture again would still pass an `==` check
    # against an equally-truncated future edit of the YAML; pin a length floor from the
    # actual paragraph content so a short fixture fails loudly either way.
    assert len(fixture_text) > 900
    for must_contain in (
        "./handoff/repo",
        "untrusted input",
        "Do not modify tracked source, commit, push, approve or merge",
        "create_artifact",
        "Confidence (0–5)",
    ):
        assert must_contain in fixture_text


# ---------------------------------------------------------------------------
# Lifecycle hooks: workspaceStart / workspaceStop
# ---------------------------------------------------------------------------


def test_workspace_hooks_are_accepted(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["hooks"]["workspaceStart"] = {"sandbox": {"script": "true"}}
    pr_review_wire["hooks"]["workspaceStop"] = {"sandbox": {"script": "true", "timeoutSeconds": 5}}
    cfg = parse_config(_resign(pr_review_wire))
    assert cfg.hooks.workspace_start is not None
    assert cfg.hooks.workspace_start.sandbox.timeout_seconds == 120
    assert cfg.hooks.workspace_stop is not None
    assert cfg.hooks.workspace_stop.sandbox.timeout_seconds == 5


def test_workspace_hooks_default_to_none(pr_review_wire: dict[str, Any]) -> None:
    cfg = parse_config(pr_review_wire)
    assert cfg.hooks.workspace_start is None
    assert cfg.hooks.workspace_stop is None


def test_unknown_hook_name_rejected(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["hooks"]["preStart"] = {"sandbox": {"script": "true"}}
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


@pytest.mark.parametrize("hook", [
    {"script": "true"},                       # the 0.8.17 flat shape
    {"control": {"script": "true"}},          # lifecycle moments take only `sandbox`
])
def test_lifecycle_hook_takes_only_the_sandbox_place(pr_review_wire: dict[str, Any], hook: dict) -> None:
    pr_review_wire["hooks"]["sessionStart"] = hook
    with pytest.raises(ConfigError):
        parse_config(_resign(pr_review_wire))


def test_engine_deny_tools_defaults_to_empty_and_accepts_names(
    pr_review_wire: dict[str, Any],
) -> None:
    assert RuntimeConfig.model_validate(pr_review_wire).engine.deny_tools == []
    pr_review_wire["engine"]["denyTools"] = ["question", "execute"]
    assert RuntimeConfig.model_validate(pr_review_wire).engine.deny_tools == ["question", "execute"]


@pytest.mark.parametrize("deny", [["web.fetch"], [""], ["question", "question"]])
def test_engine_deny_tools_rejects_dotted_empty_or_duplicate_names(
    pr_review_wire: dict[str, Any], deny: list[str]
) -> None:
    pr_review_wire["engine"]["denyTools"] = deny
    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate(pr_review_wire)


def test_workspace_ready_timeout_defaults_to_30_and_must_be_positive(pr_review_wire: dict[str, Any]) -> None:
    assert parse_config(pr_review_wire).workspace.ready_timeout_seconds == 30
    pr_review_wire["workspace"]["readyTimeoutSeconds"] = 90
    assert parse_config(_resign(pr_review_wire)).workspace.ready_timeout_seconds == 90
    pr_review_wire["workspace"]["readyTimeoutSeconds"] = 0
    with pytest.raises((ValidationError, ConfigError)):
        parse_config(_resign(pr_review_wire))


# ---------------------------------------------------------------------------
# workspace.persistence: one type for the Workspace and its sessions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("persistence", "session_days", "match"),
    [
        ({"type": "volume"}, None, "required unless type is none"),
        ({"type": "volume", "retentionDays": 7, "volume": {"size": "1Gi"}}, None, "Extra inputs are not permitted"),
        ({"type": "none", "retentionDays": 7}, None, "required unless type is none"),
        ({"type": "s3"}, None, "required unless type is none"),
        ({"enabled": True, "retentionDays": 7}, None, "Extra inputs are not permitted"),
        ({"type": "s3", "retentionDays": 7}, 30, "must not exceed"),
    ],
)
def test_persistence_rules_reject(
    pr_review_wire: dict[str, Any], persistence: dict[str, Any], session_days: int | None, match: str
) -> None:
    pr_review_wire["workspace"]["persistence"] = persistence
    if session_days is not None:
        pr_review_wire["workspace"]["session"]["retentionDays"] = session_days
    with pytest.raises(ConfigError, match=match):
        parse_config(_resign(pr_review_wire))


def test_session_retention_defaults_to_persistence_retention(pr_review_wire: dict[str, Any]) -> None:
    cfg = parse_config(_resign(pr_review_wire))
    assert cfg.workspace.persistence.type == "s3"
    assert cfg.workspace.session_retention_days == 90
    pr_review_wire["workspace"]["session"]["retentionDays"] = 7
    assert parse_config(_resign(pr_review_wire)).workspace.session_retention_days == 7


def test_persistence_volume_parses(pr_review_wire: dict[str, Any]) -> None:
    pr_review_wire["workspace"]["persistence"] = {"type": "volume", "retentionDays": 30}
    pr_review_wire["workspace"]["session"]["retentionDays"] = 7
    cfg = parse_config(_resign(pr_review_wire))
    assert cfg.workspace.persistence.type == "volume"
    assert cfg.workspace.session_retention_days == 7


def test_filter_include_tools_must_be_server_qualified() -> None:
    from ach_runtime.config.schema import AchCapabilityFilter

    ok = AchCapabilityFilter.model_validate({"include": {"tools": ["github.get_pull_request"]}})
    assert ok.include.tools == ["github.get_pull_request"]
    assert AchCapabilityFilter().include.tools == []
    for bad in (["get_pull_request"], [".x"], ["github."], ["a.b", "a.b"]):
        with pytest.raises(ValueError, match="include.tools"):
            AchCapabilityFilter.model_validate({"include": {"tools": bad}})


def test_channel_delivery_is_for_webhook_cron_and_queue_only() -> None:
    from ach_runtime.config.schema import ChannelConfig

    base = {"name": "hooks", "type": "webhook", "source": "generic",
            "routing": {"sessionKey": "k"}, "webhook": {"auth": {"type": "none"}}}
    delivery = {"url": "https://hooks.example.com/result", "headers": {"Authorization": {"env": "DELIVERY_TOKEN"}}}
    channel = ChannelConfig.model_validate({**base, "delivery": delivery})
    assert channel.delivery.url == "https://hooks.example.com/result"
    with pytest.raises(ValueError, match="delivery"):
        ChannelConfig.model_validate({"name": "chat", "type": "a2a", "a2a": {"auth": {"env": "A2A_KEY"}},
                                      "delivery": delivery})
    with pytest.raises(ValueError):
        ChannelConfig.model_validate({**base, "delivery": {"url": "ftp://x"}})
    with pytest.raises(ValueError, match="reserved"):
        ChannelConfig.model_validate({**base, "delivery": {"url": "https://x.example", "headers": {"Host": {"value": "y"}}}})


def test_standalone_skill_types_build_their_archive_url() -> None:
    from ach_runtime.config.schema import StandaloneSkill

    def url(**fields) -> str:
        return StandaloneSkill.model_validate({"name": "s", **fields}).archive_url()

    assert url(url="https://a.example/s.tar.gz") == "https://a.example/s.tar.gz"
    assert url(type="gitlab", repo="platform/toolkit") == \
        "https://gitlab.com/api/v4/projects/platform%2Ftoolkit/repository/archive.tar.gz"
    assert url(type="gitlab", repo="platform/toolkit", ref="v1.4.0", baseUrl="https://gl.example.com/") == \
        "https://gl.example.com/api/v4/projects/platform%2Ftoolkit/repository/archive.tar.gz?sha=v1.4.0"
    assert url(type="github", repo="acme/skills") == "https://api.github.com/repos/acme/skills/tarball"
    assert url(type="github", repo="acme/skills", ref="main", baseUrl="https://ghe.example.com/api/v3") == \
        "https://ghe.example.com/api/v3/repos/acme/skills/tarball/main"
    assert url(type="bitbucket", repo="ws/skills", ref="v2") == "https://bitbucket.org/ws/skills/get/v2.tar.gz"
    assert url(type="bitbucket", repo="ws/skills") == "https://bitbucket.org/ws/skills/get/HEAD.tar.gz"

    for bad in ({"type": "gitlab"}, {"type": "url", "repo": "a/b"}, {"url": "https://a.example", "ref": "x"},
                {"type": "gitlab", "repo": "a/b", "url": "https://a.example"},
                {"type": "bitbucket", "repo": "a/b", "baseUrl": "https://bb.example"}):
        with pytest.raises(ValueError):
            StandaloneSkill.model_validate({"name": "s", **bad})


def _openai_channel(**extra):
    return {"name": "chat", "type": "openai", "openai": {"auth": {"env": "CHAT_KEY"}}, **extra}


def test_openai_channel_parses() -> None:
    channel = ChannelConfig.model_validate(_openai_channel())
    assert channel.type == "openai"
    assert channel.openai is not None and channel.openai.auth.env == "CHAT_KEY"


@pytest.mark.parametrize("raw, message", [
    ({"name": "chat", "type": "openai"}, "requires an 'openai' block"),
    (_openai_channel(routing={"sessionKey": "{{ payload.x }}"}), "routing.sessionKey"),
    (_openai_channel(delivery={"url": "https://hooks.example.com"}), "forbids 'delivery'"),
    ({"name": "q", "type": "a2a", "a2a": {"auth": {"env": "K"}}, "openai": {"auth": {"env": "K"}}},
     "forbids 'openai' block"),
    (_openai_channel(openai={"auth": {"env": "not-an-env"}}), "not a valid env alias"),
])
def test_openai_channel_rejects(raw, message) -> None:
    with pytest.raises(ValidationError, match=message):
        ChannelConfig.model_validate(raw)


def test_openai_routing_defaults() -> None:
    from ach_runtime.channels.event import Event
    from ach_runtime.channels.routing import route

    channel = ChannelConfig.model_validate(_openai_channel())
    event = Event(event_id="openai:1", channel="chat", type="openai", source="openai",
                  payload={"text": "hi"}, context={"openai": {"conversation": "c1"}})
    routed = route(event, channel)
    assert (routed.workspace_key, routed.session_key) == ("openai:chat", "c1")
