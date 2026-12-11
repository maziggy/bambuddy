"""The assign paths hand the spool's colours to the slot command (#3767).

A printer with manual multi-colour editing takes them from ``cols``/``ctype``;
``ams_set_filament_setting`` decides whether to send them. These tests pin
what the routes pass, and that the slot then reporting one of a multi-colour
spool's colours does not unlink it.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.printer import Printer
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.utils.ams_slot_colors import CTYPE_GRADIENT, CTYPE_MULTI, CTYPE_SINGLE

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def _status(ams_data=None, manual_multi_color=False):
    status = MagicMock()
    status.manual_multi_color = manual_multi_color
    status.raw_data = {"ams": {"ams": ams_data or []}}
    status.nozzles = [MagicMock(nozzle_diameter="0.4")]
    status.ams_extruder_map = None
    status.kprofiles = []
    return status


async def _printer(db_session, serial):
    printer = Printer(name="H3C", serial_number=serial, ip_address="192.168.1.80", access_code="12345678")
    db_session.add(printer)
    await db_session.commit()
    await db_session.refresh(printer)
    return printer


async def _assign_inventory(async_client, db_session, serial, ams_data=None, **spool_kwargs) -> dict:
    printer = await _printer(db_session, serial)
    spool = Spool(material="PLA", label_weight=1000, weight_used=0, **spool_kwargs)
    db_session.add(spool)
    await db_session.commit()
    await db_session.refresh(spool)

    client = MagicMock()
    client.ams_set_filament_setting.return_value = True
    client.extrusion_cali_sel.return_value = True
    with patch("backend.app.services.printer_manager.printer_manager") as pm:
        pm.get_client.return_value = client
        pm.get_status.return_value = _status(ams_data)
        response = await async_client.post(
            "/api/v1/inventory/assignments",
            json={"spool_id": spool.id, "printer_id": printer.id, "ams_id": 0, "tray_id": 1},
        )
    assert response.status_code == 200, response.text
    client.ams_set_filament_setting.assert_called_once()
    return client.ams_set_filament_setting.call_args.kwargs


class TestInventoryAssign:
    async def test_a_solid_spool_sends_its_colour(self, async_client: AsyncClient, db_session: AsyncSession):
        sent = await _assign_inventory(async_client, db_session, "COLS3767A", rgba="F88BA2FF")

        assert sent["tray_colors"] == ["F88BA2FF"]
        assert sent["tray_ctype"] == CTYPE_SINGLE

    async def test_a_multicolour_spool_sends_its_stops(self, async_client: AsyncClient, db_session: AsyncSession):
        sent = await _assign_inventory(
            async_client,
            db_session,
            "COLS3767B",
            rgba="FF0000FF",
            subtype="Multicolor",
            extra_colors="FF0000,00FF00,0000FF",
        )

        assert sent["tray_colors"] == ["FF0000FF", "00FF00FF", "0000FFFF"]
        assert sent["tray_ctype"] == CTYPE_MULTI
        assert sent["tray_color"] == "FF0000FF"

    async def test_a_gradient_spool_sends_ctype_0(self, async_client: AsyncClient, db_session: AsyncSession):
        sent = await _assign_inventory(
            async_client, db_session, "COLS3767C", rgba="FF0000FF", subtype="Gradient", extra_colors="FF0000,0000FF"
        )

        assert sent["tray_ctype"] == CTYPE_GRADIENT

    async def test_a_slot_holding_its_tag_keeps_the_tags_colours(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """A spool row made from a multi-colour tag that knows one colour (#3514 re-apply)."""
        uuid = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"
        tray = {"id": 1, "tray_type": "PLA", "tray_uuid": uuid, "cols": ["FF0000FF", "0000FFFF"], "ctype": 1}
        sent = await _assign_inventory(
            async_client, db_session, "COLS3767G", ams_data=[{"id": 0, "tray": [tray]}], rgba="FF0000FF", tray_uuid=uuid
        )

        assert sent["tray_colors"] == ["FF0000FF", "0000FFFF"]
        assert sent["tray_ctype"] == CTYPE_MULTI


SPOOLMAN_SPOOL = {
    "id": 10,
    "filament": {
        "id": 1,
        "name": "PLA Rainbow",
        "material": "PLA",
        "color_hex": "FF0000",
        "multi_color_hexes": "FF0000,00FF00",
        "multi_color_direction": "coaxial",
        "weight": 1000,
        "vendor": {"id": 1, "name": "BrandX"},
    },
    "remaining_weight": 800.0,
    "used_weight": 200.0,
    "registered": "2024-01-01T00:00:00+00:00",
    "archived": False,
    "extra": {},
}


@pytest.fixture
async def spoolman_on(db_session):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="spoolman_enabled", value="true"))
    db_session.add(Settings(key="spoolman_url", value="http://localhost:7912"))
    await db_session.commit()


class TestSpoolmanAssign:
    async def test_spoolman_colours_and_direction_reach_the_command(
        self, async_client: AsyncClient, db_session: AsyncSession, spoolman_on
    ):
        printer = await _printer(db_session, "COLS3767D")
        spoolman = MagicMock()
        spoolman.base_url = "http://localhost:7912"
        spoolman.health_check = AsyncMock(return_value=True)
        spoolman.get_spool = AsyncMock(return_value=SPOOLMAN_SPOOL)
        spoolman.get_spools = AsyncMock(return_value=[])
        spoolman.merge_spool_extra = AsyncMock(return_value={"id": 0, "extra": {}})
        spoolman.get_distinct_locations = AsyncMock(return_value=[])
        mqtt = MagicMock()
        mqtt.printer_state = None

        with (
            patch("backend.app.api.routes.spoolman_inventory._get_client", AsyncMock(return_value=spoolman)),
            patch("backend.app.api.routes.spoolman_inventory.printer_manager") as pm,
        ):
            pm.get_client = MagicMock(return_value=mqtt)
            response = await async_client.post(
                "/api/v1/spoolman/inventory/slot-assignments",
                json={"spoolman_spool_id": 10, "printer_id": printer.id, "ams_id": 0, "tray_id": 1},
            )

        assert response.status_code == 200, response.text
        sent = mqtt.ams_set_filament_setting.call_args.kwargs
        assert sent["tray_colors"] == ["FF0000FF", "00FF00FF"]
        assert sent["tray_ctype"] == CTYPE_MULTI

    async def test_a_slot_holding_its_tag_keeps_the_tags_colours(
        self, async_client: AsyncClient, db_session: AsyncSession, spoolman_on
    ):
        uuid = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"
        printer = await _printer(db_session, "COLS3767J")
        solid = {**SPOOLMAN_SPOOL, "extra": {"tag": f'"{uuid}"'}}
        solid["filament"] = {k: v for k, v in SPOOLMAN_SPOOL["filament"].items() if not k.startswith("multi_")}
        spoolman = MagicMock()
        spoolman.base_url = "http://localhost:7912"
        spoolman.health_check = AsyncMock(return_value=True)
        spoolman.get_spool = AsyncMock(return_value=solid)
        spoolman.get_spools = AsyncMock(return_value=[])
        spoolman.merge_spool_extra = AsyncMock(return_value={"id": 0, "extra": {}})
        spoolman.get_distinct_locations = AsyncMock(return_value=[])
        mqtt = MagicMock()
        tray = {"id": 1, "tray_uuid": uuid, "cols": ["FF0000FF", "0000FFFF"], "ctype": 1}

        with (
            patch("backend.app.api.routes.spoolman_inventory._get_client", AsyncMock(return_value=spoolman)),
            patch("backend.app.api.routes.spoolman_inventory.printer_manager") as pm,
        ):
            pm.get_client = MagicMock(return_value=mqtt)
            pm.get_status = MagicMock(return_value=_status([{"id": 0, "tray": [tray]}]))
            response = await async_client.post(
                "/api/v1/spoolman/inventory/slot-assignments",
                json={"spoolman_spool_id": 10, "printer_id": printer.id, "ams_id": 0, "tray_id": 1},
            )

        assert response.status_code == 200, response.text
        sent = mqtt.ams_set_filament_setting.call_args.kwargs
        assert sent["tray_colors"] == ["FF0000FF", "0000FFFF"]
        assert sent["tray_ctype"] == CTYPE_MULTI


class TestUnlinkKeepsAMultiColourSpool:
    async def _ams_change(self, db_session, serial, reported_color, manual_multi_color=True):
        from backend.app.main import on_ams_change

        printer_id = (await _printer(db_session, serial)).id
        spool = Spool(
            material="PLA",
            rgba="808080FF",
            subtype="Multicolor",
            extra_colors="FF0000,0000FF",
            label_weight=1000,
            weight_used=0,
        )
        db_session.add(spool)
        await db_session.commit()
        # Fingerprint taken before the printer applied the spool's colours.
        db_session.add(
            SpoolAssignment(
                spool_id=spool.id,
                printer_id=printer_id,
                ams_id=0,
                tray_id=1,
                fingerprint_color="C2E189FF",
                fingerprint_type="PLA",
            )
        )
        await db_session.commit()

        ams_data = [{"id": 0, "tray": [{"id": 1, "tray_type": "PLA", "tray_color": reported_color, "state": 11}]}]
        client = MagicMock()
        with (
            patch("backend.app.main.printer_manager") as pm,
            patch("backend.app.services.printer_manager.printer_manager") as pm_inv,
            patch("backend.app.main.mqtt_relay") as relay,
            patch("backend.app.main.ws_manager") as ws,
        ):
            pm.get_printer.return_value = MagicMock(name="H3C", serial_number=serial)
            pm.get_status.return_value = _status(ams_data, manual_multi_color)
            pm.get_client.return_value = client
            pm.get_model.return_value = "H3C"
            pm_inv.get_client.return_value = client
            pm_inv.get_status.return_value = _status(ams_data)
            relay.on_ams_change = AsyncMock()
            ws.send_printer_status = AsyncMock()
            ws.broadcast = AsyncMock()
            await on_ams_change(printer_id, ams_data)

        db_session.expire_all()
        return await db_session.scalar(select(SpoolAssignment).where(SpoolAssignment.printer_id == printer_id))

    async def test_a_slot_reporting_one_of_its_stops_keeps_it(self, async_client: AsyncClient, db_session):
        assignment = await self._ams_change(db_session, "COLS3767E", "0000FFFF")

        assert assignment is not None
        assert assignment.fingerprint_color == "0000FFFF"

    async def test_another_colour_still_unlinks(self, async_client: AsyncClient, db_session):
        assert await self._ams_change(db_session, "COLS3767F", "00FF00FF") is None

    async def test_a_printer_without_the_bit_unlinks_on_a_stop(self, async_client: AsyncClient, db_session):
        """It got rgba only, so a slot showing a stop holds another spool."""
        assert await self._ams_change(db_session, "COLS3767H", "0000FFFF", manual_multi_color=False) is None
