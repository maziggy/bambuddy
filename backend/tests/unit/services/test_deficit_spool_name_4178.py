"""A short spool carries the colour name of the inventory spool in its slot (#4178).

Built-in inventory and Spoolman alike: the queue, the notification and the To-do
list name the spool the way the user named it, not from the job's colour.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.models.settings import Settings
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services.filament_deficit import compute_deficit_for_queue_item
from backend.tests.unit.services.test_filament_deficit import (
    TestFilamentDeficitBackupAware,
    _assign,
    _queue_item,
    _setup_archive_3mf,
    _spool,
)

PLA_100 = [{"id": "1", "type": "PLA", "color": "#F4C6D7", "used_g": "100.0"}]


async def _check(db_session, printer, item, *, backup_on=False, require_known=False):
    patches = TestFilamentDeficitBackupAware._patch_status(
        printer_id=printer.id, backup_on=backup_on, model="X1C", raw_data=None
    )
    for p in patches:
        p.start()
    try:
        with patch("backend.app.services.filament_deficit.app_settings.base_dir", Path("/")):
            return await compute_deficit_for_queue_item(db_session, item, require_known=require_known)
    finally:
        for p in patches:
            p.stop()


class TestBuiltIn:
    async def _setup(self, db_session, printer_factory, tmp_path, *, name, label_weight=1000):
        printer = await printer_factory(model="X1C")
        archive = await _setup_archive_3mf(db_session, tmp_path, PLA_100)
        spool = await _spool(db_session, label_weight=label_weight, weight_used=960.0 if label_weight else 0)
        spool.color_name = name
        await db_session.commit()
        await _assign(db_session, printer_id=printer.id, spool_id=spool.id)
        return printer, await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backup_on", [False, True], ids=["per-slot", "backup-pool"])
    async def test_the_spools_name_is_carried(self, db_session, printer_factory, tmp_path, backup_on):
        printer, item = await self._setup(db_session, printer_factory, tmp_path, name=" Sakura Pink ")

        deficit = await _check(db_session, printer, item, backup_on=backup_on)

        assert [(d.remaining_grams, d.color_name) for d in deficit] == [(40.0, "Sakura Pink")]
        assert deficit[0].to_dict()["color_name"] == "Sakura Pink"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", [None, "", "  "])
    async def test_a_spool_without_a_name_has_none(self, db_session, printer_factory, tmp_path, name):
        printer, item = await self._setup(db_session, printer_factory, tmp_path, name=name)

        assert [d.color_name for d in await _check(db_session, printer, item)] == [None]

    @pytest.mark.asyncio
    async def test_an_unknown_amount_still_names_the_spool(self, db_session, printer_factory, tmp_path):
        """A spool without a label weight: grams unknown, the spool is known."""
        printer, item = await self._setup(db_session, printer_factory, tmp_path, name="Sakura Pink", label_weight=0)

        deficit = await _check(db_session, printer, item, require_known=True)

        assert [(d.remaining_grams, d.color_name) for d in deficit] == [(None, "Sakura Pink")]


class TestSpoolman:
    async def _deficit(self, db_session, printer_factory, tmp_path, spool, *, require_known=False):
        printer = await printer_factory(model="X1C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=7))
        await db_session.commit()
        archive = await _setup_archive_3mf(db_session, tmp_path, PLA_100)
        item = await _queue_item(db_session, printer_id=printer.id, archive=archive, ams_mapping=[0])
        client = AsyncMock()
        client.get_spool = AsyncMock(return_value={"id": 7, **spool})
        with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
            return await _check(db_session, printer, item, require_known=require_known)

    @pytest.mark.asyncio
    async def test_the_spools_name_is_carried(self, db_session, printer_factory, tmp_path):
        spool = {
            "remaining_weight": 40.0,
            "extra": {"bambu_color_name": json.dumps("Sakura Pink")},
            "filament": {"id": 3, "material": "PLA", "name": "PLA Basic", "color_hex": "F4C6D7"},
        }

        deficit = await self._deficit(db_session, printer_factory, tmp_path, spool)

        assert [(d.remaining_grams, d.color_name) for d in deficit] == [(40.0, "Sakura Pink")]

    @pytest.mark.asyncio
    async def test_a_made_up_name_is_not_used(self, db_session, printer_factory, tmp_path):
        """Without a stored name Spoolman's subtype stands in; that is no colour."""
        spool = {"remaining_weight": 40.0, "filament": {"id": 3, "material": "PLA", "name": "Basic"}}

        deficit = await self._deficit(db_session, printer_factory, tmp_path, spool)

        assert [(d.remaining_grams, d.color_name) for d in deficit] == [(40.0, None)]

    @pytest.mark.asyncio
    async def test_an_unknown_amount_still_names_the_spool(self, db_session, printer_factory, tmp_path):
        spool = {"extra": {"bambu_color_name": json.dumps("Sakura Pink")}, "filament": {"id": 3, "material": "PLA"}}

        deficit = await self._deficit(db_session, printer_factory, tmp_path, spool, require_known=True)

        assert [(d.remaining_grams, d.color_name) for d in deficit] == [(None, "Sakura Pink")]
