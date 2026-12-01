"""The ``/mcp`` streamable HTTP endpoint (#3818).

Requests are refused with 404 until the ``mcp_enabled`` setting is on. With
auth enabled, the caller must present a Bambuddy API key, as ``X-API-Key`` or
``Authorization: Bearer bb_...``, the same two ways the REST API accepts one.

A tool call is not run in here: it becomes a request to the matching REST
route, made in-process with the caller's own credentials. The route's
permission checks, printer scope (``printer_ids``) and ownership rules apply
exactly as they would to the same request sent over HTTP.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any
from urllib.parse import quote

import httpx
import mcp_types as types
from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from backend.app.core import database
from backend.app.core.auth import (
    apikey_effective_permissions,
    is_auth_enabled,
    resolve_apikey_owner,
    validated_api_key_from_request,
)
from backend.app.core.config import APP_VERSION
from backend.app.mcp_server.summaries import SUMMARY_TOOLS, SummaryTool
from backend.app.mcp_server.tools import RouteTool, build_route_tools

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
SETTING_KEY = "mcp_enabled"

# Where the caller's permissions travel from the HTTP gate to the tool handlers.
_STATE_KEY = "bambuddy_mcp_permissions"
# Request headers passed on to the REST route a tool calls.
_FORWARDED_HEADERS = ("authorization", "x-api-key", "host", "x-forwarded-proto", "x-forwarded-host", "accept-language")

_CALL_TIMEOUT = 120.0
_MAX_TEXT = 100_000
_MAX_IMAGE = 5 * 1024 * 1024

INSTRUCTIONS = (
    "Bambuddy manages Bambu Lab 3D printers: live status, the print queue, the print archive, "
    "the file library and filament inventory. Start with printer_overview and queue_overview. "
    "The other tools are Bambuddy's REST API routes, one tool per route; the API key in use decides "
    "which ones are listed and the routes check it again on every call. Tools marked destructive "
    "act on a physical printer (start, stop, pause, heat, move, G-code) or change or delete data: "
    "confirm with the user before calling them."
)


class _Unavailable(Exception):
    """The REST call could not be made at all."""


class MCPEndpoint:
    """ASGI app serving the MCP endpoint for one Bambuddy FastAPI app."""

    def __init__(self, app: FastAPI):
        self._app = app
        self._route_tools: dict[str, RouteTool] | None = None
        self._summaries: dict[str, SummaryTool] = {tool.name: tool for tool in SUMMARY_TOOLS}
        self._server = Server(
            "bambuddy",
            version=APP_VERSION,
            title="Bambuddy",
            instructions=INSTRUCTIONS,
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )

    # -- HTTP gate ---------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # pragma: no cover - the route is HTTP-only
            return
        try:
            permissions = await self._authorize(Headers(scope=scope))
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})[_STATE_KEY] = permissions
        # Stateless and JSON-only: each request is complete in itself, so there
        # is no session to keep and nothing has to run between requests.
        manager = StreamableHTTPSessionManager(self._server, json_response=True, stateless=True)
        async with manager.run():
            await manager.handle_request(scope, receive, send)

    async def _authorize(self, headers: Headers) -> frozenset[str] | None:
        """The caller's API-key permissions; ``None`` when auth is off.

        Raises 404 while the endpoint is disabled, and 401/403/503 as the REST
        API would for a missing, invalid or unusable key.
        """
        async with database.async_session() as db:
            from backend.app.api.routes.settings import get_setting

            enabled = (await get_setting(db, SETTING_KEY) or "false").lower() == "true"
            if not enabled:
                raise HTTPException(status_code=404, detail="MCP endpoint not enabled")
            if not await is_auth_enabled(db):
                return None
            credentials, x_api_key = _api_key_credentials(headers)
            if credentials is None and x_api_key is None:
                raise HTTPException(
                    status_code=401,
                    detail="API key required. Provide 'X-API-Key' header or 'Authorization: Bearer <key>'",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            api_key = await validated_api_key_from_request(credentials, x_api_key)
            if api_key is None:  # pragma: no cover - the helper raises 401 itself
                raise HTTPException(status_code=401, detail="Invalid API key")
            owner = await resolve_apikey_owner(db, api_key)
            return frozenset(apikey_effective_permissions(api_key, owner))

    # -- MCP handlers ------------------------------------------------------

    def route_tools(self) -> dict[str, RouteTool]:
        """The generated tools, built on first use (the routes do not change)."""
        if self._route_tools is None:
            tools = build_route_tools(self._app, reserved=self._summaries)
            self._route_tools = {tool.name: tool for tool in tools}
        return self._route_tools

    def tools_for(self, permissions: frozenset[str] | None) -> list[types.Tool]:
        """Every tool a caller with ``permissions`` gets listed, summaries first."""
        tools: list[SummaryTool | RouteTool] = [*self._summaries.values(), *self.route_tools().values()]
        return [
            types.Tool(
                name=tool.name,
                title=tool.title,
                description=tool.description,
                input_schema=tool.input_schema,
                annotations=tool.annotations,
            )
            for tool in tools
            if tool.visible_to(permissions)
        ]

    async def _list_tools(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=self.tools_for(_permissions(ctx)))

    async def _call_tool(
        self, ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        permissions = _permissions(ctx)
        arguments = params.arguments or {}
        headers = _forwarded_headers(ctx)
        client = _client_address(ctx)
        try:
            summary = self._summaries.get(params.name)
            if summary is not None and summary.visible_to(permissions):
                caller = RestCaller(self._app, headers, client)
                return await summary.run(caller, arguments)
            tool = self.route_tools().get(params.name)
            if tool is None or not tool.visible_to(permissions):
                return _error(f"Unknown tool: {params.name}")
            return await RestCaller(self._app, headers, client).call_tool(tool, arguments)
        except _Unavailable as exc:
            return _error(str(exc))
        except ValueError as exc:
            return _error(f"Invalid arguments: {exc}")


def _api_key_credentials(headers: Headers) -> tuple[HTTPAuthorizationCredentials | None, str | None]:
    x_api_key = headers.get("x-api-key") or None
    authorization = headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    credentials = None
    if scheme.lower() == "bearer" and token.strip().startswith("bb_"):
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token.strip())
    return credentials, x_api_key


def _request_scope(ctx: ServerRequestContext[Any]) -> Scope:
    request = ctx.request
    return getattr(request, "scope", None) or {}


def _permissions(ctx: ServerRequestContext[Any]) -> frozenset[str] | None:
    state = _request_scope(ctx).get("state") or {}
    if _STATE_KEY not in state:
        # Every request passes the gate first; a handler reached any other way
        # gets nothing rather than everything.
        return frozenset()
    return state[_STATE_KEY]


def _forwarded_headers(ctx: ServerRequestContext[Any]) -> dict[str, str]:
    headers = Headers(scope=_request_scope(ctx)) if _request_scope(ctx) else Headers()
    return {name: headers[name] for name in _FORWARDED_HEADERS if name in headers}


def _client_address(ctx: ServerRequestContext[Any]) -> tuple[str, int]:
    client = _request_scope(ctx).get("client")
    return (client[0], client[1]) if client else ("127.0.0.1", 0)


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


class RestCaller:
    """Sends requests to the REST API in-process, as the MCP caller."""

    def __init__(self, app: FastAPI, headers: dict[str, str], client: tuple[str, int]):
        self._app = app
        self._headers = headers
        self._client = client

    async def request(self, method: str, path: str, *, params: Any = None, json_body: Any = None) -> httpx.Response:
        transport = httpx.ASGITransport(app=self._app, client=self._client)
        host = self._headers.get("host", "bambuddy")
        async with httpx.AsyncClient(
            transport=transport, base_url=f"http://{host}", headers=self._headers, timeout=_CALL_TIMEOUT
        ) as client:
            try:
                kwargs: dict[str, Any] = {"params": params}
                if json_body is not None:
                    kwargs["json"] = json_body
                return await client.request(method, path, **kwargs)
            except (TimeoutError, httpx.HTTPError) as exc:
                raise _Unavailable(f"Request to {method} {path} failed: {exc}") from exc

    async def get_json(self, path: str, params: Any = None) -> Any:
        """GET ``path`` and return its JSON, raising ``_Unavailable`` on an error status."""
        response = await self.request("GET", path, params=params)
        if response.status_code >= 400:
            raise _Unavailable(f"GET {path} returned HTTP {response.status_code}: {_detail(response)}")
        return response.json()

    async def call_tool(self, tool: RouteTool, arguments: dict[str, Any]) -> types.CallToolResult:
        unknown = set(arguments) - set(tool.input_schema["properties"])
        if unknown:
            raise ValueError(f"unexpected argument(s): {', '.join(sorted(unknown))}")
        path = tool.path
        for name in tool.path_params:
            if name not in arguments or arguments[name] is None:
                raise ValueError(f"missing path parameter '{name}'")
            path = path.replace("{" + name + "}", quote(str(arguments[name]), safe=""))
        params = []
        for name in tool.query_params:
            value = arguments.get(name)
            if value is None:
                continue
            values = value if isinstance(value, list) else [value]
            params.extend((name, _query_value(v)) for v in values)
        body = arguments.get(tool.body_arg) if tool.body_arg else None
        if tool.body_required and body is None:
            raise ValueError(f"missing '{tool.body_arg}'")
        response = await self.request(tool.method, path, params=params, json_body=body)
        return to_tool_result(response)


def _query_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value)
    return str(value)


def _detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(payload, dict) and "detail" in payload:
        detail = payload["detail"]
        return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    return json.dumps(payload, ensure_ascii=False)[:500]


def to_tool_result(response: httpx.Response) -> types.CallToolResult:
    """A REST response as an MCP tool result."""
    if response.status_code >= 400:
        return _error(f"HTTP {response.status_code}: {_detail(response)}")
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if response.status_code == 204 or not response.content:
        return types.CallToolResult(content=[types.TextContent(text=f"Done (HTTP {response.status_code}).")])
    if content_type.startswith("image/") and len(response.content) <= _MAX_IMAGE:
        data = base64.b64encode(response.content).decode("ascii")
        return types.CallToolResult(content=[types.ImageContent(data=data, mime_type=content_type)])
    if content_type == "application/json" or content_type.endswith("+json"):
        try:
            text = json.dumps(response.json(), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            text = response.text
    elif content_type.startswith("text/"):
        text = response.text
    else:
        size = len(response.content)
        return types.CallToolResult(
            content=[types.TextContent(text=f"The route returned {size} bytes of {content_type or 'binary data'}.")]
        )
    if len(text) > _MAX_TEXT:
        text = text[:_MAX_TEXT] + f"\n[truncated: {len(text)} characters in all; use the route's filters or paging]"
    return types.CallToolResult(content=[types.TextContent(text=text)])


def install_mcp_endpoint(app: FastAPI) -> MCPEndpoint:
    """Add ``/mcp`` to ``app``. Call before any catch-all route is added."""
    endpoint = MCPEndpoint(app)
    app.router.routes.append(Route(MCP_PATH, endpoint=endpoint, methods=["GET", "POST", "DELETE"]))
    return endpoint


__all__ = ["MCP_PATH", "SETTING_KEY", "MCPEndpoint", "RestCaller", "install_mcp_endpoint", "to_tool_result"]
