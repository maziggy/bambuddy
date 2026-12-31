"""Why a printer is in maintenance mode (#3800)."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import inspect, text

from backend.app.services.printer_manager import printer_manager


@pytest.fixture(autouse=True)
def no_connection():
    with patch.object(printer_manager, "connect_printer", AsyncMock(return_value=True)):
        yield


async def _patch(client, printer, **data):
    response = await client.patch(f"/api/v1/printers/{printer.id}", json=data)
    assert response.status_code == 200, response.text
    return response.json()


async def _stored(client, printer):
    listed = (await client.get("/api/v1/printers/")).json()
    row = next(p for p in listed if p["id"] == printer.id)
    return row["is_active"], row["maintenance_reason"]


@pytest.mark.asyncio
@pytest.mark.integration
class TestMaintenanceReason:
    async def test_set_with_the_switch(self, async_client, printer_factory):
        printer = await printer_factory()
        assert await _stored(async_client, printer) == (True, None)

        body = await _patch(async_client, printer, is_active=False, maintenance_reason="  New hotend ordered ")

        assert (body["is_active"], body["maintenance_reason"]) == (False, "New hotend ordered")
        assert await _stored(async_client, printer) == (False, "New hotend ordered")

    async def test_is_optional(self, async_client, printer_factory):
        printer = await printer_factory()
        await _patch(async_client, printer, is_active=False)
        assert await _stored(async_client, printer) == (False, None)

    @pytest.mark.parametrize(("sent", "stored"), [("Belt broken", "Belt broken"), ("   ", None), (None, None)])
    async def test_edit(self, async_client, printer_factory, sent, stored):
        printer = await printer_factory(is_active=False, maintenance_reason="New hotend ordered")
        await _patch(async_client, printer, maintenance_reason=sent)
        assert await _stored(async_client, printer) == (False, stored)

    async def test_another_edit_keeps_it(self, async_client, printer_factory):
        printer = await printer_factory(is_active=False, maintenance_reason="New hotend ordered")
        await _patch(async_client, printer, name="Renamed")
        assert await _stored(async_client, printer) == (False, "New hotend ordered")

    @pytest.mark.parametrize("extra", [{}, {"maintenance_reason": "Still here"}])
    async def test_leaving_the_mode_clears_it(self, async_client, printer_factory, extra):
        printer = await printer_factory(is_active=False, maintenance_reason="New hotend ordered")
        await _patch(async_client, printer, is_active=True, **extra)
        assert await _stored(async_client, printer) == (True, None)

    async def test_a_printer_in_service_has_none(self, async_client, printer_factory):
        printer = await printer_factory()
        await _patch(async_client, printer, maintenance_reason="Out of place")
        assert await _stored(async_client, printer) == (True, None)

    async def test_length_is_limited(self, async_client, printer_factory):
        printer = await printer_factory(is_active=False)
        assert (await _patch(async_client, printer, maintenance_reason=" " + "x" * 200))["maintenance_reason"]
        response = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"maintenance_reason": "x" * 201})
        assert response.status_code == 422


@pytest.mark.asyncio
async def test_migration_adds_the_column(test_engine):
    from backend.app.core.database import run_migrations

    async with test_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE printers DROP COLUMN maintenance_reason"))
        await run_migrations(conn)
        columns = await conn.run_sync(lambda c: {col["name"]: col for col in inspect(c).get_columns("printers")})
    assert columns["maintenance_reason"]["nullable"] is True
