"""MCP tools generated from Bambuddy's REST routes.

Each API route an API key may use becomes one tool. The tool's input schema is
the route's path and query parameters plus its JSON body, taken from the
OpenAPI document FastAPI already builds, and a call is sent back to the route
itself (see ``endpoint.py``), so nothing here decides who may do what.

What is decided here:

* which routes become tools: only those guarded by at least one permission an
  API key can hold. Administrative routes, sign-in and key management, the
  webhook and device protocols, token links, streams and file uploads stay out.
* the MCP annotations every tool carries, so a client can tell a status read
  from a print cancel: reads are ``readOnlyHint``; anything that moves, heats
  or starts the printer, or that may dispatch a print, is destructive.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute
from mcp_types import ToolAnnotations
from starlette.responses import StreamingResponse

from backend.app.core.auth import _required_apikey_scopes
from backend.app.core.config import settings as app_settings
from backend.app.core.permissions import Permission

_PERMISSION_VALUES = frozenset(p.value for p in Permission)

# First path segment after the API prefix that never becomes a tool. These are
# sign-in, identity and key management, machine-to-machine protocols (webhook,
# SpoolBuddy devices, connected-app OAuth), and instance administration. Most
# are admin-only already; listing them keeps them out even when auth is off.
EXCLUDED_SEGMENTS = frozenset(
    {
        "api-keys",
        "auth",
        "bug-report",
        "camwall",
        "connect",
        "discovery",
        "github-backup",
        "groups",
        "local-backup",
        "metrics",
        "overlay-branding",
        "sponsor-prompt",
        "spoolbuddy",
        "support",
        "system",
        "updates",
        "users",
        "virtual-printers",
        "webhook",
    }
)

# Routes whose work happens on a service outside Bambuddy (Bambu Cloud,
# MakerWorld, Spoolman, Home Assistant, notification providers, ...).
OPEN_WORLD_SEGMENTS = frozenset(
    {
        "cloud",
        "firmware",
        "ha-sensors",
        "location-ha-sensors",
        "makerworld",
        "manyfold",
        "notifications",
        "obico",
        "octoeverywhere",
        "orca-cloud",
        "spoolman",
        "threedfp",
    }
)

# Permissions whose use has an effect on a physical printer or what it prints:
# every ``can_control_printer`` permission, plus queueing and reprinting, since a
# job queued "as soon as possible" is dispatched to the printer straight away.
_PRINTER_EFFECT_PERMISSIONS = frozenset(
    {
        Permission.PRINTERS_CONTROL.value,
        Permission.PRINTERS_FILES.value,
        Permission.PRINTERS_AMS_RFID.value,
        Permission.PRINTERS_CLEAR_PLATE.value,
        Permission.SMART_PLUGS_CONTROL.value,
        Permission.QUEUE_CREATE.value,
        Permission.QUEUE_START_UNREVIEWED.value,
        Permission.ARCHIVES_REPRINT_OWN.value,
        Permission.ARCHIVES_REPRINT_ALL.value,
        Permission.PIPELINES_RUN.value,
    }
)

# A non-GET route whose path names one of these is a printer action even when
# its permission says otherwise (firmware upload, G-code, print control, motion).
_PRINTER_ACTION_PATH = re.compile(
    r"/(firmware|gcode|print|reprint|start|stop|pause|resume|cancel|abort|skip-objects|home|jog|"
    r"temperature|fan|calibrat\w*|reboot|restart)(/|$)",
    re.IGNORECASE,
)

# POST routes named like this only add something new (or compute a preview)
# and change nothing that exists, so they are not destructive.
_ADDITIVE_NAME = re.compile(
    r"^(create|add|upload|import|duplicate|preview|render|calculate|check|test|resolve|diagnose)_"
)

_MAX_DESCRIPTION = 1200


@dataclass(frozen=True)
class RouteTool:
    """One REST route exposed as an MCP tool."""

    name: str
    title: str
    description: str
    method: str
    path: str
    input_schema: dict[str, Any]
    annotations: ToolAnnotations
    permissions: frozenset[str]
    path_params: tuple[str, ...] = ()
    query_params: tuple[str, ...] = ()
    body_arg: str | None = None
    body_required: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def visible_to(self, permissions: frozenset[str] | None) -> bool:
        """Whether a caller holding ``permissions`` gets this tool listed.

        ``None`` means auth is off, where every route is open. Listing only
        hides tools a key cannot use; the route still checks every call.
        """
        return permissions is None or bool(self.permissions & permissions)


def route_permissions(route: APIRoute) -> tuple[frozenset[str], bool]:
    """The permissions a route's dependencies check, and whether one is admin-only.

    The permission dependencies in ``core.auth`` are closures over the
    permissions they were made with, so the values are read from the closure
    cells of every dependency (and of the functions those close over).
    """
    found: set[str] = set()
    admin = False
    seen: set[int] = set()

    def visit(fn: Any, depth: int) -> None:
        nonlocal admin
        if fn is None or depth > 4 or id(fn) in seen:
            return
        seen.add(id(fn))
        if getattr(fn, "__qualname__", "").startswith("require_admin_if_auth_enabled."):
            admin = True
        for cell in getattr(fn, "__closure__", None) or ():
            try:
                value = cell.cell_contents
            except ValueError:
                continue
            items = value if isinstance(value, list | tuple | set | frozenset) else (value,)
            for item in items:
                if isinstance(item, str):
                    if item in _PERMISSION_VALUES:
                        found.add(str(item))
                elif inspect.isfunction(item):
                    visit(item, depth + 1)

    stack = [route.dependant]
    while stack:
        dependant = stack.pop()
        visit(dependant.call, 0)
        stack.extend(dependant.dependencies)
    return frozenset(found), admin


def _api_key_usable(permissions: Iterable[str]) -> frozenset[str]:
    """The subset of ``permissions`` an API key can be granted at all."""
    return frozenset(p for p in permissions if _required_apikey_scopes(p))


def annotate(route: APIRoute, method: str, permissions: frozenset[str], title: str) -> ToolAnnotations:
    """MCP annotations for one route.

    Reads are read-only and say nothing about idempotence (the hint only means
    something for tools that change state). Printer effects are destructive and
    never idempotent; deletes and PUTs are destructive and idempotent; other
    writes are destructive unless their name says they only add something.
    """
    segment = _segment(route.path)
    open_world = segment in OPEN_WORLD_SEGMENTS or "filamentcolors" in route.path
    if method == "GET":
        return ToolAnnotations(title=title, read_only_hint=True, destructive_hint=False, open_world_hint=open_world)
    printer_effect = bool(permissions & _PRINTER_EFFECT_PERMISSIONS) or bool(_PRINTER_ACTION_PATH.search(route.path))
    if printer_effect:
        destructive, idempotent = True, False
    elif method in ("DELETE", "PUT"):
        destructive, idempotent = True, True
    elif method == "POST" and _ADDITIVE_NAME.match(route.name):
        destructive, idempotent = False, False
    else:
        destructive, idempotent = True, False
    return ToolAnnotations(
        title=title,
        read_only_hint=False,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=open_world,
    )


def _segment(path: str) -> str:
    rest = path.removeprefix(app_settings.api_prefix).lstrip("/")
    return rest.split("/", 1)[0]


def _title(route: APIRoute) -> str:
    if route.summary:
        return route.summary
    return route.name.replace("_", " ").strip().capitalize()


def _description(route: APIRoute, method: str) -> str:
    """The first paragraph of the route's docstring, and the call it makes."""
    text = inspect.cleandoc(route.description or "")
    first = text.split("\n\n", 1)[0].replace("\n", " ").strip()
    if len(first) > _MAX_DESCRIPTION:
        first = first[: _MAX_DESCRIPTION - 3].rstrip() + "..."
    call = f"{method} {route.path}"
    return f"{first}\n\n{call}" if first else call


def _rewrite_refs(node: Any, refs: set[str]) -> Any:
    """Point ``#/components/schemas/X`` refs at ``#/$defs/X``, noting each X."""
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#/components/schemas/"):
                name = value.rsplit("/", 1)[1]
                refs.add(name)
                out[key] = f"#/$defs/{name}"
            else:
                out[key] = _rewrite_refs(value, refs)
        return out
    if isinstance(node, list):
        return [_rewrite_refs(item, refs) for item in node]
    return node


def _defs_for(refs: set[str], components: dict[str, Any]) -> dict[str, Any]:
    """Every component schema in ``refs``, and those they refer to in turn."""
    defs: dict[str, Any] = {}
    pending = sorted(refs)
    while pending:
        name = pending.pop()
        if name in defs or name not in components:
            continue
        more: set[str] = set()
        defs[name] = _rewrite_refs(components[name], more)
        pending.extend(sorted(more - defs.keys()))
    return defs


def _build_tool(
    route: APIRoute, method: str, operation: dict[str, Any], components: dict[str, Any], name: str
) -> RouteTool | None:
    permissions, admin = route_permissions(route)
    usable = _api_key_usable(permissions)
    if admin or not usable:
        return None

    refs: set[str] = set()
    properties: dict[str, Any] = {}
    required: list[str] = []
    path_params: list[str] = []
    query_params: list[str] = []
    for param in operation.get("parameters", []):
        where = param.get("in")
        if where not in ("path", "query"):
            continue  # headers (X-API-Key) and cookies come from the caller
        schema = _rewrite_refs(dict(param.get("schema", {})), refs)
        if param.get("description") and "description" not in schema:
            schema["description"] = param["description"]
        properties[param["name"]] = schema
        if where == "path" or param.get("required"):
            required.append(param["name"])
        (path_params if where == "path" else query_params).append(param["name"])

    body_arg: str | None = None
    body_required = False
    request_body = operation.get("requestBody")
    if request_body:
        content = request_body.get("content", {})
        if "application/json" not in content:
            return None  # file uploads and forms cannot be passed as tool arguments
        body_arg = "body" if "body" not in properties else "request_body"
        body_schema = _rewrite_refs(dict(content["application/json"].get("schema", {})), refs)
        body_schema.setdefault("description", "JSON request body")
        properties[body_arg] = body_schema
        body_required = bool(request_body.get("required"))
        if body_required:
            required.append(body_arg)

    input_schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        input_schema["required"] = required
    defs = _defs_for(refs, components)
    if defs:
        input_schema["$defs"] = defs

    title = _title(route)
    return RouteTool(
        name=name,
        title=title,
        description=_description(route, method),
        method=method,
        path=route.path,
        input_schema=input_schema,
        annotations=annotate(route, method, permissions, title),
        permissions=usable,
        path_params=tuple(path_params),
        query_params=tuple(query_params),
        body_arg=body_arg,
        body_required=body_required,
    )


def _exposable(route: APIRoute) -> bool:
    if not route.path.startswith(app_settings.api_prefix + "/"):
        return False
    if _segment(route.path) in EXCLUDED_SEGMENTS:
        return False
    if "{token}" in route.path or "/stream" in route.path or "/dl/" in route.path:
        return False
    response_class = getattr(route.response_class, "value", route.response_class)
    return not (inspect.isclass(response_class) and issubclass(response_class, StreamingResponse))


def _tool_name(route: APIRoute, method: str, taken: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_]", "_", route.name)[:60] or "call"
    candidates = [base, f"{_segment(route.path).replace('-', '_')}_{base}", f"{base}_{method.lower()}"]
    for candidate in candidates:
        if candidate not in taken:
            return candidate
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


def build_route_tools(app: FastAPI, reserved: Iterable[str] = ()) -> list[RouteTool]:
    """One tool per exposable route and method of ``app``, in route order."""
    spec = app.openapi()
    components = spec.get("components", {}).get("schemas", {})
    taken = set(reserved)
    seen: set[tuple[str, str]] = set()
    tools: list[RouteTool] = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema or not _exposable(route):
            continue
        operations = spec.get("paths", {}).get(route.path_format, {})
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            operation = operations.get(method.lower())
            # Some routes are registered with and without a trailing slash.
            key = (method, route.path_format.rstrip("/"))
            if operation is None or key in seen:
                continue
            seen.add(key)
            tool = _build_tool(route, method, operation, components, _tool_name(route, method, taken))
            if tool is not None:
                taken.add(tool.name)
                tools.append(tool)
    return tools
