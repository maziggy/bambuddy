"""The MCP endpoint at /mcp (#3818).

Off until the mcp_enabled setting is on and refused while auth is off; it takes Bambuddy API
keys, lists only the tools a key can use, and sends every call through the
REST route, so the key's scope flags and printer_ids hold as they do over HTTP.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from backend.app.core.auth import generate_api_key
from backend.app.models.api_key import APIKey
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-11-25",
}


async def _set(db_session, key: str, value: str) -> None:
    row = await db_session.scalar(select(Settings).where(Settings.key == key))
    if row is None:
        db_session.add(Settings(key=key, value=value))
    else:
        row.value = value
    await db_session.commit()


async def _key(db_session, *, printer_ids=None, read=True, queue=False, control=False) -> dict[str, str]:
    full_key, key_hash, key_prefix = generate_api_key()
    db_session.add(
        APIKey(
            name="mcp",
            key_hash=key_hash,
            key_prefix=key_prefix,
            can_read_status=read,
            can_queue=queue,
            can_control_printer=control,
            printer_ids=printer_ids,
        )
    )
    await db_session.commit()
    return {"X-API-Key": full_key}


async def _rpc(client: AsyncClient, method: str, params: dict | None = None, headers: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return await client.post("/mcp", json=body, headers={**MCP_HEADERS, **(headers or {})})


async def _tools(client: AsyncClient, headers: dict | None = None) -> dict[str, dict]:
    response = await _rpc(client, "tools/list", headers=headers)
    assert response.status_code == 200, response.text
    return {tool["name"]: tool for tool in response.json()["result"]["tools"]}


async def _call(client: AsyncClient, name: str, arguments: dict, headers: dict | None = None) -> dict:
    response = await _rpc(client, "tools/call", {"name": name, "arguments": arguments}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]


@pytest.fixture
async def printers(db_session):
    first = Printer(name="Alpha", ip_address="192.0.2.10", serial_number="00M00A3818000001", access_code="12345678")
    second = Printer(name="Beta", ip_address="192.0.2.11", serial_number="00M00A3818000002", access_code="12345678")
    db_session.add_all([first, second])
    await db_session.commit()
    return first, second


@pytest.fixture
async def auth_on(db_session):
    await _set(db_session, "auth_enabled", "true")
    await _set(db_session, "mcp_enabled", "true")


class TestGate:
    async def test_disabled_by_default(self, async_client):
        response = await _rpc(async_client, "tools/list")
        assert response.status_code == 404

    async def test_a_key_is_required_when_auth_is_on(self, async_client, auth_on):
        response = await _rpc(async_client, "tools/list")
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"

    async def test_an_invalid_key_is_refused(self, async_client, auth_on):
        response = await _rpc(async_client, "tools/list", headers={"X-API-Key": "bb_notavalidkey000000000000"})
        assert response.status_code == 401

    async def test_a_signed_in_session_token_is_not_a_key(self, async_client, auth_on):
        response = await _rpc(async_client, "tools/list", headers={"Authorization": "Bearer eyJhbGciOi.x.y"})
        assert response.status_code == 401

    async def test_bearer_key_works_like_x_api_key(self, async_client, db_session, auth_on):
        key = await _key(db_session)
        tools = await _tools(async_client, {"Authorization": f"Bearer {key['X-API-Key']}"})
        assert "printer_overview" in tools

    async def test_a_database_error_in_the_gate_is_503(self, async_client, monkeypatch):
        """#10: like the REST API's key check, not a 500 or a 401."""
        from backend.app.core import database

        class Broken:
            async def __aenter__(self):
                raise OperationalError("SELECT value FROM settings", {}, Exception("database is locked"))

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(database, "async_session", Broken)
        response = await _rpc(async_client, "tools/list")
        assert response.status_code == 503
        assert "SELECT" not in response.text

    async def test_refused_while_auth_is_off(self, async_client, db_session, printers):
        """With auth off the routes give any caller the printers' access codes."""
        await _set(db_session, "mcp_enabled", "true")
        response = await _rpc(async_client, "tools/call", {"name": "list_printers", "arguments": {}})
        assert response.status_code == 403
        assert "12345678" not in response.text
        assert (await _rpc(async_client, "tools/list")).status_code == 403

    async def test_refused_once_auth_is_turned_off(self, async_client, db_session, auth_on):
        key = await _key(db_session)
        assert (await _rpc(async_client, "tools/list", headers=key)).status_code == 200
        from backend.app.core.auth import invalidate_auth_enabled_cache

        await _set(db_session, "auth_enabled", "false")
        invalidate_auth_enabled_cache()  # as the route that turns auth off does
        assert (await _rpc(async_client, "tools/list", headers=key)).status_code == 403


class TestTransport:
    async def test_get_is_405_in_stateless_json_mode(self, async_client, db_session, auth_on):
        """#8: no idle SSE stream for a GET."""
        key = await _key(db_session)
        # Without the 405 the stream stays open: fail instead of hanging.
        async with asyncio.timeout(10):
            response = await async_client.get("/mcp", headers={"Accept": "text/event-stream", **key})
        assert response.status_code == 405
        assert "POST" in response.headers["allow"]

    async def test_get_still_needs_the_endpoint_enabled(self, async_client):
        assert (await async_client.get("/mcp", headers={"Accept": "text/event-stream"})).status_code == 404


class TestOrigin:
    """#9: a request with an Origin header must come from the external URL."""

    @pytest.fixture
    async def external_url(self, db_session, auth_on):
        await _set(db_session, "external_url", "https://bambuddy.example.com/")

    async def test_a_foreign_origin_is_refused(self, async_client, db_session, external_url):
        key = await _key(db_session)
        response = await _rpc(async_client, "tools/list", headers={**key, "Origin": "https://evil.example"})
        assert response.status_code == 403

    async def test_the_external_url_is_allowed(self, async_client, db_session, external_url):
        key = await _key(db_session)
        response = await _rpc(async_client, "tools/list", headers={**key, "Origin": "https://bambuddy.example.com"})
        assert response.status_code == 200

    async def test_no_origin_is_allowed(self, async_client, db_session, external_url):
        assert "printer_overview" in await _tools(async_client, await _key(db_session))

    async def test_without_an_external_url_every_origin_is_refused(self, async_client, db_session, auth_on):
        key = await _key(db_session)
        response = await _rpc(async_client, "tools/list", headers={**key, "Origin": "http://localhost:8000"})
        assert response.status_code == 403
        assert (await _rpc(async_client, "tools/list", headers=key)).status_code == 200

    async def test_the_origin_is_checked_before_the_key(self, async_client, external_url):
        # A page on a foreign origin learns nothing, not even whether a key is needed.
        response = await _rpc(async_client, "tools/list", headers={"Origin": "http://attacker.example"})
        assert response.status_code == 403


class TestListing:
    async def test_a_read_only_key_sees_no_control_or_queue_tools(self, async_client, db_session, auth_on):
        tools = await _tools(async_client, await _key(db_session))
        assert {"printer_overview", "queue_overview", "list_printers", "get_printer_status"} <= tools.keys()
        assert "stop_print" not in tools
        assert "add_to_queue" not in tools

    async def test_control_and_queue_scopes_add_their_tools(self, async_client, db_session, auth_on):
        tools = await _tools(async_client, await _key(db_session, queue=True, control=True))
        assert {"stop_print", "pause_print", "add_to_queue"} <= tools.keys()

    async def test_listed_tools_carry_their_hints(self, async_client, db_session, auth_on):
        tools = await _tools(async_client, await _key(db_session, queue=True, control=True))
        assert tools["list_printers"]["annotations"]["readOnlyHint"] is True
        assert tools["stop_print"]["annotations"]["destructiveHint"] is True
        assert tools["stop_print"]["annotations"]["idempotentHint"] is False


class TestCalls:
    async def test_a_call_returns_the_routes_answer(self, async_client, db_session, auth_on, printers):
        result = await _call(async_client, "list_printers", {}, await _key(db_session))
        assert result["isError"] is False
        names = [p["name"] for p in json.loads(result["content"][0]["text"])]
        assert names == ["Alpha", "Beta"]

    async def test_a_path_argument_cannot_stop_the_camera(self, async_client, db_session, auth_on, printers):
        arguments = {"printer_id": f"{printers[0].id}/camera/stop"}
        result = await _call(async_client, "get_printer", arguments, await _key(db_session))
        assert result["isError"] is True
        assert result["content"][0]["text"].startswith("Invalid arguments: printer_id:")

    async def test_a_summary_tool_ignores_null_arguments(self, async_client, db_session, auth_on, printers):
        # Some clients send null for an argument they leave out.
        result = await _call(async_client, "printer_overview", {"printer_id": None}, await _key(db_session))
        assert result["isError"] is False, result

    async def test_cost_centers_are_listed_for_a_queue_key(self, async_client, db_session, auth_on):
        assert "get_my_cost_centers" not in await _tools(async_client, await _key(db_session))
        key = await _key(db_session, queue=True)
        assert "get_my_cost_centers" in await _tools(async_client, key)
        result = await _call(async_client, "get_my_cost_centers", {}, key)
        assert result["isError"] is False, result

    async def test_printer_ids_limit_what_a_key_sees(self, async_client, db_session, auth_on, printers):
        first, second = printers
        key = await _key(db_session, printer_ids=[first.id], control=True)

        listed = await _call(async_client, "list_printers", {}, key)
        assert [p["name"] for p in json.loads(listed["content"][0]["text"])] == ["Alpha"]

        other = await _call(async_client, "get_printer_status", {"printer_id": second.id}, key)
        assert other["isError"] is True
        assert "HTTP 404" in other["content"][0]["text"]

        stop = await _call(async_client, "stop_print", {"printer_id": second.id}, key)
        assert stop["isError"] is True
        assert "HTTP 404" in stop["content"][0]["text"]

    async def test_a_tool_the_key_cannot_use_is_unknown(self, async_client, db_session, auth_on, printers):
        result = await _call(async_client, "stop_print", {"printer_id": printers[0].id}, await _key(db_session))
        assert result["isError"] is True
        assert "Unknown tool" in result["content"][0]["text"]

    async def test_unexpected_arguments_are_refused(self, async_client, db_session, auth_on):
        result = await _call(async_client, "list_printers", {"nope": 1}, await _key(db_session))
        assert result["isError"] is True
        assert "nope" in result["content"][0]["text"]

    async def test_printer_overview_sums_up_the_printers_in_scope(self, async_client, db_session, auth_on, printers):
        key = await _key(db_session, printer_ids=[printers[1].id])
        result = await _call(async_client, "printer_overview", {}, key)
        assert result["isError"] is False
        overview = result["structuredContent"]
        assert overview["printer_count"] == 1
        assert overview["printers"][0]["name"] == "Beta"
        assert overview["printers"][0]["connected"] is False

    async def test_queue_overview_on_an_empty_queue(self, async_client, db_session, auth_on):
        result = await _call(async_client, "queue_overview", {}, await _key(db_session))
        assert result["isError"] is False
        assert result["structuredContent"] == {"total": 0, "by_status": {}, "items": [], "truncated": False}

    async def test_queue_overview_rejects_an_unknown_status(self, async_client, db_session, auth_on):
        result = await _call(async_client, "queue_overview", {"status": ["lost"]}, await _key(db_session))
        assert result["isError"] is True

    @pytest.mark.parametrize("limit", ["ten", 0, 501, -1, 2.5, True])
    async def test_queue_overview_checks_its_limit(self, async_client, db_session, auth_on, limit):
        result = await _call(async_client, "queue_overview", {"limit": limit}, await _key(db_session))
        assert result["isError"] is True
        assert result["content"][0]["text"].startswith("Invalid arguments: limit:")

    @pytest.mark.parametrize("printer_id", ["1", 0, 1.5, [1]])
    async def test_printer_overview_checks_its_printer_id(self, async_client, db_session, auth_on, printer_id):
        result = await _call(async_client, "printer_overview", {"printer_id": printer_id}, await _key(db_session))
        assert result["isError"] is True
        assert result["content"][0]["text"].startswith("Invalid arguments: printer_id:")

    async def test_a_route_error_reaches_the_client_as_a_generic_error(
        self, async_client, db_session, auth_on, printers, monkeypatch, caplog
    ):
        """#1: the exception text (SQL, parameters) stays in the server log."""
        from backend.app.api.routes import printers as printer_routes

        def fail(*args, **kwargs):
            raise OperationalError("SELECT access_code FROM printers WHERE id = ?", {"id": 1}, Exception("locked"))

        monkeypatch.setattr(printer_routes, "_serialize_printer", fail)
        result = await _call(async_client, "list_printers", {}, await _key(db_session))
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert text == "Internal server error. The details are in the Bambuddy log."
        assert "SELECT" not in text and "access_code" not in text
        assert "SELECT access_code" in caplog.text

    async def test_a_route_value_error_is_not_shown_as_invalid_arguments(
        self, async_client, db_session, auth_on, printers, monkeypatch
    ):
        from backend.app.api.routes import printers as printer_routes

        def fail(*args, **kwargs):
            raise ValueError("secret detail")

        monkeypatch.setattr(printer_routes, "_serialize_printer", fail)
        result = await _call(async_client, "list_printers", {}, await _key(db_session))
        assert result["content"][0]["text"] == "Internal server error. The details are in the Bambuddy log."

    async def test_a_slow_call_is_stopped_at_the_timeout(self, async_client, db_session, auth_on, monkeypatch):
        """#5: the in-process transport ignores httpx timeouts; the endpoint enforces its own."""
        from backend.app.mcp_server import endpoint

        key = await _key(db_session)
        original = httpx.ASGITransport.handle_async_request

        async def slow(self, request):
            if request.url.path.startswith("/api/v1/printers"):
                await asyncio.sleep(30)
            return await original(self, request)

        monkeypatch.setattr(endpoint, "_CALL_TIMEOUT", 0.3)
        monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", slow)
        started = time.monotonic()
        result = await _call(async_client, "list_printers", {}, key)
        assert time.monotonic() - started < 5
        assert result["isError"] is True
        assert "did not finish within 0.3 seconds" in result["content"][0]["text"]


def _jpeg(width: int, height: int) -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), (40, 40, 40)).save(out, format="JPEG")
    return out.getvalue()


def _live_frame(printer_id: int, frame: bytes):
    """A live view holding ``frame``: the snapshot route hands it out without touching a camera."""
    from unittest.mock import MagicMock, patch

    return (
        patch("backend.app.api.routes.camera._active_streams", {f"{printer_id}-fanout": MagicMock()}),
        patch("backend.app.api.routes.camera._last_frames", {printer_id: frame}),
    )


class TestCameraSnapshot:
    """camera_snapshot returns a frame as an MCP image, through the snapshot route and its checks."""

    async def test_listed_read_only_for_a_status_key(self, async_client, db_session, auth_on):
        tools = await _tools(async_client, await _key(db_session))
        assert tools["camera_snapshot"]["annotations"]["readOnlyHint"] is True
        assert tools["camera_snapshot"]["annotations"]["destructiveHint"] is False
        assert "sent to the model provider" in tools["camera_snapshot"]["description"]

    async def test_not_listed_without_camera_view(self, async_client, db_session, auth_on):
        assert "camera_snapshot" not in await _tools(async_client, await _key(db_session, read=False, queue=True))

    async def test_returns_the_frame_scaled_down(self, async_client, db_session, auth_on, printers):
        import base64
        import io

        from PIL import Image

        printer = printers[0]
        streams, frames = _live_frame(printer.id, _jpeg(1680, 1080))
        with streams, frames:
            result = await _call(async_client, "camera_snapshot", {"printer_id": printer.id}, await _key(db_session))
        assert result["isError"] is False, result
        image, text = result["content"]
        assert image["type"] == "image" and image["mimeType"] == "image/jpeg"
        with Image.open(io.BytesIO(base64.b64decode(image["data"]))) as frame:
            assert frame.size == (1024, 658)
        assert f"printer {printer.id}, 1024x658" in text["text"]

    async def test_max_size_sets_the_longer_side(self, async_client, db_session, auth_on, printers):
        printer = printers[0]
        streams, frames = _live_frame(printer.id, _jpeg(1680, 1080))
        with streams, frames:
            result = await _call(
                async_client, "camera_snapshot", {"printer_id": printer.id, "max_size": 512}, await _key(db_session)
            )
        assert "512x329" in result["content"][1]["text"]

    async def test_a_null_max_size_means_the_default(self, async_client, db_session, auth_on, printers):
        printer = printers[0]
        streams, frames = _live_frame(printer.id, _jpeg(1680, 1080))
        with streams, frames:
            result = await _call(
                async_client, "camera_snapshot", {"printer_id": printer.id, "max_size": None}, await _key(db_session)
            )
        assert result["isError"] is False, result
        assert "1024x658" in result["content"][1]["text"]

    async def test_printer_ids_limit_the_cameras(self, async_client, db_session, auth_on, printers):
        first, second = printers
        key = await _key(db_session, printer_ids=[first.id])
        streams, frames = _live_frame(second.id, _jpeg(64, 64))
        with streams, frames:
            result = await _call(async_client, "camera_snapshot", {"printer_id": second.id}, key)
        assert result["isError"] is True
        assert "HTTP 404" in result["content"][0]["text"]

    async def test_a_live_view_still_starting_asks_to_try_again(self, async_client, db_session, auth_on, printers):
        from unittest.mock import MagicMock, patch

        printer = printers[0]
        # A live view holds the camera but has no frame yet: the route answers 503 with Retry-After.
        with (
            patch("backend.app.api.routes.camera._active_streams", {f"{printer.id}-fanout": MagicMock()}),
            patch("backend.app.api.routes.camera._last_frames", {}),
        ):
            result = await _call(async_client, "camera_snapshot", {"printer_id": printer.id}, await _key(db_session))
        assert result["isError"] is True
        assert result["content"][0]["text"] == (
            "The camera is not ready yet: its live view is still starting. Try again in 2 seconds."
        )

    async def test_a_frame_that_is_not_an_image_is_an_error(self, async_client, db_session, auth_on, printers):
        printer = printers[0]
        streams, frames = _live_frame(printer.id, b"\xff\xd8 not really a jpeg \xff\xd9")
        with streams, frames:
            result = await _call(async_client, "camera_snapshot", {"printer_id": printer.id}, await _key(db_session))
        assert result["isError"] is True
        assert result["content"][0]["text"] == "The camera returned a frame that could not be decoded"

    @pytest.mark.parametrize("arguments", [{}, {"printer_id": 0}, {"printer_id": 1, "max_size": 4000}])
    async def test_checks_its_arguments(self, async_client, db_session, auth_on, arguments):
        result = await _call(async_client, "camera_snapshot", arguments, await _key(db_session))
        assert result["isError"] is True
        assert result["content"][0]["text"].startswith("Invalid arguments:")


class TestSetting:
    async def _admin(self, db_session) -> dict[str, str]:
        from backend.app.core.auth import create_access_token, get_password_hash
        from backend.app.models.user import User

        db_session.add(User(username="mcp_admin", password_hash=get_password_hash("password"), role="admin"))
        await db_session.commit()
        return {"Authorization": f"Bearer {create_access_token(data={'sub': 'mcp_admin'})}"}

    async def test_settings_report_and_store_the_toggle(self, async_client, db_session):
        admin = await self._admin(db_session)
        await _set(db_session, "auth_enabled", "true")
        assert (await async_client.get("/api/v1/settings/", headers=admin)).json()["mcp_enabled"] is False
        response = await async_client.put("/api/v1/settings/", json={"mcp_enabled": True}, headers=admin)
        assert response.status_code == 200, response.text
        assert response.json()["mcp_enabled"] is True
        assert (await _rpc(async_client, "tools/list", headers=await _key(db_session))).status_code == 200

    async def test_cannot_be_switched_on_while_auth_is_off(self, async_client, db_session):
        response = await async_client.put("/api/v1/settings/", json={"mcp_enabled": True})
        assert response.status_code == 400
        assert "authentication" in response.json()["detail"]
        assert (await async_client.get("/api/v1/settings/")).json()["mcp_enabled"] is False

    async def test_a_stored_on_does_not_block_other_saves_after_auth_is_turned_off(self, async_client, db_session):
        """The settings page sends every field on each save."""
        await _set(db_session, "mcp_enabled", "true")
        response = await async_client.put("/api/v1/settings/", json={"mcp_enabled": True, "low_stock_threshold": 15.0})
        assert response.status_code == 200, response.text
        # Switching it off is always allowed.
        response = await async_client.put("/api/v1/settings/", json={"mcp_enabled": False})
        assert response.status_code == 200, response.text
        assert response.json()["mcp_enabled"] is False
