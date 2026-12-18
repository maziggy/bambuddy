"""The address an offline printer was heard at, and the answers to it (#3598).

The printer card asks "seen at <ip>, update?". Yes is the printer update
route, the same as editing the address by hand; no keeps the address and
stops the question for that address.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient

from backend.app.services.discovery import DiscoveredPrinter
from backend.app.services.printer_address_watch import AddressSighting, _Watched, printer_address_watch


@pytest.fixture(autouse=True)
def _clean_watch():
    printer_address_watch._sightings.clear()
    printer_address_watch._dismissed.clear()
    printer_address_watch._watched = {}
    yield
    printer_address_watch._sightings.clear()
    printer_address_watch._dismissed.clear()
    printer_address_watch._watched = {}


def _seen(printer_id: int, ip_address: str = "192.168.1.57") -> None:
    printer_address_watch._sightings[printer_id] = AddressSighting(ip_address, datetime.now(timezone.utc))


@pytest.mark.asyncio
@pytest.mark.integration
async def test_no_sighting_reads_as_nulls(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()

    response = await async_client.get(f"/api/v1/printers/{printer.id}/address-sighting")

    assert response.status_code == 200
    assert response.json() == {"ip_address": None, "seen_at": None}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_sighting_gives_the_address_and_when(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(ip_address="192.168.1.50")
    _seen(printer.id)

    body = (await async_client.get(f"/api/v1/printers/{printer.id}/address-sighting")).json()

    assert body["ip_address"] == "192.168.1.57"
    assert body["seen_at"] is not None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_keeping_the_address_stops_the_question_for_it(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(ip_address="192.168.1.50")
    printer_address_watch._watched = {printer.serial_number: _Watched(printer.id, "192.168.1.50")}
    _seen(printer.id)

    response = await async_client.delete(f"/api/v1/printers/{printer.id}/address-sighting")
    assert response.status_code == 204

    # The printer keeps announcing itself there; it is not asked about again.
    printer_address_watch._on_announcement(
        DiscoveredPrinter(serial=printer.serial_number, name="P", ip_address="192.168.1.57")
    )
    body = (await async_client.get(f"/api/v1/printers/{printer.id}/address-sighting")).json()
    assert body == {"ip_address": None, "seen_at": None}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_using_the_address_is_the_printer_update(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(ip_address="192.168.1.50")
    _seen(printer.id)

    with (
        patch("backend.app.api.routes.printers.printer_manager.disconnect_printer", MagicMock()),
        patch(
            "backend.app.api.routes.printers.printer_manager.connect_printer", AsyncMock(return_value=True)
        ) as connect,
    ):
        response = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"ip_address": "192.168.1.57"})

    assert response.status_code == 200
    assert response.json()["ip_address"] == "192.168.1.57"
    connect.assert_awaited_once()
    assert printer_address_watch.get_sighting(printer.id) is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_auto_update_is_off_until_turned_on(async_client: AsyncClient):
    assert (await async_client.get("/api/v1/settings/")).json()["printer_address_auto_update"] is False

    response = await async_client.put("/api/v1/settings/", json={"printer_address_auto_update": True})

    assert response.status_code == 200
    assert (await async_client.get("/api/v1/settings/")).json()["printer_address_auto_update"] is True
