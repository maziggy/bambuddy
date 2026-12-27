"""The printer setting that switches to the detection camera at print start (#3870)."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.services.bambu_mqtt import PrinterState

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

FIELD = "detection_camera_at_print_start"


async def test_off_by_default(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    assert (await async_client.get(f"/api/v1/printers/{printer.id}")).json()[FIELD] is False


async def test_turned_on_and_off(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()

    on = await async_client.patch(f"/api/v1/printers/{printer.id}", json={FIELD: True})
    assert on.status_code == 200, on.text
    assert on.json()[FIELD] is True

    # null is "leave it", as for the other required switches
    kept = await async_client.patch(f"/api/v1/printers/{printer.id}", json={FIELD: None})
    assert kept.json()[FIELD] is True

    off = await async_client.patch(f"/api/v1/printers/{printer.id}", json={FIELD: False})
    assert off.json()[FIELD] is False


async def test_set_on_create(async_client: AsyncClient):
    probe = AsyncMock(return_value={"success": True, "state": "IDLE", "model": "H2D"})
    with patch("backend.app.services.printer_manager.printer_manager.test_connection", new=probe):
        response = await async_client.post(
            "/api/v1/printers/",
            json={
                "name": "H2D",
                "serial_number": "0938AC3870000001",
                "ip_address": "192.0.2.38",
                "access_code": "12345678",
                "model": "H2D",
                FIELD: True,
            },
        )
    assert response.status_code in (200, 201), response.text
    assert response.json()[FIELD] is True


async def test_in_the_support_bundle(test_engine, printer_factory):
    from backend.app.api.routes.support import _collect_support_info

    printer = await printer_factory(detection_camera_at_print_start=True)
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    with (
        patch("backend.app.api.routes.support.async_session", maker),
        patch("backend.app.api.routes.support.printer_manager") as pm,
        patch("backend.app.api.routes.support._check_port", AsyncMock(return_value=True)),
        patch("backend.app.api.routes.support.get_network_interfaces", return_value=[]),
        patch("backend.app.api.routes.support.is_running_in_docker", return_value=False),
    ):
        pm.get_all_statuses.return_value = {printer.id: PrinterState()}
        info = await _collect_support_info()

    assert info["printers"][0][FIELD] is True


async def test_only_a_known_camera_can_be_the_detection_camera(async_client: AsyncClient, printer_factory):
    """A stored unknown name would match no camera, and detection would wait
    for it for good."""
    printer = await printer_factory()

    refused = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"detection_camera": "birdeye"})
    saved = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"detection_camera": "birdseye"})

    assert refused.status_code == 422, refused.text
    assert saved.status_code == 200, saved.text
    assert saved.json()["detection_camera"] == "birdseye"
