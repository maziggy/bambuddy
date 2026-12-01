"""The MCP endpoint at /mcp (#3818).

Off until the mcp_enabled setting is on; with auth on it takes Bambuddy API
keys, lists only the tools a key can use, and sends every call through the
REST route, so the key's scope flags and printer_ids hold as they do over HTTP.
"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select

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

    async def test_open_without_a_key_when_auth_is_off(self, async_client, db_session):
        await _set(db_session, "mcp_enabled", "true")
        tools = await _tools(async_client)
        assert {"printer_overview", "queue_overview", "list_printers", "stop_print"} <= tools.keys()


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


class TestSetting:
    async def test_settings_report_and_store_the_toggle(self, async_client, db_session):
        assert (await async_client.get("/api/v1/settings/")).json()["mcp_enabled"] is False
        response = await async_client.put("/api/v1/settings/", json={"mcp_enabled": True})
        assert response.status_code == 200, response.text
        assert response.json()["mcp_enabled"] is True
        assert (await _rpc(async_client, "tools/list")).status_code == 200
