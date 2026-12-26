"""The ``/mcp`` streamable HTTP endpoint (#3818).

Requests are refused with 404 until the ``mcp_enabled`` setting is on. A
request that carries an ``Origin`` header is refused unless it is the
configured external URL (the MCP transport rules). Auth must be enabled:
with it off every request is refused, since the REST routes would then hand
any caller secrets (printer access codes, camera and plug URLs) that must not
reach a model provider. The caller must present a Bambuddy API key, as
``X-API-Key`` or ``Authorization: Bearer bb_...``, the same two ways the REST
API accepts one.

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
from urllib.parse import quote, unquote, urlsplit

import anyio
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
from backend.app.mcp_server.snapshot import CAMERA_SNAPSHOT_TOOL
from backend.app.mcp_server.summaries import SUMMARY_TOOLS, SummaryTool
from backend.app.mcp_server.tools import InvalidArguments, RouteTool, build_route_tools, check_arguments

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
SETTING_KEY = "mcp_enabled"

# Where the caller's permissions travel from the HTTP gate to the tool handlers.
_STATE_KEY = "bambuddy_mcp_permissions"
# Request headers passed on to the REST route a tool calls.
_FORWARDED_HEADERS = ("authorization", "x-api-key", "host", "x-forwarded-proto", "x-forwarded-host", "accept-language")

# The longest one tool call may take. httpx's own timeouts do not apply to an
# in-process ASGITransport call, so it is enforced around the call instead.
_CALL_TIMEOUT = 120.0
_MAX_TEXT = 100_000
_MAX_IMAGE = 5 * 1024 * 1024

INSTRUCTIONS = (
    "Bambuddy manages Bambu Lab 3D printers: live status, the print queue, the print archive, "
    "the file library and filament inventory. Start with printer_overview and queue_overview; "
    "camera_snapshot shows what a printer's camera sees. "
    "The other tools are Bambuddy's REST API routes, one tool per route; the API key in use decides "
    "which ones are listed and the routes check it again on every call. Tools marked destructive "
    "act on a physical printer (start, stop, pause, heat, move, G-code) or change or delete data: "
    "confirm with the user before calling them."
)


_INTERNAL_ERROR = "Internal server error. The details are in the Bambuddy log."


class _Unavailable(Exception):
    """The REST call could not be made at all."""


class MCPEndpoint:
    """ASGI app serving the MCP endpoint for one Bambuddy FastAPI app."""

    def __init__(self, app: FastAPI):
        self._app = app
        self._route_tools: dict[str, RouteTool] | None = None
        self._summaries: dict[str, SummaryTool] = {tool.name: tool for tool in (*SUMMARY_TOOLS, CAMERA_SNAPSHOT_TOOL)}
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
        if scope["method"] == "GET":
            # Stateless JSON mode has no server-to-client stream to offer; the
            # transport rules say so with a 405 rather than an idle SSE stream.
            response = JSONResponse(
                {"detail": "Method Not Allowed"}, status_code=405, headers={"Allow": "POST, DELETE"}
            )
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})[_STATE_KEY] = permissions
        # Stateless and JSON-only: each request is complete in itself, so there
        # is no session to keep and nothing has to run between requests.
        manager = StreamableHTTPSessionManager(self._server, json_response=True, stateless=True)
        async with manager.run():
            await manager.handle_request(scope, receive, send)

    async def _authorize(self, headers: Headers) -> frozenset[str]:
        """The caller's API-key permissions.

        Raises 404 while the endpoint is disabled, 403 for a foreign Origin or
        while auth is off, 401/403 as the REST API would for a missing, invalid
        or unusable key, and 503 when the database cannot be read.
        """
        try:
            return await self._check(headers)
        except HTTPException:
            raise
        except Exception as exc:  # SEC-AUTH-EXC: the gate could not run -> 503, request refused
            logger.error("MCP request refused: the gate could not be checked: %s", exc, exc_info=exc)
            raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    async def _check(self, headers: Headers) -> frozenset[str]:
        async with database.async_session() as db:
            from backend.app.api.routes.settings import get_setting

            enabled = (await get_setting(db, SETTING_KEY) or "false").lower() == "true"
            if not enabled:
                raise HTTPException(status_code=404, detail="MCP endpoint not enabled")
            origin = headers.get("origin")
            if origin is not None and not origin_allowed(origin, await get_setting(db, "external_url")):
                raise HTTPException(status_code=403, detail="Origin not allowed")
            if not await is_auth_enabled(db):
                # With auth off the REST routes hand every caller secrets (printer
                # access codes, camera and plug URLs) that must not reach a model
                # provider, and nothing would limit what an assistant may do.
                raise HTTPException(status_code=403, detail="The MCP endpoint needs authentication to be enabled")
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
        caller = RestCaller(self._app, _forwarded_headers(ctx), _client_address(ctx))
        try:
            with anyio.fail_after(_CALL_TIMEOUT):
                summary = self._summaries.get(params.name)
                if summary is not None and summary.visible_to(permissions):
                    return await summary.run(caller, arguments)
                tool = self.route_tools().get(params.name)
                if tool is None or not tool.visible_to(permissions):
                    return _error(f"Unknown tool: {params.name}")
                return await caller.call_tool(tool, arguments)
        except _Unavailable as exc:
            return _error(str(exc))
        except InvalidArguments as exc:
            return _error(f"Invalid arguments: {exc}")
        except TimeoutError:
            logger.warning("MCP tool %s stopped after %s seconds", params.name, _CALL_TIMEOUT)
            return _error(f"The call did not finish within {_CALL_TIMEOUT:g} seconds and was stopped.")
        except Exception:
            # A route that raises (a database error, a bug) must not hand its
            # text to the client: it can hold SQL and its parameters. The REST
            # API answers such a request with a bare 500; this is the same.
            logger.exception("MCP tool %s failed", params.name)
            return _error(_INTERNAL_ERROR)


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


def origin_allowed(origin: str, external_url: str | None) -> bool:
    """Whether a request's ``Origin`` is the configured external URL's origin.

    Without an external URL no browser origin is trusted. Requests made by
    servers (an MCP gateway, a desktop client) send no Origin and are not
    checked here.
    """
    allowed = _origin_of(external_url or "")
    return allowed is not None and _origin_of(origin) == allowed


def _origin_of(url: str) -> str | None:
    """``scheme://host[:port]`` of ``url``, lower-cased, default port left out."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
    if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
        host = f"{host}:{port}"
    return f"{parts.scheme}://{host}"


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
        # The caller's Host only travels as a header: in the base URL, one that
        # holds "/" or "?" would change the path of every call.
        # No timeout here: ASGITransport ignores it. _call_tool bounds the call.
        async with httpx.AsyncClient(transport=transport, base_url="http://bambuddy", headers=self._headers) as client:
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
        # Clients send null for an argument they leave out.
        arguments = {name: value for name, value in arguments.items() if value is not None}
        check_arguments(tool.input_schema, arguments)
        path = tool.path
        for name in tool.path_params:
            value = str(arguments[name])
            if "/" in value and name not in tool.slash_params:
                raise InvalidArguments(f"path parameter '{name}' may not contain '/'")
            # "." and ".." segments would be resolved away by the URL and so
            # reach a different route than the tool's own.
            if any(part in (".", "..") for part in value.split("/")):
                raise InvalidArguments(f"path parameter '{name}' may not contain '.' or '..' segments")
            safe = "/" if name in tool.slash_params else ""
            path = path.replace("{" + name + "}", quote(value, safe=safe))
        if not tool.routes_to_itself(self._app, unquote(path)):
            raise InvalidArguments("the path parameters do not fit this tool's route")
        params = []
        for name in tool.query_params:
            value = arguments.get(name)
            if value is None:
                continue
            values = value if isinstance(value, list) else [value]
            params.extend((name, _query_value(v)) for v in values)
        body = arguments.get(tool.body_arg) if tool.body_arg else None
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


__all__ = [
    "MCP_PATH",
    "SETTING_KEY",
    "InvalidArguments",
    "MCPEndpoint",
    "RestCaller",
    "install_mcp_endpoint",
    "origin_allowed",
    "to_tool_result",
]
