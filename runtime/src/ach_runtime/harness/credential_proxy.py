# SPDX-License-Identifier: Apache-2.0
"""Credential proxy for a HermesAgent.

Hermes runs in a sandbox that holds no credential. It sends its model (`/v1/...`), MCP and A2A
requests here with a per-HermesAgent bearer; the proxy checks it and forwards with the credential
Hermes must not see. With `capability.server: ach`, `/v1/`, `/mcp/` and `/a2a/<agent>/mcp` go to
ACH with the ACH credential (`KeySource`: static ek_ or exchanged JWT, rotated). With `standalone`,
`/v1/<tail>` goes to the configured model endpoint with its headers. In both, `/servers/<name>`
goes to a configured MCP server with its own headers, never the ACH credential. With a Telegram
channel, Hermes' Bot API base URLs point here and its bot token is the proxy bearer:
`/telegram/bot<bearer>/<method>` and `/telegram/file/bot<bearer>/<path>` go to the Bot API with the
real token in its place. With an A2A channel, `/channels/<name>/<tail>` goes to Hermes' A2A server
in the sandbox (through the OpenShell gateway) with the proxy bearer, once the caller's key matches;
the Agent Card is public.

At every start Hermes downloads `/hermes/bundle`: its config.yaml, skills and instructions (hydrated
from the ACH Environment as an Agent's are, or the standalone block's model, servers and skills),
and `hermes_start.py`, which puts the instructions into SOUL.md. What the proxy writes is rewritten
every time; what spec.config adds beside it is kept.
"""

from __future__ import annotations

import copy
import hmac
import io
import json
import logging
import os
import tarfile
import tempfile
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ach_runtime.config.schema import CapabilityBlock, ExchangeKey
from ach_runtime.facades._proxy import ProcessIdentity, forward, has_encoded_body, join_tail
from ach_runtime.harness.control import execution_verify, resolve_headers
from ach_runtime.harness.hydrate import (
    HydratedCatalog, HydrationError, HydrationInput, Hydrator, stage_context, standalone_catalog,
)
from ach_runtime.harness.keys import Exchange, KeySource
from ach_runtime.harness.skills import SkillsError, fetch_skills

log = logging.getLogger(__name__)

PREFIXES = ("/v1/", "/mcp/", "/a2a/")
A2A_CARDS = (".well-known/agent-card.json", ".well-known/agent.json")
# Hermes expands ${VAR} in config.yaml; the sandbox sets these.
PROXY_URL, PROXY_TOKEN = "${ACH_PROXY_URL}", "${ACH_PROXY_TOKEN}"
ACH_SKILLS = "ach-skills"
TELEGRAM_API = "https://api.telegram.org"
INLINE_TEMPLATE = "<instructions>{}</instructions>\n{}"  # inline markup the TTS model follows but does not read aloud


def tts_body(body: bytes, tts: Mapping[str, str]) -> bytes:
    """The speech request with the configured style and Hermes' per-call instructions joined, sent
    as the `instructions` field or inline in `input`. Unchanged when there is nothing to send."""
    data = json.loads(body)
    inline = tts.get("instructionsMode") == "inline"
    text = "\n".join(t for t in (tts.get("instructions", ""), data.get("instructions") or "") if t)
    if not text or not (inline or tts.get("instructions")):
        return body
    if inline:
        data.pop("instructions", None)
        data["input"] = INLINE_TEMPLATE.format(text, data.get("input", ""))
    else:
        data["instructions"] = text
    return json.dumps(data).encode()


def render_hermes_config(user: dict[str, Any], catalog: HydratedCatalog, capability: CapabilityBlock,
                         tts: Mapping[str, str] | None = None,
                         stt: Mapping[str, str] | None = None, *, telegram: bool = False) -> dict[str, Any]:
    """Hermes' config.yaml: spec.config with the proxy-owned keys set on top: the model and its
    fields, the TTS and STT models, the Environment's MCP servers and A2A agents, the configured MCP
    servers, the skills directory, the Telegram Bot API URLs. ACH serves an A2A agent as an MCP server at <its endpoint>/mcp."""
    ach = capability.ach
    configured = ach.model if ach else capability.standalone.model
    config = copy.deepcopy(user)
    model = {"provider": "custom", "base_url": f"{PROXY_URL}/v1", "api_key": PROXY_TOKEN, "default": catalog.model.id}
    metadata = catalog.model.metadata
    if configured.limits is not None:
        model["context_length"] = configured.limits.context
    elif metadata is not None and metadata.context_limit:
        model["context_length"] = metadata.context_limit
    config["model"] = {**(config.get("model") or {}), **model}
    # Thinking off or unset keeps Hermes' default: the wire cannot tell the two apart.
    if configured.thinking.enabled and configured.thinking.effort:
        config["agent"] = {**(config.get("agent") or {}), "reasoning_effort": configured.thinking.effort}
    for section, audio in (("tts", tts), ("stt", stt)):
        if not audio:
            continue
        voice = dict(config.get(section) or {})
        voice["provider"] = "openai"
        voice["openai"] = {**(voice.get("openai") or {}), "base_url": f"{PROXY_URL}/v1", "api_key": PROXY_TOKEN,
                           "model": audio["model"]}
        if audio.get("voice"):
            voice["openai"]["voice"] = audio["voice"]
        config[section] = voice

    servers = dict(config.get("mcp_servers") or {})
    bearer = {"Authorization": f"Bearer {PROXY_TOKEN}"}
    if ach is not None:
        ach_host = urlsplit(ach.base_url).netloc
        entries = [(s.id, s.endpoint or f"/mcp/{s.id}", "/mcp/") for s in catalog.mcp_servers]
        entries += [(a.id, (a.endpoint or f"/a2a/{a.id}").rstrip("/") + "/mcp", "/a2a/") for a in catalog.a2a_agents]
        for name, url, prefix in entries:
            endpoint = urlsplit(url)
            if endpoint.netloc not in ("", ach_host) or not endpoint.path.startswith(prefix):
                log.warning("%s is not served by ACH at %s: not configured", name, ach_host)
                continue
            servers[name] = {"url": PROXY_URL + endpoint.path, "headers": bearer}
    for server in ach.mcp_servers if ach else capability.standalone.mcp_servers:
        servers[server.name] = {"url": f"{PROXY_URL}/servers/{server.name}", "headers": bearer}
    config["mcp_servers"] = servers

    if telegram:
        platforms = dict(config.get("platforms") or {})
        channel = dict(platforms.get("telegram") or {})
        channel["extra"] = {**(channel.get("extra") or {}), "base_url": f"{PROXY_URL}/telegram/bot",
                            "base_file_url": f"{PROXY_URL}/telegram/file/bot"}
        platforms["telegram"] = channel
        config["platforms"] = platforms

    skills = dict(config.get("skills") or {})
    ach_dir = "${HERMES_HOME}/" + ACH_SKILLS
    skills["external_dirs"] = [d for d in skills.get("external_dirs") or [] if d != ach_dir] + [ach_dir]
    config["skills"] = skills
    return config


async def build_bundle(catalog: HydratedCatalog, capability: CapabilityBlock, user: dict[str, Any],
                       client: httpx.AsyncClient, env: Mapping[str, str], tts: Mapping[str, str] | None = None,
                       stt: Mapping[str, str] | None = None, *, telegram: bool = False) -> bytes:
    """A tar.gz for HERMES_HOME: config.yaml (as JSON, which is YAML), ach-skills/, and .ach/ with
    the instructions and the start script that merges them into SOUL.md."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        if capability.ach is not None:
            await stage_context(catalog, root, excluded_skills=(), client=client)
        else:
            await fetch_skills(capability.standalone.skills, env, root, excluded=(), client=client)
        # One section per instruction, by name, in the order an Agent appends them.
        sections = []
        for item in sorted(p for p in (root / "instructions").glob("*") if p.is_dir()):
            text = "\n\n".join(f.read_text(encoding="utf-8").strip() for f in sorted(item.iterdir()) if f.is_file())
            if text:
                sections.append(f"## {item.name}\n\n{text}")
        files = {
            "config.yaml": json.dumps(render_hermes_config(user, catalog, capability, tts, stt, telegram=telegram), indent=1).encode(),
            ".ach/instructions.md": "\n\n".join(sections).encode(),
            ".ach/start.py": Path(__file__).with_name("hermes_start.py").read_bytes(),
        }
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            (root / "skills").mkdir(exist_ok=True)
            tar.add(root / "skills", arcname=ACH_SKILLS)
        return buffer.getvalue()


def create_proxy_app(capability: CapabilityBlock, bearer: str, identity: ProcessIdentity, client: httpx.AsyncClient,
                     *, env: Mapping[str, str], keys: KeySource | None = None,
                     user_config: dict[str, Any] | None = None, tts: Mapping[str, str] | None = None,
                     stt: Mapping[str, str] | None = None, ach_client: httpx.AsyncClient | None = None,
                     telegram_token: str | None = None, a2a: Mapping[str, str] | None = None,
                     a2a_token: str | None = None, a2a_client: httpx.AsyncClient | None = None) -> Starlette:
    """`keys` is the ACH credential, set exactly when `capability.server` is `ach`.
    `telegram_token` is the bot token of a Telegram channel. `a2a` is the A2A channel (`channel`,
    the sandbox `url`, the callers' `header`), `a2a_token` the key callers send in it, `a2a_client`
    the client that trusts the OpenShell gateway."""
    ach = capability.ach
    model = ach.model if ach else capability.standalone.model
    model_base, model_headers = (None, {}) if ach else (
        model.base_url.rstrip("/"), resolve_headers(model.headers, env)[0])
    configured = ach.mcp_servers if ach else capability.standalone.mcp_servers
    servers = {s.name: (s.url.rstrip("/"), resolve_headers(s.headers, env)[0]) for s in configured}
    expected = f"Bearer {bearer}".encode()
    # Hydration and context downloads: to ACH with the rotating credential, or skill archives.
    downloads = ach_client or httpx.AsyncClient(auth=keys.auth if keys else None, timeout=60)

    def authorized(request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("authorization", "").encode(), expected)

    async def healthz(_: Request) -> Response:
        ready = keys is None or keys.ready()
        return JSONResponse({"ready": ready}, status_code=200 if ready else 503)

    async def bundle(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            if ach is not None:
                catalog = await Hydrator(resolve_ek=keys.current, client=downloads).load(HydrationInput(
                    agent=identity.agent, base_url=ach.base_url, environment=ach.environment, model=ach.model.name))
            else:
                catalog = standalone_catalog(capability.standalone, "")
            body = await build_bundle(catalog, capability, user_config or {}, downloads, env, tts, stt,
                                      telegram=telegram_token is not None)
        except (HydrationError, SkillsError, httpx.HTTPError) as exc:
            log.warning("Hermes bundle failed: %s", exc)
            return JSONResponse({"error": f"hydration failed: {exc}"}, status_code=502)
        return Response(body, media_type="application/gzip")

    async def server(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        entry = servers.get(request.path_params["name"])
        if entry is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        target = join_tail(entry[0], request.path_params.get("tail", ""))
        if target is None:
            return JSONResponse({"error": "path escapes the server endpoint"}, status_code=400)
        return await forward(client, target, request, entry[1], identity=identity)

    async def telegram(request: Request) -> Response:
        # PTB puts the bot token, here the proxy bearer, in the path; the Authorization header is unused.
        if telegram_token is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if not hmac.compare_digest(request.path_params["token"].encode(), bearer.encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        files = "file/" if request.url.path.startswith("/telegram/file/") else ""
        target = join_tail(f"{TELEGRAM_API}/{files}bot{telegram_token}", request.path_params["tail"])
        if target is None:
            return JSONResponse({"error": "path escapes the Bot API"}, status_code=400)
        try:
            # A third party: no ACH identity headers.
            return await forward(client, target, request, {}, identity=None)
        except httpx.HTTPError as exc:
            # The exception carries the URL, and so the token: log its type only.
            log.warning("Telegram Bot API unreachable: %s", type(exc).__name__)
            return JSONResponse({"error": "Telegram Bot API unreachable"}, status_code=502)

    async def channel(request: Request) -> Response:
        if a2a is None or a2a_token is None or a2a_client is None or request.path_params["name"] != a2a["channel"]:
            return JSONResponse({"error": "not found"}, status_code=404)
        tail = request.path_params.get("tail", "")
        card = request.method == "GET" and tail in A2A_CARDS
        presented = request.headers.get(a2a["header"], "").encode()
        if not card and not hmac.compare_digest(presented, a2a_token.encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        target = join_tail(a2a["url"].rstrip("/"), tail)
        if target is None:
            return JSONResponse({"error": "path escapes the A2A endpoint"}, status_code=400)
        try:
            return await forward(a2a_client, target, request, {"Authorization": f"Bearer {bearer}"},
                                 identity=None, drop=frozenset({a2a["header"].lower()}))
        except httpx.HTTPError as exc:
            log.warning("Hermes A2A server unreachable: %s", type(exc).__name__)
            return JSONResponse({"error": "Hermes A2A server unreachable"}, status_code=502)

    async def proxy(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        path = request.url.path
        body = None
        if path == "/v1/audio/speech" and tts and request.method == "POST" and not has_encoded_body(request.headers):
            body = tts_body(await request.body(), tts)
        if ach is not None and path.startswith(PREFIXES):
            base = ach.base_url.rstrip("/")
            target = join_tail(base, path.lstrip("/"))
            if target is None:
                return JSONResponse({"error": "path escapes the ACH endpoint"}, status_code=400)
            # The resolved path, not the raw one, must stay under the proxied prefixes.
            if not httpx.URL(target).path.removeprefix(httpx.URL(base).path.rstrip("/")).startswith(PREFIXES):
                return JSONResponse({"error": "not found"}, status_code=404)
            return await forward(client, target, request, {}, identity=identity, auth=keys.auth, body=body)
        if ach is None and path.startswith("/v1/"):
            target = join_tail(model_base, path.removeprefix("/v1/"))
            if target is None:
                return JSONResponse({"error": "path escapes the model endpoint"}, status_code=400)
            return await forward(client, target, request, model_headers, identity=identity, body=body)
        return JSONResponse({"error": "not found"}, status_code=404)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        if keys is not None:
            await keys.start()
        try:
            yield
        finally:
            if keys is not None:
                await keys.close()
            await client.aclose()
            await downloads.aclose()
            if a2a_client is not None:
                await a2a_client.aclose()

    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    return Starlette(routes=[Route("/healthz", healthz), Route("/hermes/bundle", bundle),
                             Route("/telegram/bot{token}/{tail:path}", telegram, methods=methods),
                             Route("/telegram/file/bot{token}/{tail:path}", telegram, methods=methods),
                             Route("/channels/{name}", channel, methods=methods),
                             Route("/channels/{name}/{tail:path}", channel, methods=methods),
                             Route("/servers/{name}", server, methods=methods),
                             Route("/servers/{name}/{tail:path}", server, methods=methods),
                             Route("/{path:path}", proxy, methods=methods)], lifespan=lifespan)


def _from_env(env: os._Environ[str] | dict[str, str]) -> Starlette:
    capability = CapabilityBlock.model_validate_json(env["HERMES_CAPABILITY"])
    keys = None
    if (ach := capability.ach) is not None:
        if isinstance(ach.key, ExchangeKey):
            x = ach.key.exchange
            keys = KeySource(exchange=Exchange(ach.base_url, x.identity, x.environment, x.token_path),
                             client=httpx.AsyncClient(timeout=30))
        else:
            keys = KeySource(env[ach.key.env])
    identity = ProcessIdentity(agent=env["ACH_AGENT_NAME"], environment=ach.environment if ach else "")

    def loads(name: str) -> Any:
        return json.loads(env[name]) if env.get(name) else None

    return create_proxy_app(capability, env["ACH_PROXY_TOKEN"], identity,
                            httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)), env=env, keys=keys,
                            user_config=loads("HERMES_CONFIG") or {}, tts=loads("HERMES_TTS"), stt=loads("HERMES_STT"),
                            telegram_token=env.get("TELEGRAM_BOT_TOKEN", "").strip() or None,
                            a2a=loads("HERMES_A2A"), a2a_token=env.get("HERMES_A2A_TOKEN", "").strip() or None,
                            a2a_client=httpx.AsyncClient(verify=execution_verify(env), timeout=httpx.Timeout(600, connect=10))
                            if env.get("HERMES_A2A") else None)


def run_credential_proxy(host: str, port: int) -> None:
    import uvicorn

    from ach_runtime.harness.boot import FACADE_KEEP_ALIVE_SECONDS

    # Keep-alive above the OpenShell relay's idle cut, as for the facades.
    uvicorn.run(_from_env(os.environ), host=host, port=port, timeout_keep_alive=FACADE_KEEP_ALIVE_SECONDS,
                access_log=False)
