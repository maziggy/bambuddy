"""Configure AMS Slot's "No K profile" clears the spool's stored profile (#3857).

The dialog sends cali_idx=-1 for it. The store step only ran for a real
profile (cali_idx >= 0), so the profile stored on the spool for that nozzle
stayed, and the next RFID re-read selected it again. With clear_k_profile it
is now removed, in the built-in inventory and in Spoolman. A -1 without the
flag (the dialog could not read or match any profile) leaves it alone.
"""

from unittest.mock import MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spool_k_profile import SpoolKProfile
from backend.app.models.spoolman_k_profile import SpoolmanKProfile
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

PARAMS = {
    "tray_info_idx": "GFA00",
    "tray_type": "PLA",
    "tray_sub_brands": "PLA Basic",
    "tray_color": "FFFFFFFF",
    "nozzle_temp_min": 190,
    "nozzle_temp_max": 230,
    "nozzle_diameter": "0.4",
}


async def _configure(async_client: AsyncClient, printer_id: int, **extra) -> None:
    client = MagicMock()
    client.ams_set_filament_setting.return_value = True
    client.extrusion_cali_sel.return_value = True
    client.extrusion_cali_set.return_value = True
    client.request_status_update.return_value = True
    with patch("backend.app.api.routes.printers.printer_manager") as pm:
        pm.get_client.return_value = client
        pm.get_status.return_value = None
        response = await async_client.post(
            f"/api/v1/printers/{printer_id}/slots/0/0/configure", params={**PARAMS, **extra}
        )
    assert response.status_code == 200, response.text


async def _local_spool_with_profile(db_session: AsyncSession, printer_id: int, *, rows: int = 1) -> int:
    spool = Spool(material="PLA", label_weight=1000, weight_used=0)
    db_session.add(spool)
    await db_session.flush()
    for _ in range(rows):
        db_session.add(
            SpoolKProfile(
                spool_id=spool.id, printer_id=printer_id, extruder=0, nozzle_diameter="0.4", k_value=0.03, cali_idx=3
            )
        )
    # Another nozzle size of the same spool: not the slot's, so it stays.
    db_session.add(
        SpoolKProfile(
            spool_id=spool.id, printer_id=printer_id, extruder=0, nozzle_diameter="0.6", k_value=0.02, cali_idx=5
        )
    )
    db_session.add(
        SpoolAssignment(
            spool_id=spool.id,
            printer_id=printer_id,
            ams_id=0,
            tray_id=0,
            fingerprint_color="FFFFFFFF",
            fingerprint_type="PLA",
        )
    )
    await db_session.commit()
    return spool.id


async def _local_rows(db_session: AsyncSession, spool_id: int) -> list[tuple[str, int | None]]:
    db_session.expire_all()
    rows = (await db_session.execute(select(SpoolKProfile).where(SpoolKProfile.spool_id == spool_id))).scalars()
    return sorted((row.nozzle_diameter, row.cali_idx) for row in rows)


class TestBuiltInInventory:
    async def test_no_k_profile_clears_the_stored_one(self, async_client, db_session, printer_factory):
        printer = await printer_factory(name="H2C")
        spool_id = await _local_spool_with_profile(db_session, printer.id)

        await _configure(async_client, printer.id, cali_idx=-1, clear_k_profile=True)

        assert await _local_rows(db_session, spool_id) == [("0.6", 5)]

    async def test_duplicates_for_the_nozzle_all_go(self, async_client, db_session, printer_factory):
        printer = await printer_factory(name="H2C")
        spool_id = await _local_spool_with_profile(db_session, printer.id, rows=2)

        await _configure(async_client, printer.id, cali_idx=-1, clear_k_profile=True)

        assert await _local_rows(db_session, spool_id) == [("0.6", 5)]

    async def test_only_the_fitted_flows_profile_goes(self, async_client, db_session, printer_factory):
        """A high-flow and a standard profile side by side: clearing with the
        standard nozzle fitted keeps the high-flow one for when it is back."""
        from backend.app.services.slot_nozzle import SlotNozzle

        printer = await printer_factory(name="H2C")
        spool_id = await _local_spool_with_profile(db_session, printer.id)
        rows = (await db_session.execute(select(SpoolKProfile).where(SpoolKProfile.cali_idx == 3))).scalars().all()
        rows[0].nozzle_type = "HS"
        db_session.add(
            SpoolKProfile(
                spool_id=spool_id,
                printer_id=printer.id,
                extruder=0,
                nozzle_diameter="0.4",
                nozzle_type="HH",
                k_value=0.02,
                cali_idx=4,
            )
        )
        await db_session.commit()

        with patch(
            "backend.app.services.slot_nozzle.resolve_slot_nozzle",
            return_value=SlotNozzle(extruder=0, diameter="0.4", flow="HS"),
        ):
            await _configure(async_client, printer.id, cali_idx=-1, clear_k_profile=True)

        assert await _local_rows(db_session, spool_id) == [("0.4", 4), ("0.6", 5)]

    async def test_a_minus_one_without_the_flag_keeps_it(self, async_client, db_session, printer_factory):
        printer = await printer_factory(name="H2C")
        spool_id = await _local_spool_with_profile(db_session, printer.id)

        await _configure(async_client, printer.id, cali_idx=-1)

        assert await _local_rows(db_session, spool_id) == [("0.4", 3), ("0.6", 5)]

    async def test_a_profile_pick_still_replaces_it(self, async_client, db_session, printer_factory):
        printer = await printer_factory(name="H2C")
        spool_id = await _local_spool_with_profile(db_session, printer.id)

        # The flag means nothing with a real profile.
        await _configure(async_client, printer.id, cali_idx=8, k_value=0.025, clear_k_profile=True)

        assert await _local_rows(db_session, spool_id) == [("0.4", 8), ("0.6", 5)]


class TestSpoolman:
    async def _setup(self, db_session: AsyncSession, printer_id: int) -> None:
        from backend.tests.integration.test_spoolman_ams_sync_broadcast import _enable_spoolman

        await _enable_spoolman(db_session)
        db_session.add(SpoolmanSlotAssignment(printer_id=printer_id, ams_id=0, tray_id=0, spoolman_spool_id=42))
        db_session.add(
            SpoolmanKProfile(
                spoolman_spool_id=42, printer_id=printer_id, extruder=0, nozzle_diameter="0.4", k_value=0.03, cali_idx=3
            )
        )
        await db_session.commit()

    async def _rows(self, db_session: AsyncSession) -> list[int | None]:
        db_session.expire_all()
        rows = (
            await db_session.execute(select(SpoolmanKProfile).where(SpoolmanKProfile.spoolman_spool_id == 42))
        ).scalars()
        return [row.cali_idx for row in rows]

    async def test_no_k_profile_clears_the_stored_one(self, async_client, db_session, printer_factory):
        printer = await printer_factory(name="H2C")
        await self._setup(db_session, printer.id)

        await _configure(async_client, printer.id, cali_idx=-1, clear_k_profile=True)

        assert await self._rows(db_session) == []

    async def test_a_minus_one_without_the_flag_keeps_it(self, async_client, db_session, printer_factory):
        printer = await printer_factory(name="H2C")
        await self._setup(db_session, printer.id)

        await _configure(async_client, printer.id, cali_idx=-1)

        assert await self._rows(db_session) == [3]

    async def test_another_flows_profile_stays(self, async_client, db_session, printer_factory):
        from backend.app.services.slot_nozzle import SlotNozzle

        printer = await printer_factory(name="H2C")
        await self._setup(db_session, printer.id)
        row = (await db_session.execute(select(SpoolmanKProfile))).scalar_one()
        row.nozzle_type = "HH"
        await db_session.commit()

        with patch(
            "backend.app.services.slot_nozzle.resolve_slot_nozzle",
            return_value=SlotNozzle(extruder=0, diameter="0.4", flow="HS"),
        ):
            await _configure(async_client, printer.id, cali_idx=-1, clear_k_profile=True)

        assert await self._rows(db_session) == [3]
