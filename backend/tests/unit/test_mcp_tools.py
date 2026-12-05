"""The MCP tools generated from the REST routes (#3818).

Every tool must tell a client what it does to the world: explicit
readOnlyHint, destructiveHint and openWorldHint on every tool, idempotentHint
only where a tool changes something, and printer control always destructive.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.routing import APIRoute
from starlette.responses import Response

from backend.app.core.auth import _required_apikey_scopes
from backend.app.core.permissions import Permission
from backend.app.main import app
from backend.app.mcp_server.endpoint import RestCaller, origin_allowed, to_tool_result
from backend.app.mcp_server.summaries import SUMMARY_TOOLS
from backend.app.mcp_server.tools import (
    EXCLUDED_SEGMENTS,
    InvalidArguments,
    build_route_tools,
    route_permissions,
)

pytestmark = pytest.mark.unit

TOOLS = build_route_tools(app, reserved={tool.name for tool in SUMMARY_TOOLS})
BY_NAME = {tool.name: tool for tool in TOOLS}
ALL_ANNOTATED = [(tool.name, tool.annotations) for tool in TOOLS] + [
    (tool.name, tool.annotations) for tool in SUMMARY_TOOLS
]

PRINTER_CONTROL = {
    "stop_print",
    "pause_print",
    "resume_print",
    "skip_objects",
    "set_nozzle_temperature",
    "set_bed_temperature",
    "set_chamber_temperature",
    "set_fan_speed",
    "home_axes",
    "xy_jog",
    "bed_jog",
    "extruder_jog",
    "ams_load",
    "ams_unload",
    "start_calibration",
    "print_library_file",
    "reprint_archive",
    "add_to_queue",
    "start_queue_item",
    "control_smart_plug",
}


def test_there_are_tools():
    assert len(TOOLS) > 100
    assert {"list_printers", "get_printer_status", "list_queue", "stop_print"} <= BY_NAME.keys()


@pytest.mark.parametrize(("name", "annotations"), ALL_ANNOTATED, ids=[n for n, _ in ALL_ANNOTATED])
def test_every_tool_has_explicit_hints(name, annotations):
    assert annotations.read_only_hint is not None
    assert annotations.destructive_hint is not None
    assert annotations.open_world_hint is not None
    if annotations.read_only_hint:
        # idempotentHint means nothing for a tool that changes nothing
        assert annotations.idempotent_hint is None
        assert annotations.destructive_hint is False
    else:
        assert annotations.idempotent_hint is not None


def test_reads_are_read_only_and_writes_are_not():
    for tool in TOOLS:
        assert tool.annotations.read_only_hint is (tool.method == "GET"), tool.name


def test_deletes_are_destructive():
    for tool in TOOLS:
        if tool.method == "DELETE":
            assert tool.annotations.destructive_hint is True, tool.name


@pytest.mark.parametrize("name", sorted(PRINTER_CONTROL))
def test_printer_control_is_destructive_and_never_idempotent(name):
    annotations = BY_NAME[name].annotations
    assert annotations.read_only_hint is False
    assert annotations.destructive_hint is True
    assert annotations.idempotent_hint is False


def test_every_write_needing_printer_control_is_destructive():
    for tool in TOOLS:
        if tool.method != "GET" and Permission.PRINTERS_CONTROL.value in tool.permissions:
            assert tool.annotations.destructive_hint is True, tool.name
            assert tool.annotations.idempotent_hint is False, tool.name


def test_a_create_only_adds():
    annotations = BY_NAME["create_project"].annotations
    assert annotations.destructive_hint is False
    assert annotations.idempotent_hint is False


def test_external_services_are_open_world():
    assert BY_NAME["spoolman_create_spool"].annotations.open_world_hint is True
    assert BY_NAME["list_printers"].annotations.open_world_hint is False


def test_names_are_unique_and_valid():
    names = [tool.name for tool in TOOLS] + [tool.name for tool in SUMMARY_TOOLS]
    assert len(names) == len(set(names))
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_]{1,64}", name), name


def test_only_routes_an_api_key_can_use_become_tools():
    for tool in TOOLS:
        assert tool.permissions, tool.name
        assert all(_required_apikey_scopes(p) for p in tool.permissions), tool.name


def test_identity_and_admin_routes_are_left_out():
    for tool in TOOLS:
        segment = tool.path.split("/")[3]
        assert segment not in EXCLUDED_SEGMENTS, tool.name
        assert "{token}" not in tool.path, tool.name


def test_uploads_are_left_out():
    uploads = [r for r in app.routes if isinstance(r, APIRoute) and r.name.startswith("upload_")]
    assert uploads
    for upload in uploads:
        assert not any(tool.path == upload.path and tool.method in upload.methods for tool in TOOLS), upload.name


def test_route_permissions_reads_the_dependency_closures():
    stop = next(r for r in app.routes if isinstance(r, APIRoute) and r.name == "stop_print")
    permissions, admin = route_permissions(stop)
    assert Permission.PRINTERS_CONTROL.value in permissions
    assert admin is False


def test_input_schemas_are_objects_with_resolvable_refs():
    for tool in TOOLS:
        schema = tool.input_schema
        assert schema["type"] == "object"
        for name in tool.path_params:
            assert name in schema["required"], tool.name
        defs = schema.get("$defs", {})
        for ref in re.findall(r'"\$ref": "#/\$defs/([^"]+)"', json.dumps(schema)):
            assert ref in defs, (tool.name, ref)
        assert "#/components/" not in json.dumps(schema), tool.name


def test_visibility_follows_the_callers_permissions():
    stop = BY_NAME["stop_print"]
    assert stop.visible_to(None)
    assert not stop.visible_to(frozenset({Permission.PRINTERS_READ.value}))
    assert stop.visible_to(frozenset({Permission.PRINTERS_CONTROL.value}))


class TestToolResult:
    def test_error_status_is_an_error_result(self):
        result = to_tool_result(httpx.Response(403, json={"detail": "API key does not have 'can_queue' permission"}))
        assert result.is_error
        assert result.content[0].text == "HTTP 403: API key does not have 'can_queue' permission"

    def test_json_is_returned_as_text(self):
        result = to_tool_result(httpx.Response(200, json={"a": 1}))
        assert not result.is_error
        assert result.content[0].text == '{"a":1}'

    def test_images_are_image_content(self):
        result = to_tool_result(httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"}))
        assert result.content[0].type == "image"
        assert result.content[0].mime_type == "image/png"

    def test_other_binaries_are_described(self):
        response = httpx.Response(200, content=b"PK\x03\x04", headers={"content-type": "application/zip"})
        assert "4 bytes of application/zip" in to_tool_result(response).content[0].text

    def test_empty_success(self):
        assert to_tool_result(httpx.Response(204)).content[0].text == "Done (HTTP 204)."


# -- a small app for the rules that the real routes cannot pin down ---------


def _needs(permission: Permission):
    """A dependency that names its permission in a closure, as core.auth's do."""

    def check() -> str:
        return permission.value

    return Depends(check)


def _png_response() -> Response:
    return Response(content=b"\x89PNG", media_type="image/png")


def _small_app() -> FastAPI:
    small = FastAPI()
    read = _needs(Permission.ARCHIVES_READ_ALL)

    @small.get("/api/v1/archives/{archive_id}/meta")
    async def get_meta(archive_id: int, _: str = read) -> dict:
        return {"id": archive_id}

    @small.get("/api/v1/archives/{archive_id}/file")
    async def send_file(archive_id: int, _: str = read):
        return FileResponse(__file__)

    @small.get("/api/v1/archives/{archive_id}/stream", response_class=StreamingResponse)
    async def send_stream(archive_id: int, _: str = read):
        return StreamingResponse(iter([b"x"]))

    @small.get("/api/v1/archives/{archive_id}/csv", responses={200: {"content": {"text/csv": {}}}})
    async def send_csv(archive_id: int, _: str = read):
        return {"declared": "text/csv"}

    @small.get("/api/v1/archives/{archive_id}/picture")
    async def send_picture(archive_id: int, _: str = read):
        return _png_response()  # the file comes from a helper

    @small.get("/api/v1/archives/{archive_id}/image/{image_path:path}")
    async def get_image_info(archive_id: int, image_path: str, _: str = read) -> dict:
        return {"image_path": image_path}

    @small.get("/api/v1/archives/{archive_id}/off")
    @small.post("/api/v1/archives/{archive_id}/off")
    async def switch_off(archive_id: int, _: str = read) -> dict:
        return {"off": archive_id}

    @small.get("/api/v1/profiles/summary")
    async def get_profile_summary(_: str = read) -> dict:
        return {"route": "summary"}

    @small.get("/api/v1/profiles/{profile_id}")
    async def get_profile(profile_id: str, _: str = read) -> dict:
        return {"profile_id": profile_id}

    @small.get("/api/v1/profiles/{profile_id}/host")
    async def get_host(profile_id: str, request: Request, _: str = read) -> dict:
        return {"host": request.headers["host"], "path": request.scope["path"]}

    return small


SMALL = _small_app()
SMALL_TOOLS = {tool.name: tool for tool in build_route_tools(SMALL)}


class TestRouteErrors:
    """#1: a route's exception text never reaches the client (see the endpoint test)."""

    def test_invalid_arguments_is_not_a_value_error(self):
        # Route code raising ValueError must not pass as the caller's mistake,
        # which is reported with its text.
        assert not issubclass(InvalidArguments, ValueError)


class TestAdditiveNames:
    """#2: a create/add name makes a write additive only if it touches nothing else."""

    @pytest.mark.parametrize(
        "name",
        [
            "create_spool_from_slot",
            "add_archives_to_project",
            "add_queue_items_to_project",
            "add_variant_group_member",
            "create_variant_group",
            "import_project",
            "diagnose_camera_route",
            "test_external_camera",
        ],
    )
    def test_routes_that_reach_a_printer_or_change_rows_are_destructive(self, name):
        annotations = BY_NAME[name].annotations
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is True
        assert annotations.idempotent_hint is False

    def test_no_additive_tool_names_a_printer_or_a_list_of_rows(self):
        additive = [t for t in TOOLS if t.annotations.read_only_hint is False and not t.annotations.destructive_hint]
        assert additive
        for tool in additive:
            arguments = set(tool.input_schema["properties"])
            assert "printer_id" not in arguments, tool.name
            body = tool.input_schema["properties"].get(tool.body_arg or "", {})
            ref = body.get("$ref", "").rsplit("/", 1)[-1]
            fields = tool.input_schema.get("$defs", {}).get(ref, body).get("properties", {})
            assert not [f for f in fields if f.endswith("_ids") or f == "printer_id"], tool.name

    def test_plain_creates_stay_additive(self):
        for name in ("create_project", "create_location", "create_tag"):
            assert BY_NAME[name].annotations.destructive_hint is False, name


class TestFileRoutes:
    """#3: routes that answer with a file are not tools."""

    @pytest.mark.parametrize(
        "name",
        [
            "get_timelapse",
            "get_run_timelapse",
            "download_archive",
            "download_archive_with_filename",
            "download_source_3mf",
            "download_f3d",
            "download_file",
            "download_printer_file",
            "download_printer_files_as_zip",
            "export_archives",
            "export_stats",
            "export_spools_csv",
            "export_project",
            "export_maintenance_log",
            "export_printer_maintenance_log",
            "get_thumbnail",
            "render_local_inventory_labels",
            "render_project_labels",
            "get_project_image",
        ],
    )
    def test_known_file_routes_are_left_out(self, name):
        routes = [r for r in app.routes if isinstance(r, APIRoute) and r.name == name]
        assert routes, name
        for route in routes:
            assert not [t for t in TOOLS if t.path == route.path_format and t.method in route.methods], name

    @pytest.mark.parametrize("name", ["send_file", "send_stream", "send_csv", "send_picture"])
    def test_files_are_found_by_response_class_media_type_and_code(self, name):
        assert name not in SMALL_TOOLS
        assert "get_meta" in SMALL_TOOLS


class TestTokenLinks:
    """#4: routes that hand out a token or a signed link are not tools."""

    @pytest.mark.parametrize(
        "name",
        [
            "create_archive_slicer_token",
            "create_archive_media_download_token",
            "create_source_slicer_token",
            "create_library_slicer_token",
            "set_token",
        ],
    )
    def test_token_routes_are_left_out(self, name):
        assert any(isinstance(r, APIRoute) and r.name == name for r in app.routes), name
        assert name not in BY_NAME

    def test_no_tool_is_a_token_route(self):
        for tool in TOOLS:
            assert "token" not in tool.name, tool.name
            assert not any(part == "token" or part.endswith("-token") for part in tool.path.split("/")), tool.name


class TestWriteAliases:
    """#6: a GET that is the same endpoint as a write is not a read-only tool."""

    def test_the_camera_stop_get_alias_is_left_out(self):
        stops = [t for t in TOOLS if t.path.endswith("/camera/stop")]
        assert [t.method for t in stops] == ["POST"]
        assert stops[0].annotations.read_only_hint is False

    def test_no_read_only_tool_shares_its_endpoint_with_a_write(self):
        api_routes = [r for r in app.routes if isinstance(r, APIRoute)]
        for tool in TOOLS:
            if not tool.annotations.read_only_hint:
                continue
            for route in [r for r in api_routes if r.path_format == tool.path and "GET" in r.methods]:
                same = [o for o in api_routes if o.endpoint is route.endpoint and o.path_format == tool.path]
                assert all(not o.methods - {"GET", "HEAD", "OPTIONS"} for o in same), tool.name

    def test_found_in_any_app(self):
        assert [t.method for t in SMALL_TOOLS.values() if t.path.endswith("/off")] == ["POST"]


class TestPathConverters:
    """#7: paths come from route.path_format, so "{name:path}" routes work."""

    def test_the_path_has_no_converter(self):
        tool = SMALL_TOOLS["get_image_info"]
        assert tool.path == "/api/v1/archives/{archive_id}/image/{image_path}"
        assert tool.slash_params == ("image_path",)

    async def test_a_path_value_keeps_its_slashes(self):
        tool = SMALL_TOOLS["get_image_info"]
        caller = RestCaller(SMALL, {}, ("127.0.0.1", 0))
        result = await caller.call_tool(tool, {"archive_id": 3, "image_path": "Auxiliaries/Model Pictures/a.png"})
        assert not result.is_error
        assert json.loads(result.content[0].text) == {"image_path": "Auxiliaries/Model Pictures/a.png"}

    @pytest.mark.parametrize("value", ["..", "a/../../off", "./x"])
    async def test_dot_segments_cannot_reach_another_route(self, value):
        tool = SMALL_TOOLS["get_image_info"]
        caller = RestCaller(SMALL, {}, ("127.0.0.1", 0))
        with pytest.raises(InvalidArguments):
            await caller.call_tool(tool, {"archive_id": 3, "image_path": value})

    async def test_dot_segments_are_refused_in_plain_path_parameters_too(self):
        caller = RestCaller(SMALL, {}, ("127.0.0.1", 0))
        with pytest.raises(InvalidArguments):
            await caller.call_tool(SMALL_TOOLS["get_meta"], {"archive_id": ".."})


class TestPathArguments:
    """Path arguments cannot leave their own route."""

    @staticmethod
    async def _call(tool, arguments, headers=None):
        return await RestCaller(SMALL, headers or {}, ("127.0.0.1", 0)).call_tool(SMALL_TOOLS[tool], arguments)

    @pytest.mark.parametrize("value", ["3/off", "3%2Foff", "abc"])
    async def test_arguments_must_fit_the_input_schema(self, value):
        with pytest.raises(InvalidArguments, match="archive_id"):
            await self._call("get_meta", {"archive_id": value})

    async def test_a_slash_is_refused_in_a_plain_parameter(self):
        with pytest.raises(InvalidArguments, match="may not contain '/'"):
            await self._call("get_profile", {"profile_id": "x/host"})

    @pytest.mark.parametrize("value", ["summary", ""])
    async def test_a_value_that_spells_another_route_is_refused(self, value):
        with pytest.raises(InvalidArguments, match="do not fit this tool's route"):
            await self._call("get_profile", {"profile_id": value})

    async def test_other_values_reach_the_route(self):
        result = await self._call("get_profile", {"profile_id": "a b%2F?#é"})
        assert json.loads(result.content[0].text) == {"profile_id": "a b%2F?#é"}

    async def test_null_counts_as_left_out(self):
        with pytest.raises(InvalidArguments, match="required"):
            await self._call("get_profile", {"profile_id": None})

    async def test_the_host_header_cannot_change_the_path(self):
        result = await self._call("get_host", {"profile_id": "x"}, {"host": "evil/api/v1/profiles/summary?"})
        assert json.loads(result.content[0].text) == {
            "host": "evil/api/v1/profiles/summary?",
            "path": "/api/v1/profiles/x/host",
        }


class TestCredentials:
    """Signing in to another service, and any password or token, stays out of the tools."""

    @pytest.mark.parametrize(
        "path",
        [
            "/cloud/login",
            "/cloud/verify",
            "/cloud/logout",
            "/orca-cloud/device/start",
            "/orca-cloud/device/poll",
            "/orca-cloud/logout",
            "/threedfp/device/start",
            "/threedfp/device/poll",
            "/threedfp/disconnect",
            "/smart-plugs/test-connection",
            "/smart-plugs/ha/test-connection",
            "/printers/{printer_id}/files/download-job",
            "/printers/{printer_id}/files/download-jobs/{job_id}",
        ],
    )
    def test_left_out(self, path):
        path = f"/api/v1{path}"
        assert any(isinstance(r, APIRoute) and r.path_format == path for r in app.routes), path
        assert not [t.name for t in TOOLS if t.path == path]


class TestPermissionsInHandlers:
    """Routes that check their permission in the handler are tools too."""

    @pytest.mark.parametrize(
        ("path", "permissions"),
        [
            ("/finance/cost-centers/mine", {Permission.QUEUE_CREATE}),
            ("/makerworld/resolve", {Permission.MAKERWORLD_VIEW, Permission.MANYFOLD_VIEW}),
            ("/makerworld/import", {Permission.MAKERWORLD_IMPORT, Permission.MANYFOLD_IMPORT}),
        ],
    )
    def test_listed_for_their_permissions(self, path, permissions):
        (tool,) = [t for t in TOOLS if t.path == f"/api/v1{path}"]
        assert tool.permissions == {p.value for p in permissions}


class TestOrigin:
    """#9: only the configured external URL is a trusted browser origin."""

    @pytest.mark.parametrize(
        ("origin", "external_url", "allowed"),
        [
            ("https://bambuddy.example.com", "https://bambuddy.example.com/", True),
            ("https://Bambuddy.Example.com", "https://bambuddy.example.com", True),
            ("https://bambuddy.example.com:443", "https://bambuddy.example.com", True),
            ("http://192.0.2.5:8000", "http://192.0.2.5:8000/bambuddy", True),
            ("https://evil.example", "https://bambuddy.example.com", False),
            ("http://bambuddy.example.com", "https://bambuddy.example.com", False),
            ("https://bambuddy.example.com:8443", "https://bambuddy.example.com", False),
            ("null", "https://bambuddy.example.com", False),
            ("https://bambuddy.example.com", "", False),
            ("https://bambuddy.example.com", None, False),
        ],
    )
    def test_origin_allowed(self, origin, external_url, allowed):
        assert origin_allowed(origin, external_url) is allowed
