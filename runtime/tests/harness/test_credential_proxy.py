# SPDX-License-Identifier: Apache-2.0
import json

import httpx

from ach_runtime.config.schema import CapabilityBlock
from ach_runtime.facades._proxy import ProcessIdentity
from ach_runtime.harness.credential_proxy import create_proxy_app, render_hermes_config, tts_body
from ach_runtime.harness.hydrate import standalone_catalog
from ach_runtime.harness.keys import KeySource


def _ach(base_url: str, environment: str, model: str = "ackstorm.smart") -> CapabilityBlock:
    return CapabilityBlock.model_validate({"server": "ach", "ach": {
        "baseUrl": base_url, "environment": environment, "key": {"env": "ACH_SECRET_IDENTITY"},
        "model": {"name": model, "type": "openai"}}})


async def test_proxy_swaps_bearer_for_ach_key_and_refuses_others() -> None:
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    app = create_proxy_app(_ach("https://ach.example/", "search"), "bearer-1",
                           ProcessIdentity(agent="hermes", environment="search"),
                           httpx.AsyncClient(transport=httpx.MockTransport(upstream)), env={},
                           keys=KeySource("ek_test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
        ok = await client.post("/v1/chat/completions", json={"m": 1},
                               headers={"Authorization": "Bearer bearer-1", "x-ach-key": "forged"})
        mcp = await client.get("/mcp/mcp-serper", headers={"Authorization": "Bearer bearer-1"})
        wrong = await client.post("/v1/chat/completions", headers={"Authorization": "Bearer nope"})
        other = await client.get("/platform/hydrate", headers={"Authorization": "Bearer bearer-1"})

    assert (ok.status_code, mcp.status_code, wrong.status_code, other.status_code) == (200, 200, 401, 404)
    assert [str(r.url) for r in seen] == ["https://ach.example/v1/chat/completions", "https://ach.example/mcp/mcp-serper"]
    sent = seen[0].headers
    assert sent["x-ach-key"] == "ek_test" and "authorization" not in sent
    assert (sent["x-ach-agent"], sent["x-ach-environment"]) == ("hermes", "search")


def _tar_gz(files: dict[str, str]) -> bytes:
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


async def test_bundle_hydrates_config_skills_and_instructions_from_the_environment() -> None:
    import io
    import tarfile

    manifest = {
        "environment": "agent-hermes",
        "runtime": {"models": [{"id": "ackstorm.smart", "endpoint": "https://ach.example/v1"}],
                    "mcpServers": [{"id": "mcp-serper", "endpoint": "https://ach.example/mcp/mcp-serper"},
                                   {"id": "elsewhere", "endpoint": "https://other.example/mcp/x"}],
                    "a2aAgents": [{"id": "aws-devops", "endpoint": "https://ach.example/a2a/aws-devops"}]},
        "context": {"skills": [{"name": "s1", "downloadUrl": "https://ach.example/dl/s1"}],
                    "instructions": [{"name": "rules", "downloadUrl": "https://ach.example/dl/rules"}]},
    }

    def ach(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-ach-key"] == "ek_test"
        if request.url.path == "/platform/hydrate":
            return httpx.Response(200, json=manifest)
        if request.url.path == "/v2/model/info":
            return httpx.Response(200, json={"data": [{"model_name": "ackstorm.smart", "model_info": {"max_input_tokens": 400000}}]})
        if request.url.path == "/dl/s1":
            return httpx.Response(200, content=_tar_gz({"SKILL.md": "---\nname: s1\n---\nhi"}))
        if request.url.path == "/dl/rules":
            return httpx.Response(200, content=_tar_gz({"RULES.md": "Answer in Spanish."}))
        raise AssertionError(request.url.path)

    keys = KeySource("ek_test")
    app = create_proxy_app(_ach("https://ach.example", "agent-hermes"), "b",
                           ProcessIdentity(agent="hermes", environment="agent-hermes"),
                           httpx.AsyncClient(transport=httpx.MockTransport(ach)), env={}, keys=keys,
                           user_config={"model": {"default": "ignored", "max_tokens": 8192},
                                        "mcp_servers": {"mine": {"url": "https://mine.example/mcp"}},
                                        "tts": {"provider": "edge", "openai": {"voice": "Kore", "api_key": "mine"}}},
                           ach_client=httpx.AsyncClient(transport=httpx.MockTransport(ach), auth=keys.auth),
                           tts={"model": "ackstorm.tts"}, stt={"model": "ackstorm.stt"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
        denied = await client.get("/hermes/bundle")
        response = await client.get("/hermes/bundle", headers={"Authorization": "Bearer b"})

    assert denied.status_code == 401 and response.status_code == 200
    tar = tarfile.open(fileobj=io.BytesIO(response.content))
    config = json.loads(tar.extractfile("config.yaml").read())
    assert config["model"] == {"default": "ackstorm.smart", "max_tokens": 8192, "provider": "custom",
                               "base_url": "${ACH_PROXY_URL}/v1", "api_key": "${ACH_PROXY_TOKEN}", "context_length": 400000}
    assert config["mcp_servers"] == {
        "mine": {"url": "https://mine.example/mcp"},
        "mcp-serper": {"url": "${ACH_PROXY_URL}/mcp/mcp-serper", "headers": {"Authorization": "Bearer ${ACH_PROXY_TOKEN}"}},
        "aws-devops": {"url": "${ACH_PROXY_URL}/a2a/aws-devops/mcp", "headers": {"Authorization": "Bearer ${ACH_PROXY_TOKEN}"}},
    }
    ach_audio = {"base_url": "${ACH_PROXY_URL}/v1", "api_key": "${ACH_PROXY_TOKEN}"}
    assert config["tts"] == {"provider": "openai", "openai": {"voice": "Kore", **ach_audio, "model": "ackstorm.tts"}}
    assert config["stt"] == {"provider": "openai", "openai": {**ach_audio, "model": "ackstorm.stt"}}
    assert config["skills"]["external_dirs"] == ["${HERMES_HOME}/ach-skills"]
    assert "agent" not in config
    assert tar.extractfile(".ach/instructions.md").read() == b"## rules\n\nAnswer in Spanish."
    assert b"def merge_soul" in tar.extractfile(".ach/start.py").read()
    assert tar.extractfile("ach-skills/s1/SKILL.md").read().startswith(b"---\nname: s1")


def test_merge_soul_keeps_the_rest_and_rewrites_only_the_ach_block() -> None:
    from ach_runtime.harness.hermes_start import BEGIN, END, merge_soul

    first = merge_soul("You are Hermes.\n", "## rules\n\nAnswer in Spanish.")
    assert first == f"You are Hermes.\n\n{BEGIN}\n## rules\n\nAnswer in Spanish.\n{END}\n"
    edited = first + "\nA line the user added.\n"
    second = merge_soul(edited, "## tone\n\nBe brief.")
    assert second == f"You are Hermes.\n\nA line the user added.\n\n{BEGIN}\n## tone\n\nBe brief.\n{END}\n"
    assert merge_soul(second, "") == "You are Hermes.\n\nA line the user added.\n"


def test_start_script_seeds_hermes_default_only_when_instructions_exist(tmp_path, monkeypatch) -> None:
    from ach_runtime.harness import hermes_start

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(hermes_start, "_hermes_default_soul", lambda: "You are Hermes Agent.")
    hermes_start.main()
    assert not (tmp_path / "SOUL.md").exists()
    (tmp_path / ".ach").mkdir()
    (tmp_path / ".ach" / "instructions.md").write_text("## rules\n\nX")
    hermes_start.main()
    soul = (tmp_path / "SOUL.md").read_text()
    assert soul.startswith("You are Hermes Agent.\n\n<!-- ach:instructions") and "## rules\n\nX" in soul


STANDALONE = CapabilityBlock.model_validate({
    "server": "standalone",
    "standalone": {
        "model": {"name": "gpt", "type": "openai", "baseUrl": "https://llm.example/v1",
                  "headers": {"Authorization": {"env": "ACH_AGENT_MODEL_H0"}},
                  "thinking": {"enabled": True, "effort": "high"}, "limits": {"context": 64000, "output": 8000}},
        "mcpServers": [{"name": "docs", "url": "https://mcp.example/mcp",
                        "headers": {"X-Key": {"env": "ACH_AGENT_MCP_DOCS_H0"}}}],
    },
})
ENV = {"ACH_AGENT_MODEL_H0": "Bearer sk-model", "ACH_AGENT_MCP_DOCS_H0": "k-docs"}


def _app(handler, **kwargs):
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return create_proxy_app(STANDALONE, "tok", ProcessIdentity(agent="h", environment=""), upstream, env=ENV, **kwargs)


async def _call(app, method, path, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        return await c.request(method, path, headers={"authorization": "Bearer tok"}, **kwargs)


async def test_standalone_model_goes_to_base_url_with_its_headers() -> None:
    seen = []
    app = _app(lambda r: seen.append(r) or httpx.Response(200, json={}))
    assert (await _call(app, "POST", "/v1/chat/completions", json={})).status_code == 200
    assert str(seen[0].url) == "https://llm.example/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-model"


async def test_standalone_mcp_server_routed_by_name_and_ach_paths_refused() -> None:
    seen = []
    app = _app(lambda r: seen.append(r) or httpx.Response(200, json={}))
    assert (await _call(app, "POST", "/servers/docs", json={})).status_code == 200
    assert str(seen[0].url) == "https://mcp.example/mcp" and seen[0].headers["x-key"] == "k-docs"
    assert (await _call(app, "POST", "/servers/other", json={})).status_code == 404
    assert (await _call(app, "POST", "/mcp/serper", json={})).status_code == 404
    assert (await _call(app, "POST", "/v1/../../etc", json={})).status_code in (400, 404)


def test_config_maps_model_fields_voice_and_servers() -> None:
    catalog = standalone_catalog(STANDALONE.standalone, "")
    tts = {"model": "tts-1", "voice": "Kore"}
    config = render_hermes_config({"tts": {"openai": {"speed": 1.1}}}, catalog, STANDALONE, tts, {"model": "whisper"})
    assert config["model"]["default"] == "gpt" and config["model"]["context_length"] == 64000
    assert config["agent"]["reasoning_effort"] == "high"
    assert config["tts"]["openai"] == {"speed": 1.1, "base_url": "${ACH_PROXY_URL}/v1",
                                       "api_key": "${ACH_PROXY_TOKEN}", "model": "tts-1", "voice": "Kore"}
    assert config["stt"]["provider"] == "openai" and config["stt"]["openai"]["model"] == "whisper"
    assert config["mcp_servers"]["docs"]["url"] == "${ACH_PROXY_URL}/servers/docs"


def test_tts_body_inline_and_field_modes() -> None:
    body = json.dumps({"model": "tts", "input": "hola", "instructions": "susurra"}).encode()
    inline = json.loads(tts_body(body, {"instructions": "acento andaluz", "instructionsMode": "inline"}))
    assert inline["input"] == "<instructions>acento andaluz\nsusurra</instructions>\nhola"
    assert "instructions" not in inline
    field = json.loads(tts_body(body, {"instructions": "acento andaluz"}))
    assert field["instructions"] == "acento andaluz\nsusurra" and field["input"] == "hola"
    assert tts_body(json.dumps({"input": "hola"}).encode(), {}) == json.dumps({"input": "hola"}).encode()


async def test_speech_request_is_rewritten_before_forwarding() -> None:
    seen = []
    app = _app(lambda r: seen.append(r) or httpx.Response(200, content=b"RIFF"),
               tts={"model": "tts", "instructions": "calm", "instructionsMode": "inline"})
    await _call(app, "POST", "/v1/audio/speech", json={"model": "tts", "input": "hi"})
    assert json.loads(seen[0].content)["input"] == "<instructions>calm</instructions>\nhi"


async def test_ach_mode_refuses_paths_that_resolve_outside_the_proxied_prefixes() -> None:
    seen: list[httpx.Request] = []
    app = create_proxy_app(_ach("https://ach.example/", "search"), "bearer-1",
                           ProcessIdentity(agent="hermes", environment="search"),
                           httpx.AsyncClient(transport=httpx.MockTransport(
                               lambda r: seen.append(r) or httpx.Response(200, json={}))),
                           env={}, keys=KeySource("ek_test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
        for path in ("/v1/%2e%2e/platform/admin", "/mcp/..%2Fplatform", "/a2a/%2e%2e/%2e%2e/platform",
                     "/v1/%252e%252e/platform"):
            resp = await client.get(path, headers={"Authorization": "Bearer bearer-1"})
            assert resp.status_code in (400, 404), path
    assert seen == []


async def test_standalone_server_does_not_receive_the_proxy_bearer() -> None:
    seen = []
    app = _app(lambda r: seen.append(r) or httpx.Response(200, json={}))
    assert (await _call(app, "POST", "/servers/docs", json={})).status_code == 200
    assert "authorization" not in seen[0].headers


async def test_telegram_swaps_the_bearer_in_the_path_for_the_bot_token() -> None:
    seen = []
    app = _app(lambda r: seen.append(r) or httpx.Response(200, json={"ok": True}), telegram_token="123:real")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        api = await c.post("/telegram/bottok/sendMessage?x=1", json={"chat_id": 1, "text": "hi"})
        file = await c.get("/telegram/file/bottok/voice/file_7.oga")
        forged = await c.get("/telegram/botnope/getMe")
        escape = await c.get("/telegram/bottok/%2e%2e/%2e%2e/bot999:other/getMe")
    assert (api.status_code, file.status_code, forged.status_code) == (200, 200, 401)
    assert escape.status_code == 400
    assert [str(r.url) for r in seen] == ["https://api.telegram.org/bot123:real/sendMessage?x=1",
                                          "https://api.telegram.org/file/bot123:real/voice/file_7.oga"]
    assert json.loads(seen[0].content) == {"chat_id": 1, "text": "hi"}
    assert not any(k.startswith("x-ach-") for k in seen[0].headers)


async def test_telegram_route_absent_without_a_channel() -> None:
    app = _app(lambda r: httpx.Response(200, json={}))
    assert (await _call(app, "GET", "/telegram/bottok/getMe")).status_code == 404


async def test_telegram_upstream_failure_does_not_echo_the_token(caplog) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable " + str(request.url), request=request)

    app = _app(down, telegram_token="123:real")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        resp = await c.get("/telegram/bottok/getUpdates")
    assert resp.status_code == 502 and "123:real" not in resp.text
    assert "123:real" not in caplog.text


def test_config_points_telegram_at_the_proxy() -> None:
    catalog = standalone_catalog(STANDALONE.standalone, "")
    user = {"platforms": {"telegram": {"reply_to_mode": "all", "extra": {"local_mode": False}}}}
    config = render_hermes_config(user, catalog, STANDALONE, telegram=True)
    assert config["platforms"]["telegram"] == {"reply_to_mode": "all", "extra": {
        "local_mode": False, "base_url": "${ACH_PROXY_URL}/telegram/bot",
        "base_file_url": "${ACH_PROXY_URL}/telegram/file/bot"}}
    assert "platforms" not in render_hermes_config({}, catalog, STANDALONE)


A2A = {"channel": "a2a", "url": "https://ach-agent--hermes-1.ns.svc.cluster.local:8080", "header": "x-a2a-custom-api-key"}


def _a2a_app(handler):
    return _app(lambda r: httpx.Response(404), a2a=A2A, a2a_token="caller-secret",
                a2a_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_a2a_caller_key_is_swapped_for_the_bearer() -> None:
    seen = []
    app = _a2a_app(lambda r: seen.append(r) or httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        ok = await c.post("/channels/a2a/", json={"jsonrpc": "2.0", "id": 1, "method": "message/send"},
                          headers={"x-a2a-custom-api-key": "caller-secret", "authorization": "Bearer forged"})
        wrong = await c.post("/channels/a2a/", json={}, headers={"x-a2a-custom-api-key": "nope"})
        missing = await c.post("/channels/a2a/", json={})
        other = await c.post("/channels/telegram/", json={}, headers={"x-a2a-custom-api-key": "caller-secret"})
        escape = await c.get("/channels/a2a/%2e%2e/%2e%2e/x", headers={"x-a2a-custom-api-key": "caller-secret"})
    assert (ok.status_code, wrong.status_code, missing.status_code, other.status_code) == (200, 401, 401, 404)
    # The sandbox URL has no path: dot segments stay on the same server.
    assert escape.status_code in (200, 400)
    assert (seen[0].url.scheme, seen[0].url.port, seen[0].url.path) == ("https", 8080, "/")
    assert all(r.url.host == "ach-agent--hermes-1.ns.svc.cluster.local" for r in seen)
    sent = seen[0].headers
    assert sent["authorization"] == "Bearer tok" and "x-a2a-custom-api-key" not in sent
    assert not any(k.startswith("x-ach-") for k in sent)


async def test_a2a_agent_card_is_public() -> None:
    seen = []
    app = _a2a_app(lambda r: seen.append(r) or httpx.Response(200, json={"name": "hermes"}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        card = await c.get("/channels/a2a/.well-known/agent-card.json")
        post = await c.post("/channels/a2a/.well-known/agent-card.json")
    assert card.status_code == 200 and card.json() == {"name": "hermes"} and post.status_code == 401
    assert str(seen[0].url).endswith("/.well-known/agent-card.json")


async def test_a2a_stream_passes_through() -> None:
    events = b'data: {"kind":"status-update"}\n\ndata: {"kind":"message"}\n\n'
    app = _a2a_app(lambda r: httpx.Response(200, content=events, headers={"content-type": "text/event-stream"}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
        resp = await c.post("/channels/a2a/", json={"method": "message/stream"},
                            headers={"x-a2a-custom-api-key": "caller-secret"})
    assert resp.headers["content-type"].startswith("text/event-stream") and resp.content == events


async def test_a2a_route_absent_without_the_channel() -> None:
    app = _app(lambda r: httpx.Response(200, json={}))
    assert (await _call(app, "GET", "/channels/a2a/.well-known/agent-card.json")).status_code == 404
