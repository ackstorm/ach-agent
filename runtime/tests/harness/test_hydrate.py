# SPDX-License-Identifier: Apache-2.0
"""harness/hydrate.py — POST /platform/hydrate + GET /v2/model/info (contract §5).

Real httpx request/response plumbing exercised via httpx.MockTransport (header
construction, URL encoding, status handling) rather than mocked internals — only the
TCP socket is stubbed out, per task-7-reuse-handoff.md's "local fixtures" instruction and
task-7-model-metadata-ruling-evidence.md's unresolved live-metadata-availability gap.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import httpx
import pytest

from ach_runtime.facades._proxy import ProcessIdentity
from ach_runtime.harness.hydrate import (
    HydrationInput,
    Hydrator,
    HydrationError,
    fetch_hydration_manifest,
    fetch_model_metadata,
    resolve_model,
)

BASE_URL = "https://ach.example.com"
IDENTITY = ProcessIdentity(agent="classifier", environment="platform")

MANIFEST = {
    "environment": "platform",
    "runtime": {
        "models": [{"id": "gemini.gemini-flash-latest", "endpoint": "https://ach.example.com/v1"}],
        "mcpServers": [
            {"id": "mcp-google-calendar-ro", "endpoint": "https://ach.example.com/mcp/mcp-google-calendar-ro"}
        ],
        "a2aAgents": [],
    },
    "context": {
        "prompts": [],
        "artifacts": [],
        "skills": [
            {
                "name": "frontend-design@anthropics-skills",
                "id": "frontend-design@anthropics-skills",
                "downloadUrl": "https://ach.example.com/content/skill/frontend-design@anthropics-skills",
            }
        ],
    },
}

PRICED_MODEL_INFO = {
    "max_input_tokens": 200000,
    "max_output_tokens": 8192,
    "supports_vision": True,
    "supports_pdf_input": True,
    "supports_audio_input": False,
    "supports_video_input": False,
    "mode": "chat",
    "supports_function_calling": True,
    "supports_reasoning": False,
    "input_cost_per_token": 1e-6,
    "output_cost_per_token": 2e-6,
    "cache_read_input_token_cost": 1e-7,
}


def _transport(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _hydrate_handler(
    *, manifest: dict[str, Any] = MANIFEST, status: int = 200
) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/platform/hydrate"
        return httpx.Response(status, json=manifest)

    return handler


# --- fetch_hydration_manifest -------------------------------------------------


async def test_fetch_hydration_manifest_sends_identity_and_ek_never_authorization() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        seen["body"] = request.read()
        return httpx.Response(200, json=MANIFEST)

    client = httpx.AsyncClient(transport=_transport(handler))
    manifest = await fetch_hydration_manifest(
        BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
    )
    await client.aclose()

    assert manifest.environment == "platform"
    assert [m.id for m in manifest.runtime.models] == ["gemini.gemini-flash-latest"]
    import json as _json

    assert _json.loads(seen["body"]) == {"environment": "platform"}
    headers = seen["headers"]
    assert headers["x-ach-key"] == "ek-abc"
    assert headers["x-ach-agent"] == "classifier"
    assert headers["x-ach-environment"] == "platform"
    assert not any("authorization" == k.lower() for k in headers)


async def test_fetch_hydration_manifest_preserves_model_endpoint_and_skills() -> None:
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler()))
    manifest = await fetch_hydration_manifest(
        BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
    )
    await client.aclose()

    assert manifest.runtime.models[0].endpoint == "https://ach.example.com/v1"
    assert manifest.runtime.mcp_servers[0].id == "mcp-google-calendar-ro"
    assert manifest.context.skills[0].download_url.endswith("/skill/frontend-design@anthropics-skills")


async def test_fetch_hydration_manifest_rejects_environment_mismatch() -> None:
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler()))
    with pytest.raises(HydrationError, match="environment mismatch"):
        await fetch_hydration_manifest(
            BASE_URL, "ek-abc", "requested-other", identity=IDENTITY, client=client
        )
    await client.aclose()


async def test_fetch_hydration_manifest_accepts_unset_environment() -> None:
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler()))
    manifest = await fetch_hydration_manifest(
        BASE_URL, "ek-abc", "", identity=IDENTITY, client=client
    )
    await client.aclose()

    assert manifest.environment == "platform"


async def test_fetch_hydration_manifest_fails_closed_on_missing_environment_field() -> None:
    bad = {key: value for key, value in MANIFEST.items() if key != "environment"}
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler(manifest=bad)))
    with pytest.raises(HydrationError):
        await fetch_hydration_manifest(
            BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
        )
    await client.aclose()


async def test_fetch_hydration_manifest_fails_closed_on_invalid_shape() -> None:
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler(manifest={"environment": "platform", "runtime": "not-an-object"})))
    with pytest.raises(HydrationError):
        await fetch_hydration_manifest(
            BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
        )
    await client.aclose()


async def test_fetch_hydration_manifest_fails_closed_on_http_error() -> None:
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler(status=500)))
    with pytest.raises(HydrationError):
        await fetch_hydration_manifest(
            BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
        )
    await client.aclose()


async def test_fetch_hydration_manifest_fails_closed_on_malformed_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not-json", headers={"content-type": "application/json"})

    client = httpx.AsyncClient(transport=_transport(handler))
    with pytest.raises(HydrationError):
        await fetch_hydration_manifest(
            BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
        )
    await client.aclose()


# --- resolve_model -------------------------------------------------------------


async def test_resolve_model_returns_entry_when_granted() -> None:
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler()))
    manifest = await fetch_hydration_manifest(
        BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
    )
    await client.aclose()

    entry = resolve_model(manifest, "gemini.gemini-flash-latest")
    assert entry.endpoint == "https://ach.example.com/v1"


async def test_resolve_model_fails_closed_when_not_granted() -> None:
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler()))
    manifest = await fetch_hydration_manifest(
        BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
    )
    await client.aclose()

    with pytest.raises(HydrationError, match="not granted"):
        resolve_model(manifest, "gemini.not-there")


async def test_resolve_model_fails_closed_on_empty_catalog() -> None:
    empty = dict(MANIFEST)
    empty["runtime"] = {"models": [], "mcpServers": [], "a2aAgents": []}
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler(manifest=empty)))
    manifest = await fetch_hydration_manifest(
        BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
    )
    await client.aclose()

    with pytest.raises(HydrationError, match="empty"):
        resolve_model(manifest, "gemini.gemini-flash-latest")


async def test_resolve_model_fails_closed_on_empty_selected_endpoint() -> None:
    """Important3: an empty/absent endpoint on the granted entry must reject before any
    metadata GET, not be returned as a usable catalog entry."""
    manifest_with_blank_endpoint = {
        **MANIFEST,
        "runtime": {
            "models": [{"id": "gemini.gemini-flash-latest", "endpoint": ""}],
            "mcpServers": [],
            "a2aAgents": [],
        },
    }
    client = httpx.AsyncClient(transport=_transport(_hydrate_handler(manifest=manifest_with_blank_endpoint)))
    manifest = await fetch_hydration_manifest(
        BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client
    )
    await client.aclose()

    with pytest.raises(HydrationError, match="empty endpoint"):
        resolve_model(manifest, "gemini.gemini-flash-latest")


# --- fetch_model_metadata -------------------------------------------------------


async def test_fetch_model_metadata_sends_url_encoded_model_and_ek_header_only_after_selection() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/model/info"
        seen["query"] = dict(httpx.QueryParams(request.url.query))
        seen["headers"] = dict(request.headers)
        entry = {"model_name": "weird model/name", "model_info": PRICED_MODEL_INFO}
        return httpx.Response(200, json={"data": [entry]})

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "super-secret-ek", "weird model/name", client=client)
    await client.aclose()

    assert seen["query"] == {"model": "weird model/name"}
    assert seen["headers"]["x-ach-key"] == "super-secret-ek"
    assert not any(k.lower() == "authorization" for k in seen["headers"])
    assert metadata is not None
    assert metadata.context_limit == 200000
    assert metadata.output_limit == 8192
    assert metadata.supports_vision is True
    assert metadata.supports_reasoning is False
    assert metadata.input_cost_per_token == 1e-6


async def test_fetch_model_metadata_omits_unsupplied_flags_as_none_not_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        sparse_info = {"max_input_tokens": 100, "supports_vision": True}
        entry = {"model_name": "gpt-4", "model_info": sparse_info}
        return httpx.Response(200, json={"data": [entry]})

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "ek", "gpt-4", client=client)
    await client.aclose()

    assert metadata is not None
    assert metadata.supports_vision is True
    assert metadata.supports_pdf_input is None
    assert metadata.supports_audio_input is None
    assert metadata.supports_video_input is None
    assert metadata.supports_function_calling is None
    assert metadata.supports_reasoning is None
    assert metadata.output_limit is None


async def test_fetch_model_metadata_none_when_entry_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "ek", "gpt-4", client=client)
    await client.aclose()

    assert metadata is None


async def test_fetch_model_metadata_none_when_cost_field_is_malformed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        bad_info = dict(PRICED_MODEL_INFO)
        bad_info["input_cost_per_token"] = "not-a-number"
        entry = {"model_name": "gpt-4", "model_info": bad_info}
        return httpx.Response(200, json={"data": [entry]})

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "ek", "gpt-4", client=client)
    await client.aclose()

    assert metadata is None


async def test_fetch_model_metadata_none_when_upstream_errors_rather_than_fabricating_defaults() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "ek", "gpt-4", client=client)
    await client.aclose()

    assert metadata is None


async def test_fetch_model_metadata_none_when_response_body_is_malformed_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not-json", headers={"content-type": "application/json"})

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "ek", "gpt-4", client=client)
    await client.aclose()

    assert metadata is None


async def test_fetch_model_metadata_none_when_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "ek", "gpt-4", client=client)
    await client.aclose()

    assert metadata is None


async def test_fetch_model_metadata_none_when_token_limit_is_fractional() -> None:
    """Important4: a fractional token limit is malformed typed metadata — degrade to
    None, never let the underlying ValidationError escape and abort hydration."""
    def handler(request: httpx.Request) -> httpx.Response:
        bad_info = dict(PRICED_MODEL_INFO)
        bad_info["max_input_tokens"] = 1.5
        entry = {"model_name": "gpt-4", "model_info": bad_info}
        return httpx.Response(200, json={"data": [entry]})

    client = httpx.AsyncClient(transport=_transport(handler))
    metadata = await fetch_model_metadata(BASE_URL, "ek", "gpt-4", client=client)
    await client.aclose()

    assert metadata is None


# --- Hydrator.load --------------------------------------------------------------


def _combined_handler() -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/platform/hydrate":
            return httpx.Response(200, json=MANIFEST)
        if request.url.path == "/v2/model/info":
            entry = {"model_name": "gemini.gemini-flash-latest", "model_info": PRICED_MODEL_INFO}
            return httpx.Response(200, json={"data": [entry]})
        raise AssertionError(f"unexpected path {request.url.path}")

    return handler


SOURCE = HydrationInput(
    agent="classifier",
    base_url=BASE_URL,
    environment="platform",
    model="gemini.gemini-flash-latest",
)


async def test_hydrator_load_builds_catalog_with_metadata_and_mcp_and_skills() -> None:
    client = httpx.AsyncClient(transport=_transport(_combined_handler()))
    hydrator = Hydrator(resolve_ek=lambda: "ek-abc", client=client)

    catalog = await hydrator.load(SOURCE)
    await client.aclose()

    assert catalog.environment == "platform"
    assert catalog.model.id == "gemini.gemini-flash-latest"
    assert catalog.model.endpoint == "https://ach.example.com/v1"
    assert catalog.model.metadata is not None
    assert catalog.model.metadata.context_limit == 200000
    assert catalog.mcp_servers[0].id == "mcp-google-calendar-ro"
    assert catalog.skills[0].name == "frontend-design@anthropics-skills"


async def test_hydration_retains_peer_grants() -> None:
    peers = [
        {"id": "reviewer", "endpoint": "https://peer.example/a2a"},
        {"id": "planner", "endpoint": "https://planner.example/rpc"},
    ]
    manifest = {
        **MANIFEST,
        "runtime": {**MANIFEST["runtime"], "a2aAgents": peers},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/platform/hydrate":
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, json={"data": []})

    client = httpx.AsyncClient(transport=_transport(handler))
    catalog = await Hydrator(resolve_ek=lambda: "ek-private", client=client).load(
        SOURCE
    )
    await client.aclose()

    assert [(agent.id, agent.endpoint) for agent in catalog.a2a_agents] == [
        ("reviewer", "https://peer.example/a2a"),
        ("planner", "https://planner.example/rpc"),
    ]


async def test_hydration_without_peer_grants_keeps_empty_tuple() -> None:
    client = httpx.AsyncClient(transport=_transport(_combined_handler()))
    catalog = await Hydrator(resolve_ek=lambda: "ek-private", client=client).load(
        SOURCE
    )
    await client.aclose()
    assert catalog.a2a_agents == ()


async def test_hydrator_load_sends_identity_built_from_config_agent_and_environment() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/platform/hydrate":
            seen["headers"] = dict(request.headers)
            return httpx.Response(200, json=MANIFEST)
        entry = {"model_name": "gemini.gemini-flash-latest", "model_info": PRICED_MODEL_INFO}
        return httpx.Response(200, json={"data": [entry]})

    client = httpx.AsyncClient(transport=_transport(handler))
    hydrator = Hydrator(resolve_ek=lambda: "ek-abc", client=client)

    await hydrator.load(SOURCE)
    await client.aclose()

    assert seen["headers"]["x-ach-agent"] == "classifier"
    assert seen["headers"]["x-ach-environment"] == "platform"


async def test_hydrator_load_fails_closed_when_ek_resolver_cannot_resolve() -> None:
    def failing_resolver() -> str:
        raise HydrationError("ACH credential is unset")

    client = httpx.AsyncClient(transport=_transport(_combined_handler()))
    hydrator = Hydrator(resolve_ek=failing_resolver, client=client)

    with pytest.raises(HydrationError, match="unset"):
        await hydrator.load(SOURCE)
    await client.aclose()


async def test_hydrator_load_fails_closed_when_model_not_granted() -> None:
    source = dataclasses.replace(SOURCE, model="not-granted-model")

    client = httpx.AsyncClient(transport=_transport(_combined_handler()))
    hydrator = Hydrator(resolve_ek=lambda: "ek-abc", client=client)

    with pytest.raises(HydrationError, match="not granted"):
        await hydrator.load(source)
    await client.aclose()


async def test_hydrator_load_fails_closed_when_model_not_granted_performs_zero_metadata_requests() -> None:
    """Important5 evidence: an invalid selection must never reach the metadata GET."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=MANIFEST)

    source = dataclasses.replace(SOURCE, model="not-granted-model")

    client = httpx.AsyncClient(transport=_transport(handler))
    hydrator = Hydrator(resolve_ek=lambda: "ek-abc", client=client)

    with pytest.raises(HydrationError, match="not granted"):
        await hydrator.load(source)
    await client.aclose()

    assert calls == ["/platform/hydrate"]


async def test_hydrator_load_fails_closed_on_empty_selected_endpoint_performs_zero_metadata_requests() -> None:
    """Important3 evidence through the real call path: an unusable (empty) selected
    endpoint must raise HydrationError before any metadata GET is attempted."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/platform/hydrate":
            manifest = {
                **MANIFEST,
                "runtime": {
                    "models": [{"id": "gemini.gemini-flash-latest", "endpoint": ""}],
                    "mcpServers": [],
                    "a2aAgents": [],
                },
            }
            return httpx.Response(200, json=manifest)
        raise AssertionError("metadata must not be fetched for an unusable selected endpoint")

    client = httpx.AsyncClient(transport=_transport(handler))
    hydrator = Hydrator(resolve_ek=lambda: "ek-abc", client=client)

    with pytest.raises(HydrationError, match="empty endpoint"):
        await hydrator.load(SOURCE)
    await client.aclose()

    assert calls == ["/platform/hydrate"]


async def test_hydrator_load_fails_closed_on_omitted_selected_endpoint_performs_zero_metadata_requests() -> None:
    """Important3 evidence: an endpoint field entirely absent from the manifest (not an
    explicit empty string) still defaults to "" (`ModelEntry.endpoint`) and must reject
    before any metadata GET, same as the explicit-empty case above."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/platform/hydrate":
            manifest = {
                **MANIFEST,
                "runtime": {
                    "models": [{"id": "gemini.gemini-flash-latest"}],
                    "mcpServers": [],
                    "a2aAgents": [],
                },
            }
            return httpx.Response(200, json=manifest)
        raise AssertionError("metadata must not be fetched for an omitted selected endpoint")

    client = httpx.AsyncClient(transport=_transport(handler))
    hydrator = Hydrator(resolve_ek=lambda: "ek-abc", client=client)

    with pytest.raises(HydrationError, match="empty endpoint"):
        await hydrator.load(SOURCE)
    await client.aclose()

    assert calls == ["/platform/hydrate"]


async def test_hydrator_load_granted_weird_model_name_posts_before_get_in_order() -> None:
    """Important5 evidence: a granted model id containing spaces/slashes goes through the
    real Hydrator.load call order (POST hydrate, then GET metadata with that id URL-encoded
    as a query param) rather than a synthetic direct fetch_model_metadata call."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/platform/hydrate":
            manifest = {
                **MANIFEST,
                "runtime": {
                    "models": [{"id": "weird model/name", "endpoint": "https://ach.example.com/v1"}],
                    "mcpServers": [],
                    "a2aAgents": [],
                },
            }
            return httpx.Response(200, json=manifest)
        assert request.url.path == "/v2/model/info"
        assert dict(httpx.QueryParams(request.url.query)) == {"model": "weird model/name"}
        entry = {"model_name": "weird model/name", "model_info": PRICED_MODEL_INFO}
        return httpx.Response(200, json={"data": [entry]})

    client = httpx.AsyncClient(transport=_transport(handler))
    hydrator = Hydrator(resolve_ek=lambda: "ek-abc", client=client)

    source = dataclasses.replace(SOURCE, model="weird model/name")

    catalog = await hydrator.load(source)
    await client.aclose()

    assert calls == ["/platform/hydrate", "/v2/model/info"]
    assert catalog.model.id == "weird model/name"
def test_stage_context_extracts_skill_payload_with_ach_key_only_on_download() -> None:
    import asyncio
    import io
    import tarfile
    import tempfile
    from pathlib import Path
    from ach_runtime.harness.hydrate import ContextItem, HydratedCatalog, HydratedModel, stage_context
    from ach_runtime.harness.keys import KeySource
    async def scenario(root: Path) -> None:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tf:
            payload = b"name: sample\n"
            info = tarfile.TarInfo("sample/SKILL.md")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        expected = archive.getvalue()
        requests = []
        async def handler(request):
            requests.append(request)
            return httpx.Response(200, content=expected)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=KeySource("ek_secret").auth)
        catalog = HydratedCatalog("prod", HydratedModel("m", "https://model", None), (),
                                  (ContextItem(name="sample", id="1", downloadUrl="https://ach/skill"),), (), ())
        await stage_context(catalog, root, excluded_skills=[], client=client)
        files = [str(p.relative_to(root)) for p in root.rglob("*")]
        assert "skills/sample/SKILL.md" in files, files
        assert (root / "skills" / "sample" / "SKILL.md").read_bytes() == b"name: sample\n"
        assert requests[0].headers.get("x-ach-key") == "ek_secret"
        assert "ek_secret" not in (root / "skills" / "sample" / "SKILL.md").read_text()
        await client.aclose()
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(scenario(Path(d) / "stage"))


def test_stage_context_nests_root_level_skill_archives_under_their_names() -> None:
    """ACH serves each skill's files at the archive root; two skills must not collide."""
    import asyncio
    import io
    import tarfile
    import tempfile
    from pathlib import Path
    from ach_runtime.harness.hydrate import ContextItem, HydratedCatalog, HydratedModel, stage_context

    def archive(skill: str) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, payload in (("SKILL.md", f"name: {skill}\n".encode()), ("LICENSE.txt", b"MIT\n")):
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        return buf.getvalue()

    async def scenario(root: Path) -> None:
        async def handler(request):
            return httpx.Response(200, content=archive(request.url.path.rsplit("/", 1)[-1]))
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        skills = tuple(ContextItem(name=n, id=n, downloadUrl=f"https://ach/skill/{n}") for n in ("pdf", "docx"))
        catalog = HydratedCatalog("prod", HydratedModel("m", "https://model", None), (), skills, (), ())
        await stage_context(catalog, root, excluded_skills=[], client=client)
        await client.aclose()
        assert (root / "skills" / "pdf" / "SKILL.md").read_bytes() == b"name: pdf\n"
        assert (root / "skills" / "docx" / "SKILL.md").read_bytes() == b"name: docx\n"
        assert (root / "skills" / "docx" / "LICENSE.txt").is_file()
        assert not (root / "skills" / "SKILL.md").exists()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(scenario(Path(d) / "stage"))


async def test_hydrator_load_configured_limits_override_the_gateway_metadata() -> None:
    # The configured limits win; the rest of the metadata stays.
    client = httpx.AsyncClient(transport=_transport(_combined_handler()))
    source = HydrationInput(agent="classifier", base_url=BASE_URL, environment="platform",
                            model="gemini.gemini-flash-latest", limits=(524288, 65536))
    catalog = await Hydrator(resolve_ek=lambda: "ek-abc", client=client).load(source)
    await client.aclose()
    assert catalog.model.metadata is not None
    assert (catalog.model.metadata.context_limit, catalog.model.metadata.output_limit) == (524288, 65536)
    assert catalog.model.metadata.input_cost_per_token is not None


async def test_hydrator_load_configured_limits_apply_when_the_gateway_has_no_entry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/platform/hydrate":
            return httpx.Response(200, json=MANIFEST)
        return httpx.Response(200, json={"data": []})

    client = httpx.AsyncClient(transport=_transport(handler))
    source = HydrationInput(agent="classifier", base_url=BASE_URL, environment="platform",
                            model="gemini.gemini-flash-latest", limits=(524288, 65536))
    catalog = await Hydrator(resolve_ek=lambda: "ek-abc", client=client).load(source)
    await client.aclose()
    assert catalog.model.metadata is not None
    assert (catalog.model.metadata.context_limit, catalog.model.metadata.output_limit) == (524288, 65536)


# --- retries on a restarting platform ------------------------------------------


def _skill_archive() -> bytes:
    import io
    import tarfile

    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tf:
        payload = b"name: sample\n"
        info = tarfile.TarInfo("sample/SKILL.md")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return archive.getvalue()


def test_stage_context_retries_a_skill_download_the_platform_cannot_serve_yet(monkeypatch) -> None:
    """Live 2026-11-07: a platform restart answered 502 for 17 s and failed every run start."""
    import asyncio
    import tempfile
    from pathlib import Path

    from ach_runtime.harness import hydrate
    from ach_runtime.harness.hydrate import ContextItem, HydratedCatalog, HydratedModel, stage_context

    monkeypatch.setattr(hydrate, "_RETRY_DELAYS_SECONDS", (0.0, 0.0, 0.0))
    answers = [httpx.ConnectError("refused"), httpx.Response(502), httpx.Response(200, content=_skill_archive())]

    async def handler(request):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def scenario(root: Path) -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        catalog = HydratedCatalog("prod", HydratedModel("m", "https://model", None), (),
                                  (ContextItem(name="sample", id="1", downloadUrl="https://ach/skill"),), (), ())
        await stage_context(catalog, root, excluded_skills=[], client=client)
        await client.aclose()
        assert (root / "skills" / "sample" / "SKILL.md").read_bytes() == b"name: sample\n"

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(scenario(Path(d) / "stage"))
    assert answers == []


async def test_hydration_retries_a_bad_gateway_but_not_a_client_error(monkeypatch) -> None:
    from ach_runtime.harness import hydrate

    monkeypatch.setattr(hydrate, "_RETRY_DELAYS_SECONDS", (0.0, 0.0))
    statuses = [503, 200]

    def flaky(request: httpx.Request) -> httpx.Response:
        return httpx.Response(statuses.pop(0), json=MANIFEST)

    client = httpx.AsyncClient(transport=_transport(flaky))
    manifest = await fetch_hydration_manifest(BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client)
    await client.aclose()
    assert manifest.environment == "platform" and statuses == []

    calls = []

    def forbidden(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(403, json={})

    client = httpx.AsyncClient(transport=_transport(forbidden))
    with pytest.raises(HydrationError):
        await fetch_hydration_manifest(BASE_URL, "ek-abc", "platform", identity=IDENTITY, client=client)
    await client.aclose()
    assert len(calls) == 1


def test_retries_outlast_a_platform_restart() -> None:
    from ach_runtime.harness import hydrate

    assert sum(hydrate._RETRY_DELAYS_SECONDS) >= 60


# --- plugins --------------------------------------------------------------------


def _tar(files: dict[str, bytes]) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, payload in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


_PLUGIN_ARCHIVE = {
    ".claude-plugin/plugin.json": b'{"name": "artifact"}',
    ".mcp.json": b'{"mcpServers": {"mcp-artifact": {"type": "http", "url": "https://x"}}}',
    "skills/artifact/SKILL.md": b"---\nname: artifact\ndescription: Publish.\n---\n# Artifact\n",
    "skills/artifact/references/voice.md": b"voice\n",
    "skills/artifact-design/SKILL.md": b"---\r\ndescription: Design.\r\n---\r\nbody\r\n",
    "skills/plain/SKILL.md": b"no frontmatter\n",
}


def _stage(catalog: Any, excluded: list[str], archives: dict[str, bytes],
           excluded_instructions: list[str] = ()) -> tuple[Any, list[str]]:
    """Stage `catalog` from `archives` (keyed by download path); return the root and the paths fetched."""
    import asyncio
    import tempfile
    from pathlib import Path

    from ach_runtime.harness.hydrate import stage_context

    fetched: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.path)
        return httpx.Response(200, content=archives[request.url.path])

    async def scenario(root: Path) -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await stage_context(catalog, root, excluded_skills=excluded,
                                excluded_instructions=excluded_instructions, client=client)

    root = Path(tempfile.mkdtemp()) / "stage"
    asyncio.run(scenario(root))
    return root, fetched


def _plugin_catalog(skills: tuple[Any, ...] = ()) -> Any:
    from ach_runtime.harness.hydrate import HydratedCatalog, HydratedModel, HydrationManifest

    manifest = HydrationManifest.model_validate({
        "environment": "prod",
        "context": {"plugins": [
            {"name": "artifact@ackstorm-defaults", "id": "artifact@ackstorm-defaults",
             "downloadUrl": "https://ach/content/plugin/artifact@ackstorm-defaults"},
            {"name": "hooks", "id": "hooks", "downloadUrl": "https://ach/content/plugin/hooks", "delivery": "native"},
        ]},
    })
    return HydratedCatalog("prod", HydratedModel("m", "https://model", None), (), skills, (), (),
                           plugins=tuple(manifest.context.plugins))


def test_stage_context_stages_plugin_skills_like_ach_cli() -> None:
    """Each plugin skill lands under skills/<plugin>-<skill>/ with its name rewritten, as ach-cli projects
    it for opencode and pi; nothing else of the plugin is staged and a native plugin is not fetched."""
    root, fetched = _stage(_plugin_catalog(), ["artifact-plain"],
                           {"/content/plugin/artifact@ackstorm-defaults": _tar(_PLUGIN_ARCHIVE)})

    assert fetched == ["/content/plugin/artifact@ackstorm-defaults"]
    staged = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
    assert staged == [
        "skills/artifact-artifact-design/SKILL.md",
        "skills/artifact-artifact/SKILL.md",
        "skills/artifact-artifact/references/voice.md",
    ]
    skills = root / "skills"
    assert (skills / "artifact-artifact/SKILL.md").read_text() == (
        "---\nname: artifact-artifact\ndescription: Publish.\n---\n# Artifact\n")
    assert (skills / "artifact-artifact-design/SKILL.md").read_bytes() == (
        b"---\r\nname: artifact-artifact-design\r\ndescription: Design.\r\n---\r\nbody\r\n")


def test_a_plugin_skill_without_frontmatter_gets_one_with_its_name() -> None:
    from ach_runtime.harness.hydrate import _with_skill_name

    assert _with_skill_name("body\n", "p-s") == "---\nname: p-s\n---\nbody\n"
    assert _with_skill_name("---\r\nname: s\r\n---\r\n", "p-s") == "---\r\nname: p-s\r\n---\r\n"
    assert _with_skill_name("---\nname: s\nbody\n", "p-s") == "---\nname: p-s\n---\n---\nname: s\nbody\n"


def test_stage_context_fails_on_a_plugin_skill_that_clashes_with_a_context_skill() -> None:
    from ach_runtime.harness.hydrate import ContextItem

    skill = ContextItem(name="artifact-artifact", id="s", downloadUrl="https://ach/content/skill/artifact-artifact")
    with pytest.raises(HydrationError, match="duplicate"):
        _stage(_plugin_catalog((skill,)), [], {
            "/content/skill/artifact-artifact": _tar({"SKILL.md": b"name: x\n"}),
            "/content/plugin/artifact@ackstorm-defaults": _tar(_PLUGIN_ARCHIVE),
        })



def test_stage_context_stages_instructions_except_excluded_ones() -> None:
    from ach_runtime.harness.hydrate import HydratedCatalog, HydratedModel, HydrationManifest

    manifest = HydrationManifest.model_validate({"environment": "prod", "context": {"instructions": [
        {"name": n, "id": n, "downloadUrl": f"https://ach/content/instruction/{n}"} for n in ("rules", "people-only")
    ]}})
    catalog = HydratedCatalog("prod", HydratedModel("m", "https://model", None), (), (), (), (),
                              instructions=tuple(manifest.context.instructions))
    root, fetched = _stage(catalog, [], {"/content/instruction/rules": _tar({"rules.md": b"Be brief.\n"})},
                           excluded_instructions=["people-only"])

    assert fetched == ["/content/instruction/rules"]
    assert (root / "instructions" / "rules" / "rules.md").read_bytes() == b"Be brief.\n"


async def test_hydrator_merges_further_environments_of_a_dev_run() -> None:
    tools = {
        "environment": "tools-gitlab",
        "runtime": {"models": [], "mcpServers": [
            {"id": "mcp-gitlab", "endpoint": "https://ach.example.com/mcp/mcp-gitlab"},
            {"id": "mcp-google-calendar-ro", "endpoint": "https://other.example/mcp"},
        ]},
        "context": {"skills": [{"name": "triage", "id": "triage", "downloadUrl": "https://ach.example.com/content/skill/triage"}]},
    }
    asked: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/platform/hydrate":
            env = httpx.Request("POST", "x", content=request.content).read().decode()
            asked.append((request.headers["x-ach-environment"], env))
            return httpx.Response(200, json=tools if "tools-gitlab" in env else MANIFEST)
        return httpx.Response(200, json={"data": []})

    client = httpx.AsyncClient(transport=_transport(handler))
    catalog = await Hydrator(resolve_ek=lambda: "ek-abc", client=client).load(
        dataclasses.replace(SOURCE, environments=("tools-gitlab",)))
    await client.aclose()

    assert [h for h, _ in asked] == ["platform", "tools-gitlab"]
    assert catalog.environment == "platform"
    assert catalog.model.id == "gemini.gemini-flash-latest"  # granted by the first one only
    assert [(m.id, m.endpoint) for m in catalog.mcp_servers] == [
        ("mcp-google-calendar-ro", "https://ach.example.com/mcp/mcp-google-calendar-ro"),  # the first keeps its own
        ("mcp-gitlab", "https://ach.example.com/mcp/mcp-gitlab"),
    ]
    assert [s.name for s in catalog.skills] == ["frontend-design@anthropics-skills", "triage"]


async def test_hydrator_names_the_environment_a_bound_key_cannot_hydrate() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/platform/hydrate":
            return httpx.Response(200, json=MANIFEST)  # an ek- key answers with its own Environment
        return httpx.Response(200, json={"data": []})

    client = httpx.AsyncClient(transport=_transport(handler))
    with pytest.raises(HydrationError, match=r"tools-gitlab: .*ach-cli login"):
        await Hydrator(resolve_ek=lambda: "ek-abc", client=client).load(
            dataclasses.replace(SOURCE, environments=("tools-gitlab",)))
    await client.aclose()
