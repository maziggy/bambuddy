"""An RFID spool on an H3C's external input is added to the inventory (#3992).

A spool in an AMS 3H dryer slot that feeds its hotend through the bypass
inlet is reported on that hotend's external input (``vt_tray``), tag and all,
and the AMS slot reads empty. The RFID pass only went through the AMS units,
so the spool was never added, in either inventory mode. Tagged external
inputs are now part of both passes, stored as every external assignment is:
``(255, index)``, input 248 being index 3.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

TAG_UID = "F42E6B1300000100"
TRAY_UUID = "D12E0283D40842A0AF4D9587853922AF"


def _vt(vt_id: str, **kwargs) -> dict:
    """An empty external input as the H3C reports it, with ``kwargs`` on top."""
    return {
        "id": vt_id,
        "tray_type": "",
        "tag_uid": "0000000000000000",
        "tray_uuid": "00000000000000000000000000000000",
        "remain": -1,
        "tray_color": "00000000",
        **kwargs,
    }


# The report's TPU 75A on input 248, the dryer slot 8 (index 7) of AMS 3H 32 empty.
TPU_ON_248 = _vt(
    "248",
    tray_type="TPU",
    tray_sub_brands="TPU 75A (2.85mm)",
    tray_info_idx="GFU06",
    tag_uid=TAG_UID,
    tray_uuid=TRAY_UUID,
    tray_color="E4002BFF",
    remain=98,
)
REPORT_VT = [_vt("247"), TPU_ON_248, *(_vt(str(i)) for i in range(249, 256))]
REPORT_AMS = [{"id": 32, "tray": [{"id": 7, "tray_type": "", "state": 9}]}]

# An X1C's external spool: filament set by hand, no tag.
UNTAGGED_VT = [_vt("254", tray_type="PLA", tray_color="FFFFFFFF", tray_info_idx="GFA00")]


def _status(vt_tray) -> SimpleNamespace:
    return SimpleNamespace(
        raw_data={"ams": {"ams": REPORT_AMS}, "vt_tray": vt_tray}, state="IDLE", gcode_state="IDLE", connected=True
    )


class TestTaggedExternalUnits:
    def _units(self, vt_tray):
        from backend.app.main import _tagged_external_units

        with patch("backend.app.main.printer_manager") as pm:
            pm.get_status.return_value = _status(vt_tray)
            return _tagged_external_units(1)

    def test_the_reports_input_is_one_external_unit(self):
        units = self._units(REPORT_VT)
        assert [u["id"] for u in units] == [255]
        assert [(t["id"], t["tag_uid"]) for t in units[0]["tray"]] == [(3, TAG_UID)]

    def test_inputs_without_a_tag_stay_out(self):
        assert self._units(UNTAGGED_VT) == []
        assert self._units([_vt(str(i)) for i in range(247, 256)]) == []

    @pytest.mark.parametrize("vt_tray", [None, [], {"id": "254"}, [{"id": "x", "tray_type": "PLA"}]])
    def test_nothing_readable_is_nothing(self, vt_tray):
        assert self._units(vt_tray) == []


async def _run_builtin(test_engine, printer_id: int, vt_tray) -> None:
    from backend.app.main import on_ams_change

    real_db = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def _setting(_db, key):
        return "true" if key == "auto_add_unknown_rfid" else None

    with (
        patch("backend.app.main.async_session", real_db),
        patch("backend.app.core.database.async_session", real_db),
        patch("backend.app.main.printer_manager") as pm,
        patch("backend.app.main.mqtt_relay") as relay,
        patch("backend.app.main.ws_manager") as ws,
        patch("backend.app.main._broadcast_unknown_tag", new_callable=AsyncMock),
        patch("backend.app.api.routes.settings.get_setting", side_effect=_setting),
    ):
        pm.get_status.return_value = _status(vt_tray)
        pm.get_client.return_value = MagicMock()
        pm.get_model.return_value = "H3C"
        pm.get_printer.return_value = MagicMock(name="H3C", serial_number="H3C3992")
        relay.on_ams_change = AsyncMock()
        ws.send_printer_status = AsyncMock()
        ws.broadcast = AsyncMock()
        await on_ams_change(printer_id, REPORT_AMS)


class TestBuiltInInventory:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_reports_spool_is_added_on_its_external_input(self, test_engine, db_session, printer_factory):
        printer_id = (await printer_factory(model="H3C")).id

        await _run_builtin(test_engine, printer_id, REPORT_VT)

        spools = list((await db_session.execute(select(Spool))).scalars().all())
        assert [(s.material, s.tag_uid, s.data_origin) for s in spools] == [("TPU", TAG_UID, "rfid_auto")]
        rows = (await db_session.execute(select(SpoolAssignment))).scalars().all()
        assert [(r.spool_id, r.printer_id, r.ams_id, r.tray_id) for r in rows] == [(spools[0].id, printer_id, 255, 3)]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_untagged_external_spool_adds_nothing(self, test_engine, db_session, printer_factory):
        printer_id = (await printer_factory()).id

        await _run_builtin(test_engine, printer_id, UNTAGGED_VT)

        assert (await db_session.execute(select(Spool))).scalars().all() == []
        assert (await db_session.execute(select(SpoolAssignment))).scalars().all() == []


class TestSpoolman:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_reports_spool_is_synced_on_its_external_input(self, async_client, db_session, printer_factory):
        from backend.app.main import on_ams_change

        printer = await printer_factory(model="H3C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        db_session.add(Settings(key="spoolman_url", value="http://spoolman.invalid:7912"))
        await db_session.commit()

        def _parse(ams_id, tray_data):
            if not tray_data.get("tray_type"):
                return None
            return SimpleNamespace(
                ams_id=ams_id,
                tray_id=int(tray_data["id"]),
                tray_uuid=tray_data.get("tray_uuid", ""),
                tag_uid=tray_data.get("tag_uid", ""),
                tray_info_idx=tray_data.get("tray_info_idx", ""),
                tray_type=tray_data.get("tray_type", ""),
                tray_sub_brands=tray_data.get("tray_sub_brands", ""),
                tray_color=tray_data.get("tray_color", ""),
            )

        spoolman = MagicMock()
        spoolman.health_check = AsyncMock(return_value=True)
        spoolman.get_spools = AsyncMock(return_value=[])
        spoolman.parse_ams_tray = MagicMock(side_effect=_parse)
        spoolman.sync_ams_tray = AsyncMock(return_value={"id": 4242})
        status = _status(REPORT_VT)
        ws = MagicMock()
        ws.send_printer_status = AsyncMock()
        ws.broadcast = AsyncMock()
        with (
            patch("backend.app.main.printer_manager") as pm_main,
            patch("backend.app.services.printer_manager.printer_manager") as pm_inv,
            patch("backend.app.main.mqtt_relay") as relay,
            patch("backend.app.main.ws_manager", ws),
            patch("backend.app.services.spoolman_slot_sync.ws_manager", ws),
            patch("backend.app.main.get_spoolman_client", AsyncMock(return_value=spoolman)),
            patch("backend.app.services.slot_preset_writer.upsert_slot_preset_for_spoolman_spool", AsyncMock()),
        ):
            for pm in (pm_main, pm_inv):
                pm.get_status.return_value = status
                pm.get_client.return_value = MagicMock()
                pm.get_model.return_value = "H3C"
            pm_main.get_printer.return_value = MagicMock(name="H3C", serial_number="H3C3992")
            relay.on_ams_change = AsyncMock()
            await on_ams_change(printer.id, REPORT_AMS)

        synced = [call.args[0] for call in spoolman.sync_ams_tray.await_args_list]
        assert [(t.ams_id, t.tray_id, t.tag_uid) for t in synced] == [(255, 3, TAG_UID)]
        rows = (
            (await db_session.execute(select(SpoolmanSlotAssignment).execution_options(populate_existing=True)))
            .scalars()
            .all()
        )
        assert [(r.printer_id, r.ams_id, r.tray_id, r.spoolman_spool_id) for r in rows] == [(printer.id, 255, 3, 4242)]
