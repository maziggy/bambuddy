"""The support bundle says which live-view cameras a printer has and which is live (#3870)."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.services.bambu_mqtt import PrinterState

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _bundle_printer(test_engine, state: PrinterState | None, printer_id: int) -> dict:
    from backend.app.api.routes.support import _collect_support_info

    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    with (
        patch("backend.app.api.routes.support.async_session", maker),
        patch("backend.app.api.routes.support.printer_manager") as pm,
        patch("backend.app.api.routes.support._check_port", AsyncMock(return_value=True)),
        patch("backend.app.api.routes.support.get_network_interfaces", return_value=[]),
        patch("backend.app.api.routes.support.is_running_in_docker", return_value=False),
    ):
        pm.get_all_statuses.return_value = {printer_id: state} if state else {}
        info = await _collect_support_info()
    return info["printers"][0]


async def test_two_cameras_and_the_live_one(test_engine, printer_factory):
    printer = await printer_factory(detection_camera="birdseye")
    state = PrinterState()
    state.connected = True
    state.liveview_cameras = [5, 4]
    state.liveview_camera = 5

    entry = await _bundle_printer(test_engine, state, printer.id)

    assert entry["cameras"] == ["chamber", "birdseye"]
    assert entry["active_camera"] == "birdseye"
    assert entry["detection_camera"] == "birdseye"


async def test_no_status_has_no_cameras(test_engine, printer_factory):
    printer = await printer_factory()

    entry = await _bundle_printer(test_engine, None, printer.id)

    assert entry["cameras"] == []
    assert entry["active_camera"] is None
