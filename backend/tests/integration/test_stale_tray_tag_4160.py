"""#4160: an old spool's tag must not beat the spool without a tag assigned since.

A Bambu spool swapped straight for a third-party one leaves its tag in
Bambuddy's tray data. Assigning the third-party spool, or the slot showing it,
must win over that tag instead of putting the old spool back.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment

OLD_TAG = "0E01C00600000100"
OLD_UUID = "F69DFEB302B24DD38913EC60598296AA"
NO_TAG = "0000000000000000"
NO_UUID = "00000000000000000000000000000000"
GOLD = "E4BD68FF"
YELLOW = "FBCE2BFF"


@pytest.fixture
async def spools(db_session: AsyncSession):
    old = Spool(
        material="PLA",
        subtype="Silk+",
        brand="Bambu Lab",
        rgba=GOLD,
        label_weight=1000,
        weight_used=0,
        tag_uid=OLD_TAG,
        tray_uuid=OLD_UUID,
    )
    new = Spool(material="PLA", subtype="Plus", brand="eSUN", rgba=YELLOW, label_weight=1000, weight_used=0)
    db_session.add_all([old, new])
    await db_session.commit()
    return old, new


def _tray(color: str, *, tag: str = OLD_TAG, uuid: str = OLD_UUID) -> dict:
    return {
        "id": 3,
        "state": 11,
        "tray_type": "PLA",
        "tray_info_idx": "GFL03",
        "tray_color": color,
        "tag_uid": tag,
        "tray_uuid": uuid,
    }


def _status(tray: dict):
    status = MagicMock()
    status.raw_data = {"ams": {"ams": [{"id": 0, "tray": [tray]}]}}
    status.nozzles = [MagicMock(nozzle_diameter="0.4")]
    status.ams_extruder_map = None
    return status


class TestAssigning:
    async def _assign(self, async_client, printer, spool, tray):
        client = MagicMock()
        client.ams_set_filament_setting.return_value = True
        client.extrusion_cali_sel.return_value = True
        with patch("backend.app.services.printer_manager.printer_manager") as pm:
            pm.get_client.return_value = client
            pm.get_status.return_value = _status(tray)
            response = await async_client.post(
                "/api/v1/inventory/assignments",
                json={"spool_id": spool.id, "printer_id": printer.id, "ams_id": 0, "tray_id": 3},
            )
        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_spool_without_a_tag_drops_the_old_spools_tag(self, async_client, printer_factory, spools):
        old, new = spools
        tray = _tray(GOLD)
        await self._assign(async_client, await printer_factory(name="P3C"), new, tray)
        assert (tray["tag_uid"], tray["tray_uuid"]) == (NO_TAG, NO_UUID)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_on_a_printer_without_slot_weights_too(self, async_client, printer_factory, spools):
        old, new = spools
        tray = _tray(GOLD)
        with patch("backend.app.api.routes.inventory.inventory_weight", return_value=None):
            await self._assign(async_client, await printer_factory(name="X1C"), new, tray)
        assert tray["tag_uid"] == NO_TAG

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_tag_no_spool_has_is_dropped_too(self, async_client, printer_factory, spools):
        old, new = spools
        tray = _tray(GOLD, tag="1122334400000100", uuid="CD" * 16)
        await self._assign(async_client, await printer_factory(name="P3C"), new, tray)
        assert tray["tray_uuid"] == NO_UUID

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_spool_with_a_tag_of_its_own_leaves_it(
        self, async_client, printer_factory, spools, db_session: AsyncSession
    ):
        old, new = spools
        other = Spool(material="PLA", rgba=YELLOW, label_weight=1000, weight_used=0, tray_uuid="AB" * 16)
        db_session.add(other)
        await db_session.commit()
        tray = _tray(GOLD)
        await self._assign(async_client, await printer_factory(name="P3C"), other, tray)
        assert tray["tray_uuid"] == OLD_UUID

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_tags_own_spool_keeps_it(self, async_client, printer_factory, spools):
        old, new = spools
        tray = _tray(GOLD)
        await self._assign(async_client, await printer_factory(name="P3C"), old, tray)
        assert tray["tray_uuid"] == OLD_UUID


class TestUnlinking:
    async def _check(self, printer, tray):
        from backend.app.main import on_ams_change

        status = _status(tray)
        with (
            patch("backend.app.main.printer_manager") as pm_main,
            patch("backend.app.services.printer_manager.printer_manager") as pm_inv,
            patch("backend.app.main.mqtt_relay") as relay,
            patch("backend.app.main.ws_manager") as ws,
        ):
            pm_main.get_printer.return_value = MagicMock(name="P3C", serial_number="00M00A391800004")
            pm_main.get_status.return_value = status
            pm_main.get_client.return_value = MagicMock()
            pm_main.get_model.return_value = "P3C"
            pm_inv.get_client.return_value = MagicMock()
            pm_inv.get_status.return_value = status
            relay.on_ams_change = AsyncMock()
            ws.send_printer_status = AsyncMock()
            ws.broadcast = AsyncMock()
            await on_ams_change(printer.id, status.raw_data["ams"]["ams"])

    async def _assigned(self, db_session, printer, spool) -> None:
        db_session.add(
            SpoolAssignment(
                spool_id=spool.id,
                printer_id=printer.id,
                ams_id=0,
                tray_id=3,
                fingerprint_color=spool.rgba,
                fingerprint_type="PLA",
            )
        )
        await db_session.commit()

    async def _spool_in_slot(self, db_session, printer) -> int | None:
        row = (
            await db_session.execute(
                select(SpoolAssignment)
                .where(
                    SpoolAssignment.printer_id == printer.id,
                    SpoolAssignment.ams_id == 0,
                    SpoolAssignment.tray_id == 3,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return row.spool_id if row else None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_slot_showing_the_assigned_spool_keeps_it(
        self, async_client, printer_factory, spools, db_session
    ):
        old, new = spools
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) == new.id
        assert tray["tray_uuid"] == NO_UUID

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_slot_showing_the_tags_spool_goes_by_the_tag(
        self, async_client, printer_factory, spools, db_session
    ):
        old, new = spools
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(GOLD)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id
        assert tray["tray_uuid"] == OLD_UUID

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_another_material_goes_by_the_tag(self, async_client, printer_factory, spools, db_session):
        old, new = spools
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = {**_tray(YELLOW), "tray_type": "PETG"}
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_two_spools_alike_go_by_the_tag(
        self, async_client, printer_factory, spools, db_session: AsyncSession
    ):
        old, new = spools
        old.rgba = YELLOW
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_nearly_alike_colour_goes_by_the_tag(
        self, async_client, printer_factory, spools, db_session: AsyncSession
    ):
        old, new = spools
        old.rgba = "F8CA2EFF"  # what a tag reads for the same yellow, near not equal
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_tag_no_spool_has_over_the_assigned_spool_keeps_it(
        self, async_client, printer_factory, spools, db_session
    ):
        old, new = spools
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW, tag="1122334400000100", uuid="CD" * 16)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) == new.id
        assert tray["tray_uuid"] == NO_UUID

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_tag_no_spool_has_with_another_colour_goes_by_the_tag(
        self, async_client, printer_factory, spools, db_session
    ):
        old, new = spools
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(GOLD, tag="1122334400000100", uuid="CD" * 16)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_archived_spools_tag_keeps_it(self, async_client, printer_factory, spools, db_session):
        from datetime import datetime

        old, new = spools
        old.archived_at = datetime(2026, 12, 28)
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) == new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_archived_spool_alike_goes_by_the_tag(self, async_client, printer_factory, spools, db_session):
        from datetime import datetime

        old, new = spools
        old.archived_at = datetime(2026, 12, 28)
        old.rgba = YELLOW
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_slot_still_reporting_pla_plus_keeps_it(self, async_client, printer_factory, spools, db_session):
        old, new = spools
        new.material = "PLA+"
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = {**_tray(YELLOW), "tray_type": "PLA+"}
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) == new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_tag_found_by_its_uuid_alone_counts(self, async_client, printer_factory, spools, db_session):
        old, new = spools
        old.rgba = YELLOW
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW, tag="1122334400000100")
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_pla_plus_spool_reported_as_pla_keeps_it(self, async_client, printer_factory, spools, db_session):
        old, new = spools
        new.material = "PLA+"
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) == new.id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_assigned_spool_with_a_tag_goes_by_the_tag(
        self, async_client, printer_factory, spools, db_session: AsyncSession
    ):
        old, new = spools
        new.tray_uuid = "AB" * 16
        await db_session.commit()
        printer = await printer_factory(name="P3C")
        await self._assigned(db_session, printer, new)
        tray = _tray(YELLOW)
        await self._check(printer, tray)
        assert await self._spool_in_slot(db_session, printer) != new.id


SPOOLMAN_SPOOL = {
    "id": 10,
    "filament": {"id": 1, "name": "eSUN PLA+", "material": "PLA", "color_hex": "FBCE2B", "weight": 1000},
    "remaining_weight": 800.0,
    "used_weight": 200.0,
    "registered": "2024-01-01T00:00:00+00:00",
    "archived": False,
    "extra": {},
}


class TestSpoolmanAssigning:
    async def _assign(self, async_client, db_session, printer, spool, tray):
        from backend.app.models.settings import Settings

        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(Settings(key="spoolman_url", value="http://localhost:7912"))
        await db_session.commit()
        spoolman = MagicMock()
        spoolman.base_url = "http://localhost:7912"
        spoolman.health_check = AsyncMock(return_value=True)
        spoolman.get_spool = AsyncMock(return_value=spool)
        spoolman.get_spools = AsyncMock(return_value=[spool])
        spoolman.merge_spool_extra = AsyncMock(return_value={"id": 0, "extra": {}})
        spoolman.get_distinct_locations = AsyncMock(return_value=[])
        with (
            patch("backend.app.api.routes.spoolman_inventory._get_client", AsyncMock(return_value=spoolman)),
            patch("backend.app.api.routes.spoolman_inventory.printer_manager") as pm,
        ):
            pm.get_client = MagicMock(return_value=MagicMock())
            pm.get_status = MagicMock(return_value=_status(tray))
            response = await async_client.post(
                "/api/v1/spoolman/inventory/slot-assignments",
                json={"spoolman_spool_id": 10, "printer_id": printer.id, "ams_id": 0, "tray_id": 3},
            )
        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_spool_without_a_tag_drops_the_old_tag(self, async_client, db_session, printer_factory):
        tray = _tray(GOLD)
        await self._assign(async_client, db_session, await printer_factory(name="P3C"), SPOOLMAN_SPOOL, tray)
        assert (tray["tag_uid"], tray["tray_uuid"]) == (NO_TAG, NO_UUID)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_spool_with_the_tag_keeps_it(self, async_client, db_session, printer_factory):
        tray = _tray(GOLD)
        tagged = {**SPOOLMAN_SPOOL, "extra": {"tag": f'"{OLD_UUID}"'}}
        await self._assign(async_client, db_session, await printer_factory(name="P3C"), tagged, tray)
        assert tray["tray_uuid"] == OLD_UUID
