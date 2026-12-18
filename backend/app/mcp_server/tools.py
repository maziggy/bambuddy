"""MCP tools generated from Bambuddy's REST routes.

Each API route an API key may use becomes one tool. The tool's input schema is
the route's path and query parameters plus its JSON body, taken from the
OpenAPI document FastAPI already builds, and a call is sent back to the route
itself (see ``endpoint.py``), so nothing here decides who may do what.

What is decided here:

* which routes become tools: only those guarded by at least one permission an
  API key can hold. Administrative routes, sign-in (to Bambuddy or to another
  service) and key management, the webhook and device protocols, token links,
  streams, file uploads, routes that return files, routes that take a password
  or token, and GET aliases of write routes stay out.
* the MCP annotations every tool carries, so a client can tell a status read
  from a print cancel: reads are ``readOnlyHint``; anything that moves, heats
  or starts the printer, or that may dispatch a print, is destructive. A POST
  named like a create counts as additive only when it neither reaches a
  printer nor changes rows that already exist.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import fastapi.routing as fastapi_routing
from fastapi import FastAPI
from fastapi.routing import APIRoute
from jsonschema import Draft202012Validator
from mcp_types import ToolAnnotations
from starlette.responses import FileResponse, StreamingResponse
from starlette.routing import Match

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

# Signing in to and out of a service outside Bambuddy: Bambu Cloud takes the
# password and the 2FA code, Orca Cloud and 3DFP have device sign-in flows.
_SIGN_IN_PATH = re.compile(
    r"^(cloud/(login|verify|logout)|orca-cloud/(device/.+|logout)|threedfp/(device/.+|disconnect))$"
)

# A body field or parameter that holds a credential. Connection tests take one.
_CREDENTIAL_FIELD = re.compile(r"(^|_)(password|token|secret|api_key)$")

# Routes that check their permission in the handler, so that no dependency
# shows it: the permissions any one of which lets a key use them. Finance takes
# queue:create from a key; the MakerWorld routes check the permission of the
# provider the pasted URL or source type belongs to.
_PERMISSIONS_IN_HANDLER = {
    "finance/cost-centers/mine": frozenset({Permission.QUEUE_CREATE.value}),
    "makerworld/resolve": frozenset({Permission.MAKERWORLD_VIEW.value, Permission.MANYFOLD_VIEW.value}),
    "makerworld/import": frozenset({Permission.MAKERWORLD_IMPORT.value, Permission.MANYFOLD_IMPORT.value}),
}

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

# POST routes named like an add that still change rows which already exist:
# they move archives or queue items into a project, library files into a
# variant group, or an existing library folder onto the imported project. The ``*_ids`` rule in ``_changes_existing_rows`` finds the
# first two as well; the variant group routes take their files in nested
# objects, so they are named here.
_CHANGES_EXISTING_ROWS = frozenset(
    {
        "add_archives_to_project",
        "add_queue_items_to_project",
        "add_variant_group_member",
        "create_variant_group",
        "import_project",
    }
)

# Code that talks to a printer goes through the connection manager. Reading
# its cached state (get_status, get_model, is_...) does not reach the printer;
# anything else, get_client (the MQTT client that sends commands) above all,
# may.
_PRINTER_CALL = re.compile(
    r"\bprinter_manager\.(?!(?:get_status|get_all_statuses|get_model|get_printer|get_current_print_user"
    r"|get_drying_targets|get_logs|get_ca_certificate_info|is_\w+|ACTIVE_PRINT_STATES)\b)\w+"
)

# A file in the response: FileResponse / StreamingResponse (also as an alias
# such as FastAPIFileResponse), or a plain Response built with a media type.
_FILE_RESPONSE = re.compile(
    r"\b\w*(?:FileResponse|StreamingResponse)\(|\bResponse\((?:[^()]|\([^()]*\))*?media_type\s*=",
    re.DOTALL,
)

# Routes that return files whose code does not show it (it comes from another
# package). The generic checks in ``_returns_file`` find every other one.
_FILE_ROUTE_NAME = re.compile(r"^(download|export)_")

# A path segment that hands out a token or a signed link (slicer and media
# download tokens, a Bambu Cloud token): never something to give a model.
_TOKEN_SEGMENT = re.compile(r"^(token|.+-token|\{token\})$")

_MAX_DESCRIPTION = 1200


class InvalidArguments(Exception):
    """The arguments do not fit the tool; the message is for the caller."""


def check_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """Raise ``InvalidArguments`` unless ``arguments`` fit the tool's input schema.

    The SDK does not check them.
    """
    errors = sorted(Draft202012Validator(schema).iter_errors(arguments), key=lambda e: [str(p) for p in e.path])
    if errors:
        where = ".".join(str(part) for part in errors[0].path)
        raise InvalidArguments(f"{where}: {errors[0].message}" if where else errors[0].message)


@dataclass(frozen=True)
class RouteTool:
    """One REST route exposed as an MCP tool."""

    name: str
    title: str
    description: str
    method: str
    path: str  # route.path_format: "{name}" placeholders, converters removed
    input_schema: dict[str, Any]
    annotations: ToolAnnotations
    permissions: frozenset[str]
    path_params: tuple[str, ...] = ()
    # Path parameters declared as "{name:path}", whose value may hold "/".
    slash_params: tuple[str, ...] = ()
    query_params: tuple[str, ...] = ()
    body_arg: str | None = None
    body_required: bool = False
    endpoint: Any = None
    extra: dict[str, Any] = field(default_factory=dict)

    def visible_to(self, permissions: frozenset[str] | None) -> bool:
        """Whether a caller holding ``permissions`` gets this tool listed.

        ``None`` means auth is off, where every route is open. Listing only
        hides tools a key cannot use; the route still checks every call.
        """
        return permissions is None or bool(self.permissions & permissions)

    def routes_to_itself(self, app: FastAPI, path: str) -> bool:
        """Whether ``path`` (decoded) is served by this tool's own route.

        A path argument could otherwise spell a neighbouring route, whose
        annotations and exclusions are not this tool's.
        """
        scope = {"type": "http", "method": self.method, "path": path, "root_path": "", "headers": []}
        for route in _route_contexts(app):
            if route.matches(scope)[0] is Match.FULL:
                return getattr(route, "endpoint", None) is self.endpoint
        return False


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


def annotate(
    route: APIRoute,
    method: str,
    permissions: frozenset[str],
    title: str,
    arguments: Iterable[str] = (),
    body_fields: Iterable[str] = (),
) -> ToolAnnotations:
    """MCP annotations for one route.

    Reads are read-only and say nothing about idempotence (the hint only means
    something for tools that change state). Printer effects are destructive and
    never idempotent; deletes and PUTs are destructive and idempotent; other
    writes are destructive unless their name says they only add something and
    they neither reach a printer nor change rows that already exist.
    ``arguments`` are the route's path and query parameters, ``body_fields``
    the top-level fields of its JSON body.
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
    elif (
        method == "POST"
        and _ADDITIVE_NAME.match(route.name)
        and not _reaches_printer(route, [*arguments, *body_fields])
        and not _changes_existing_rows(route, body_fields)
    ):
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


def _reaches_printer(route: APIRoute, fields: Iterable[str]) -> bool:
    """Whether a route may act on a printer: it names one, or its code calls one.

    ``create_spool_from_slot`` is the case in point: a create by name, it also
    rebinds the AMS slot and sends the printer a calibration selection.
    """
    if "printer_id" in fields or "printer_ids" in fields:
        return True
    return any(_PRINTER_CALL.search(source) for source in _sources(route.endpoint))


def _changes_existing_rows(route: APIRoute, body_fields: Iterable[str]) -> bool:
    """Whether an add changes rows that exist already rather than only adding.

    A body listing existing rows by id (``archive_ids``, ``queue_item_ids``)
    is a request to do something to those rows.
    """
    return route.name in _CHANGES_EXISTING_ROWS or any(f.endswith("_ids") for f in body_fields)


def _sources(fn: Any, depth: int = 0, seen: set[int] | None = None) -> Iterable[str]:
    """The source of ``fn`` and of the Bambuddy functions it calls, two levels deep.

    Used to see what a route does where its name and permissions do not say
    it: whether it talks to a printer, and whether it answers with a file.
    """
    seen = set() if seen is None else seen
    fn = inspect.unwrap(fn)
    if depth > 2 or id(fn) in seen or not inspect.isfunction(fn):
        return
    seen.add(id(fn))
    try:
        source = inspect.getsource(fn)
    except (OSError, TypeError):
        return
    yield source
    namespace = fn.__globals__
    for name in sorted(set(re.findall(r"\b([A-Za-z_]\w*)\(", source))):
        callee = namespace.get(name)
        if inspect.isfunction(callee) and (
            callee.__module__ == fn.__module__ or callee.__module__.startswith("backend.app.")
        ):
            yield from _sources(callee, depth + 1, seen)


def _returns_file(route: APIRoute, operation: dict[str, Any]) -> bool:
    """Whether a route answers with a file (a download, an export, an image).

    The in-process call buffers the whole body, so a timelapse would cost its
    size in memory twice over, to tell the model only "N bytes of video/mp4".
    Checked from the response class, the media types in the OpenAPI document,
    the route's code, and its name.
    """
    response_class = getattr(route.response_class, "value", route.response_class)
    if inspect.isclass(response_class) and issubclass(response_class, FileResponse | StreamingResponse):
        return True
    for code, response in operation.get("responses", {}).items():
        if str(code).startswith("2") and set(response.get("content", {})) - {"application/json"}:
            return True
    if _FILE_ROUTE_NAME.match(route.name):
        return True
    return any(_FILE_RESPONSE.search(source) for source in _sources(route.endpoint))


def _is_write_alias(route: APIRoute, app: FastAPI) -> bool:
    """Whether a GET route is the same endpoint as a write on the same path.

    The camera stop route also answers GET (for ``navigator.sendBeacon``);
    as a read-only tool it would stop camera streams without a confirmation.
    """
    return any(
        other.endpoint is route.endpoint
        and other.path_format == route.path_format
        and bool(other.methods - {"GET", "HEAD", "OPTIONS"})
        for other in _api_routes(app)
    )


def _route_contexts(app: FastAPI) -> Iterable[Any]:
    """Iterate app routes across FastAPI versions with flat or nested routes."""
    iter_contexts = getattr(fastapi_routing, "iter_route_contexts", None)
    if iter_contexts is None:
        return app.routes
    return iter_contexts(app.routes)


def _api_routes(app: FastAPI) -> Iterable[Any]:
    """Yield API routes, retaining effective context for included routers."""
    for route in _route_contexts(app):
        if isinstance(getattr(route, "original_route", route), APIRoute):
            yield route


def _relative(path: str) -> str:
    return path.removeprefix(app_settings.api_prefix).strip("/")


def _segment(path: str) -> str:
    return _relative(path).split("/", 1)[0]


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


def _resolve(schema: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    """``schema`` itself, or the component schema its ``$ref`` points at."""
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        return components.get(ref.rsplit("/", 1)[1], {})
    return schema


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
    app: FastAPI, route: APIRoute, method: str, operation: dict[str, Any], components: dict[str, Any], name: str
) -> RouteTool | None:
    permissions, admin = route_permissions(route)
    permissions |= _PERMISSIONS_IN_HANDLER.get(_relative(route.path), frozenset())
    usable = _api_key_usable(permissions)
    if admin or not usable:
        return None

    if _returns_file(route, operation):
        return None
    if method == "GET" and _is_write_alias(route, app):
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
    body_fields: list[str] = []
    request_body = operation.get("requestBody")
    if request_body:
        content = request_body.get("content", {})
        if "application/json" not in content:
            return None  # file uploads and forms cannot be passed as tool arguments
        body_arg = "body" if "body" not in properties else "request_body"
        raw_body_schema = content["application/json"].get("schema", {})
        body_fields = list(_resolve(raw_body_schema, components).get("properties", {}))
        body_schema = _rewrite_refs(dict(raw_body_schema), refs)
        body_schema.setdefault("description", "JSON request body")
        properties[body_arg] = body_schema
        body_required = bool(request_body.get("required"))
        if body_required:
            required.append(body_arg)

    if any(_CREDENTIAL_FIELD.search(name) for name in [*path_params, *query_params, *body_fields]):
        return None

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
        path=route.path_format,
        input_schema=input_schema,
        annotations=annotate(route, method, permissions, title, [*path_params, *query_params], body_fields),
        permissions=usable,
        path_params=tuple(path_params),
        slash_params=tuple(re.findall(r"\{(\w+):path\}", route.path)),
        query_params=tuple(query_params),
        body_arg=body_arg,
        body_required=body_required,
        endpoint=route.endpoint,
    )


def _exposable(route: APIRoute) -> bool:
    if not route.path.startswith(app_settings.api_prefix + "/"):
        return False
    if _segment(route.path) in EXCLUDED_SEGMENTS:
        return False
    if _SIGN_IN_PATH.match(_relative(route.path)):
        return False
    if "/stream" in route.path or "/dl/" in route.path or "token" in route.name:
        return False
    # A download job carries the token of its unauthenticated /dl/ link.
    if "/download-job" in route.path:
        return False
    return not any(_TOKEN_SEGMENT.match(part) for part in route.path.split("/"))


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
    for route in _api_routes(app):
        if not route.include_in_schema or not _exposable(route):
            continue
        operations = spec.get("paths", {}).get(route.path_format, {})
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            operation = operations.get(method.lower())
            # Some routes are registered with and without a trailing slash.
            key = (method, route.path_format.rstrip("/"))
            if operation is None or key in seen:
                continue
            seen.add(key)
            tool = _build_tool(app, route, method, operation, components, _tool_name(route, method, taken))
            if tool is not None:
                taken.add(tool.name)
                tools.append(tool)
    return tools
