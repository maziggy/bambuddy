"""An AMS-HT tray in the mapping of a print started on the printer (#3947).

The printer's reply to a print started on its screen gives the AMS-HT as
``ams_id * 4``: davidc's X2D sent ``ams_mapping: [1, 512]`` for a gold PLA on
AMS 0 slot 1 and a support PLA on AMS-HT 128. Bambuddy's global id for that
tray is 128, so 512 read as a tray of a unit 512 with no spool: the support
slot's grams were charged to nobody, and AMS128-T0 was left to the remain%
fallback, which #3939 had just taken away from a 0 g support slot.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.printer import Printer
from backend.app.services.bambu_mqtt import BambuMQTTClient, resolve_external_spools_in_mapping
from backend.app.services.usage_tracker import (
    PrintSession,
    _active_sessions,
    _track_from_3mf,
    get_persisted_ams_mapping,
    persist_session,
    restore_session,
)
from backend.app.utils.tray_ids import ams_ht_from_flat_mapping

pytestmark = pytest.mark.unit


class TestFlatMapping:
    def test_an_ams_ht_given_as_ams_id_times_4_becomes_its_unit_id(self):
        assert ams_ht_from_flat_mapping([1, 512]) == [1, 128]
        assert ams_ht_from_flat_mapping([516, 540]) == [129, 135]

    def test_every_other_value_is_kept(self):
        mapping = [0, 3, 15, 24, 28, 128, 135, 254, 255, -1, 513, 544, 508, True]
        assert ams_ht_from_flat_mapping(mapping) == mapping

    def test_anything_but_a_list_is_returned_as_is(self):
        assert ams_ht_from_flat_mapping(None) is None
        assert ams_ht_from_flat_mapping("[1, 512]") == "[1, 512]"

    @pytest.mark.parametrize("dual_nozzle", [True, False])
    def test_the_capture_resolver_converts_it_without_ams_mapping2(self, dual_nozzle):
        assert resolve_external_spools_in_mapping([1, 512], None, dual_nozzle) == [1, 128]

    def test_the_capture_resolver_converts_it_beside_ams_mapping2(self):
        mapping2 = [{"ams_id": 0, "slot_id": 1}, {"ams_id": 128, "slot_id": 0}]
        assert resolve_external_spools_in_mapping([1, 512], mapping2, True) == [1, 128]


def _screen_start() -> dict:
    """The project_file reply of davidc's X2D for the Star, started on its screen."""
    return {
        "print": {
            "command": "project_file",
            "result": "SUCCESS",
            "reason": "SUCCESS",
            "sequence_id": "2001",
            "subtask_name": "Star only",
            "param": "Metadata/plate_1.gcode",
            "ams_mapping": [1, 512],
            "url": "file:///media/usb0/Star only.gcode.3mf",
        }
    }


class TestScreenStartCapture:
    def test_the_captured_mapping_names_the_ams_ht_by_its_unit_id(self):
        client = BambuMQTTClient(ip_address="10.0.0.7", serial_number="X2D3947", access_code="12345678", model="X2D")

        client._process_message(_screen_start())

        assert client.state.print_ams_mapping == [1, 128]


class TestPersistedMapping:
    @pytest.fixture(autouse=True)
    def _clear_sessions(self):
        _active_sessions.clear()
        yield
        _active_sessions.clear()

    @pytest.fixture
    async def printer(self, db_session):
        row = Printer(name="X2D", ip_address="192.168.0.10", access_code="1234", serial_number="X2D3947")
        db_session.add(row)
        await db_session.commit()
        return row

    async def _persist_old_row(self, db_session, printer_id):
        """A row written before the fix, mid-print across the update."""
        session = PrintSession(
            printer_id=printer_id,
            print_name="Star only",
            started_at=datetime(2026, 12, 10, 10, 18, 32, tzinfo=timezone.utc),
            tray_remain_start={(0, 1): 100, (128, 0): 57},
            tray_now_at_start=None,
            spool_assignments={(0, 1): 10, (128, 0): 13},
            ams_mapping=[1, 512],
            plate_id=1,
        )
        await persist_session(db_session, session, [(1, 0)])
        _active_sessions.clear()

    @pytest.mark.asyncio
    async def test_the_restored_session_names_the_ams_ht_by_its_unit_id(self, db_session, printer):
        await self._persist_old_row(db_session, printer.id)

        await restore_session(db_session, printer.id)

        assert _active_sessions[printer.id].ams_mapping == [1, 128]

    @pytest.mark.asyncio
    async def test_the_restored_card_mapping_names_it_too(self, db_session, printer):
        await self._persist_old_row(db_session, printer.id)

        assert await get_persisted_ams_mapping(db_session, printer.id) == [1, 128]


def _state(tray_change_log):
    state = MagicMock()
    state.raw_data = {"ams": []}
    state.progress = 100
    state.layer_num = 50
    state.total_layers = 50
    state.tray_now = 255
    state.tray_change_log = list(tray_change_log)
    state.spool_change_log = []
    return state


def _spool(spool_id):
    spool = MagicMock()
    spool.id = spool_id
    spool.label_weight = 1000
    spool.weight_used = 0
    spool.cost_per_kg = None
    spool.material = "PLA"
    spool.rgba = None
    return spool


async def _charge_in_memory(_db, spool, grams):
    spool.weight_used = (spool.weight_used or 0) + grams
    return True


async def _track(usage, ams_mapping, spools):
    """Run the built-in 3MF path; ``spools`` maps (ams_id, tray_id) -> spool."""
    archive = MagicMock()
    archive.file_path = "archives/test.3mf"
    by_id = {s.id: s for s in spools.values()}
    calls = {"n": 0}

    async def _execute(stmt, *_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return MagicMock(scalar_one_or_none=MagicMock(return_value=archive))
        if calls["n"] == 2:
            return MagicMock(scalar_one_or_none=MagicMock(return_value=None))
        spool_id = stmt.compile().params.get("id_1")
        return MagicMock(scalar_one_or_none=MagicMock(return_value=by_id.get(spool_id)))

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)
    pm = MagicMock()
    # The Star's log: the printer alternates between the gold and the support tray.
    pm.get_status.return_value = _state([(1, 0), (128, 0), (1, 0), (128, 9), (1, 10), (128, 29), (1, 30), (128, 49)])
    handled: set[tuple[int, int]] = set()
    with (
        patch("backend.app.core.config.settings") as mock_settings,
        patch("backend.app.utils.threemf_tools.extract_filament_usage_from_3mf", return_value=usage),
        patch("backend.app.utils.threemf_tools.extract_layer_filament_usage_from_3mf", return_value=None),
        patch("backend.app.services.usage_tracker._charge_spool", _charge_in_memory),
    ):
        mock_path = MagicMock()
        mock_path.exists.return_value = True
        mock_settings.base_dir.__truediv__ = MagicMock(return_value=mock_path)

        results = await _track_from_3mf(
            printer_id=1,
            archive_id=54,
            status="completed",
            print_name="Star only",
            handled_trays=handled,
            printer_manager=pm,
            db=db,
            ams_mapping=ams_mapping,
            spool_assignments={key: s.id for key, s in spools.items()},
        )
    return results, handled


GOLD = {"slot_id": 1, "used_g": 0.51, "type": "PLA", "color": "#CEA629", "slicer_used": True}
SUPPORT = {"slot_id": 2, "used_g": 0.0, "type": "PLA-S", "color": "#FFFFFF", "slicer_used": True}


class TestUsageOfTheScreenStartedPrint:
    """The tracker reads the mapping as captured, so it gets 128 now."""

    @pytest.mark.asyncio
    async def test_a_0_g_support_on_the_ams_ht_settles_that_tray(self):
        captured = resolve_external_spools_in_mapping([1, 512], None, True)

        results, handled = await _track([GOLD, SUPPORT], captured, {(0, 1): _spool(10), (128, 0): _spool(13)})

        # One row for the gold; the support tray is settled, so the remain%
        # fallback does not charge it.
        assert [(r["spool_id"], r["weight_used"]) for r in results] == [(10, 0.5)]
        assert (128, 0) in handled

    @pytest.mark.asyncio
    async def test_a_weighed_support_on_the_ams_ht_is_charged_to_its_spool(self):
        captured = resolve_external_spools_in_mapping([1, 512], None, True)
        support = {**SUPPORT, "used_g": 4.2}

        results, handled = await _track([GOLD, support], captured, {(0, 1): _spool(10), (128, 0): _spool(13)})

        assert sorted((r["spool_id"], r["weight_used"]) for r in results) == [(10, 0.5), (13, 4.2)]
        assert {(0, 1), (128, 0)} <= handled
