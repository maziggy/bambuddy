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
from fastapi.routing import APIRoute

from backend.app.core.auth import _required_apikey_scopes
from backend.app.core.permissions import Permission
from backend.app.main import app
from backend.app.mcp_server.endpoint import to_tool_result
from backend.app.mcp_server.summaries import SUMMARY_TOOLS
from backend.app.mcp_server.tools import EXCLUDED_SEGMENTS, build_route_tools, route_permissions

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
