# SPDX-License-Identifier: Apache-2.0
"""MCP facade — fronts the granted (non-excluded) ACH MCP servers on a server-held route
(contract §5/§11). Adapted from old-ach-agent `engine/mcp_proxy.py::McpProxy`.

Two exclusion layers, both enforced before any upstream call (contract: "Server
exclusions alone do not implement tool exclusions or live revocation" — the reuse handoff
explicitly calls out that per-tool exclusion is new work, not already solved by the legacy
per-server exclude):

- `exclude` (contract `ach.capability.filter.exclude.mcpServers`) — a server id in it is
  never routed at all, applied at construction time (old-ach-agent semantic).
- `include_tools` (`...include.tools`, `<server>.<tool>`) — a server with an entry exposes only
  its listed tools, enforced like `exclude_tools`; exclusion wins. An entry naming a server
  that is not routed raises `ValueError`.
- `exclude_tools` (`...exclude.tools`) — a `tools/call` JSON-RPC request naming an excluded
  tool, alone or inside a batch, is denied per request, and the excluded tools are dropped from a `tools/list`
  reply (JSON or SSE) so the model never sees them; any other method/body passes through
  unexamined. Names are as the upstream lists them (`<server>.<tool>` through LiteLLM).

The engine prefixes every MCP tool with its server id itself, so a gateway prefix would
reach the model twice (`mcp-x_mcp-x.tool`) and weak models then call names that do not
exist. A `tools/list` reply therefore advertises `<server>.<tool>` as the bare `<tool>`, and
a `tools/call` naming a bare tool is mapped back to the upstream name before the exclusion
check and the upstream call.

Authentication is the accepted Workspace HMAC (`harness/tokens.py::authenticate_facade`);
see `facades/model.py`'s module docstring for the same removed capability machinery.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response

from ach_runtime.facades._proxy import (
    ProcessIdentity,
    close_responses,
    closing_app,
    forward,
    has_encoded_body,
    join_tail,
)
from ach_runtime.facades.memory import _AuthGuard

_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]

OwnedWorkspace = Callable[[str], Awaitable[bool]]


def _jsonrpc_method(body: bytes) -> Any:
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return None
    return parsed.get("method") if isinstance(parsed, dict) else None


def _tool_calls(parsed: Any) -> list[dict[str, Any]]:
    """The `params` of every `tools/call` message in a JSON-RPC body or batch."""
    return [
        message["params"]
        for message in (parsed if isinstance(parsed, list) else [parsed])
        if isinstance(message, dict)
        and message.get("method") == "tools/call"
        and isinstance(message.get("params"), dict)
    ]


def _upstream_tool_names(body: bytes, upstream: Mapping[str, str]) -> bytes:
    """Map the bare tool names a `tools/list` reply advertised back to the upstream's names.
    A body without such a call passes through byte for byte."""
    if not upstream or not body:
        return body
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return body
    calls = [p for p in _tool_calls(parsed) if isinstance(p.get("name"), str) and p["name"] in upstream]
    if not calls:
        return body
    for params in calls:
        params["name"] = upstream[params["name"]]
    return json.dumps(parsed, separators=(",", ":")).encode()


def _bare(name: str, prefix: str) -> str:
    return name[len(prefix):] if name.startswith(prefix) and len(name) > len(prefix) else name


def _denied_tool_call(body: bytes, exclude_tools: frozenset[str], prefix: str,
                      allowed: frozenset[str] | None) -> bool:
    """True when the body, or any message of a JSON-RPC batch, calls a tool that is excluded
    (by its upstream name or by the bare name under this server's prefix) or not allowed."""
    if not body or (not exclude_tools and allowed is None):
        return False
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return False
    return any(
        not isinstance(name := params.get("name"), str)
        or name in exclude_tools
        or prefix + name in exclude_tools
        or (allowed is not None and _bare(name, prefix) not in allowed)
        for params in _tool_calls(parsed)
    )


def _listed_tools(
    exclude_tools: frozenset[str], prefix: str, upstream: dict[str, str], allowed: frozenset[str] | None
) -> Callable[[bytes], bytes]:
    """Drop excluded tools from a `tools/list` reply, plain JSON or SSE `data:` lines, and
    advertise each `<prefix><tool>` as `<tool>`, recording the upstream name in `upstream`.
    Anything that does not parse as a JSON-RPC result with a `tools` list is left as is:
    the filter never fails the request."""

    def excluded(tool: Any) -> bool:
        if not isinstance(tool, dict):
            return False
        name = tool.get("name")
        return (
            name in exclude_tools
            or (isinstance(name, str) and prefix + name in exclude_tools)
            or (allowed is not None and isinstance(name, str) and _bare(name, prefix) not in allowed)
        )

    def drop(message: bytes) -> bytes:
        try:
            parsed = json.loads(message)
            tools = parsed["result"]["tools"]
            if not isinstance(tools, list):
                return message
            kept = [t for t in tools if not excluded(t)]
            for tool in kept:
                name = tool.get("name") if isinstance(tool, dict) else None
                if isinstance(name, str) and name.startswith(prefix) and len(name) > len(prefix):
                    upstream[name[len(prefix):]] = name
                    tool["name"] = name[len(prefix):]
            parsed["result"]["tools"] = kept
        except Exception:  # noqa: BLE001 - an unfilterable reply passes through unchanged
            return message
        return json.dumps(parsed, separators=(",", ":")).encode()

    def sse_line(line: bytes) -> bytes:
        if not line.startswith(b"data:"):
            return line
        content = line.rstrip(b"\r\n")
        return b"data: " + drop(content[5:].strip()) + line[len(content) :]

    def transform(body: bytes) -> bytes:
        if not body.lstrip().startswith((b"event:", b"data:", b"id:", b":")):
            return drop(body)
        return b"".join(sse_line(line) for line in body.splitlines(keepends=True))

    return transform


class McpFacade:
    """`server_headers` live only in this instance's handler closure and `key` in its auth guard —
    never on an attribute reachable from outside this module (old-ach-agent invariant)."""

    def __init__(
        self,
        *,
        servers: dict[str, str],
        server_headers: Mapping[str, Mapping[str, str]],
        key: bytes,
        owned_workspace: OwnedWorkspace,
        exclude: frozenset[str],
        exclude_tools: frozenset[str],
        include_tools: frozenset[str] = frozenset(),
        identity: ProcessIdentity,
        client: httpx.AsyncClient,
        auth: httpx.Auth | None = None,
        own_servers: frozenset[str] = frozenset(),  # authenticated by their own headers, never `auth`
    ) -> None:
        self._client = client
        self._responses: set[httpx.Response] = set()
        endpoints = {sid: ep.rstrip("/") for sid, ep in servers.items() if sid not in exclude}
        # Per server: the bare tool names it may expose; a server with no entry exposes all.
        allowed: dict[str, frozenset[str]] = {}
        unmatched = set(include_tools)
        for sid in endpoints:
            names = frozenset(entry[len(sid) + 1:] for entry in include_tools if entry.startswith(f"{sid}."))
            if names:
                allowed[sid] = names
                unmatched -= {f"{sid}.{name}" for name in names}
        if unmatched:
            raise ValueError(
                f"capability.filter.include.tools: {', '.join(sorted(unmatched))} name no routed MCP server"
            )
        headers_by_server = {sid: dict(h) for sid, h in server_headers.items()}
        # Per server: bare tool name -> upstream name, learnt from its `tools/list` replies.
        upstream_names: dict[str, dict[str, str]] = {sid: {} for sid in endpoints}

        async def handle(request: Request) -> Response:
            server_id = request.path_params["server_id"]
            endpoint = endpoints.get(server_id)
            if endpoint is None:
                return JSONResponse({"detail": "unknown or excluded mcp server"}, status_code=404)

            body = await request.body()
            if (exclude_tools or server_id in allowed) and has_encoded_body(request.headers):
                # An encoded body cannot be inspected for an excluded tools/call.
                return JSONResponse({"detail": "encoded request body not accepted"}, status_code=415)
            prefix = f"{server_id}."
            body = _upstream_tool_names(body, upstream_names[server_id])
            if _denied_tool_call(body, exclude_tools, prefix, allowed.get(server_id)):
                return JSONResponse({"detail": "tool excluded by capability filter"}, status_code=403)

            target = join_tail(endpoint, request.path_params.get("tail", ""))
            if target is None:
                return JSONResponse({"detail": "path escapes the mcp server"}, status_code=400)
            listing = _jsonrpc_method(body) == "tools/list"
            return await forward(
                self._client,
                target,
                request,
                headers_by_server.get(server_id, {}),
                identity=identity,
                body=body,
                transform=_listed_tools(exclude_tools, prefix, upstream_names[server_id], allowed.get(server_id))
                if listing else None,
                auth=None if server_id in own_servers else auth,
                _responses=self._responses,
            )

        self._handle = handle
        self._guarded = _AuthGuard(request_response(handle), key=key, owned_workspace=owned_workspace)

    def app(self) -> Starlette:
        return closing_app([
            Route("/mcp/{server_id}", self._guarded, methods=_METHODS),
            Route("/mcp/{server_id}/{tail:path}", self._guarded, methods=_METHODS),
        ], self.aclose)

    async def aclose(self) -> None:
        """Close every response this facade still owns. The client is the caller's to close."""
        await close_responses(self._responses)
