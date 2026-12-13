"""Auto-drying on the H3C's AMS 3H, from the shared drying plan (#3892).

``_check_auto_drying`` skipped every unit whose module_type was not "n3f" or
"n3s", so the AMS 3H ("n10a") was never auto-dried at all. It now dries it, and
only as far as its dryer reaches: the two slots of its drying zone decide the
temperature, the time and the humidity threshold, and the drying zone's
humidity is the one that triggers a cycle.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit.test_scheduler_auto_drying import _DryingTestBase

PLA = {"tray_type": "PLA", "tray_info_idx": "GFA00"}
PETG = {"tray_type": "PETG", "tray_info_idx": "GFG00"}
TPU = {"tray_type": "TPU", "tray_info_idx": "GFU06"}


def _ams3h(trays: dict[int, dict], *, dryer_humidity="70", humidity="70", dry_zone_slots=(5, 7)) -> dict:
    unit = {
        "id": 32,
        "module_type": "n10a",
        "dry_time": 0,
        "humidity_raw": humidity,
        "dry_sf_reason": [],
        "tray": [{"id": str(slot), **trays.get(slot, {"tray_type": ""})} for slot in range(9)],
    }
    if dry_zone_slots is not None:
        unit["dry_zone_slots"] = list(dry_zone_slots)
        unit["dry_zone_humidity_raw"] = dryer_humidity
    return unit


class TestAutoDryingTheAms3h(_DryingTestBase):
    @pytest.fixture
    def scheduler(self):
        scheduler = PrintScheduler()
        scheduler._is_printer_idle = MagicMock(return_value=True)
        return scheduler

    async def _pass(self, scheduler, mock_pm, unit, thresholds=None, vt_tray=None):
        state = MagicMock()
        state.raw_data = {"ams": [unit], "vt_tray": vt_tray or []}
        state.firmware_version = "01.01.00.00"
        state.state = "IDLE"
        mock_pm.get_status.return_value = state
        mock_pm.is_connected.return_value = True
        mock_pm.get_model.return_value = "H3C"
        mock_pm.send_drying_command.return_value = True
        settings = {
            "queue_drying_enabled": self._make_setting("false"),
            "ambient_drying_enabled": self._make_setting("true"),
            "ams_humidity_fair": self._make_setting("60"),
            "queue_drying_block": self._make_setting("false"),
            "drying_presets": None,
            "ams_humidity_thresholds": self._make_setting(thresholds) if thresholds else None,
        }
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=self._make_db_side_effect(settings))
        await scheduler._check_auto_drying(db, [], set())

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_dries_the_dryer_slots_at_their_coolest_spool(self, mock_pm, scheduler):
        """PETG and PLA in the dryer, TPU (75 °C, 18 h) outside it: PLA's 55 °C for 12 h."""
        await self._pass(scheduler, mock_pm, _ams3h({0: TPU, 5: PETG, 7: PLA}))

        mock_pm.send_drying_command.assert_called_once_with(1, 32, 55, 12, mode=1, filament="PLA")
        assert 1 in scheduler._drying_in_progress

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_the_drying_zones_humidity_triggers_it_not_the_units(self, mock_pm, scheduler):
        """The unit's own reading is the ambient zone's, which a cycle cannot lower."""
        await self._pass(scheduler, mock_pm, _ams3h({5: PETG, 7: PLA}, dryer_humidity="30", humidity="80"))
        mock_pm.send_drying_command.assert_not_called()

        await self._pass(scheduler, mock_pm, _ams3h({5: PETG, 7: PLA}, dryer_humidity="80", humidity="30"))
        mock_pm.send_drying_command.assert_called_once()

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_the_humidity_threshold_reads_only_the_dryer_slots(self, mock_pm, scheduler):
        """TPU's strict threshold belongs to a slot the dryer does not reach."""
        thresholds = '{"TPU": 20, "default": 60}'
        await self._pass(scheduler, mock_pm, _ams3h({0: TPU, 5: PETG}, dryer_humidity="40"), thresholds)
        mock_pm.send_drying_command.assert_not_called()

        await self._pass(scheduler, mock_pm, _ams3h({5: TPU}, dryer_humidity="40"), thresholds)
        # TPU 75A: Studio recommends 75 °C in the AMS 3H; unattended, its filament end
        # stays in the inlet, so auto-drying holds it to its 70 °C heat distortion temp.
        mock_pm.send_drying_command.assert_called_once_with(1, 32, 70, 18, mode=1, filament="TPU")

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_a_bypass_fed_spool_counts_as_the_slots(self, mock_pm, scheduler):
        """TPU fed through hotend 6's bypass inlet: slot 6 reports empty, input 250 has the TPU (#3892)."""
        thresholds = '{"TPU": 20, "default": 60}'
        no_spool = {"tray_type": "", "state": 9, "exists": False}
        tpu_on_250 = {"id": "250", "tray_type": "TPU", "tray_info_idx": "GFU00"}

        await self._pass(scheduler, mock_pm, _ams3h({5: no_spool, 7: PETG}, dryer_humidity="40"), thresholds)
        mock_pm.send_drying_command.assert_not_called()

        await self._pass(
            scheduler, mock_pm, _ams3h({5: no_spool, 7: PETG}, dryer_humidity="40"), thresholds, [tpu_on_250]
        )
        # PETG's 65 °C, TPU's 18 h; TPU's 70 °C heat distortion temp does not bind below it.
        mock_pm.send_drying_command.assert_called_once_with(1, 32, 65, 18, mode=1, filament="PETG")

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_no_drying_zone_reported_means_no_cycle(self, mock_pm, scheduler):
        await self._pass(scheduler, mock_pm, _ams3h({5: PETG, 7: PLA}, dry_zone_slots=None))
        mock_pm.send_drying_command.assert_not_called()

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_the_ams_3p_is_still_left_alone(self, mock_pm, scheduler):
        unit = _ams3h({5: PETG})
        unit.update(id=33, module_type="n11a")
        await self._pass(scheduler, mock_pm, unit)
        mock_pm.send_drying_command.assert_not_called()


class TestMidPrintStudioCap(_DryingTestBase):
    """A Studio-profiled spool mid-print takes Studio's cap, not the old preset-minus-5."""

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_tpu_95a_on_an_ams_ht_mid_print(self, mock_pm):
        state = MagicMock()
        state.raw_data = {
            "ams": [
                {
                    "id": 128,
                    "module_type": "n3s",
                    "dry_time": 0,
                    "humidity_raw": "75",
                    "dry_sf_reason": [],
                    "tray": [{"id": "0", "tray_type": "TPU", "tray_info_idx": "GFU01"}],
                }
            ]
        }
        state.firmware_version = "01.03.00.00"
        state.state = "RUNNING"
        mock_pm.get_status.return_value = state
        mock_pm.is_connected.return_value = True
        mock_pm.get_model.return_value = "H2D"
        mock_pm.send_drying_command.return_value = True
        scheduler = PrintScheduler()
        scheduler._is_printer_idle = MagicMock(return_value=False)
        db = AsyncMock()
        settings = {
            "queue_drying_enabled": self._make_setting("true"),
            "ambient_drying_enabled": self._make_setting("false"),
            "print_drying_enabled": self._make_setting("true"),
            "ams_humidity_fair": self._make_setting("60"),
            "queue_drying_block": self._make_setting("false"),
            "drying_presets": None,
        }
        db.execute = AsyncMock(side_effect=self._make_db_side_effect(settings))

        await scheduler._check_auto_drying(db, [], {1})

        # min(printing 45, softening 50, heat distortion 45) for 18 h, where the
        # material table's TPU row gave max(40, 75 - 5) = 70.
        mock_pm.send_drying_command.assert_called_once_with(1, 128, 45, 18, mode=1, filament="TPU")


class TestUnattendedCyclesStayInletSafe(_DryingTestBase):
    """Auto-drying sends the inlet-safe temperature, not Studio's recommendation (#3892)."""

    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_tpu_alone_in_an_ams_ht(self, mock_pm):
        state = MagicMock()
        state.raw_data = {
            "ams": [
                {
                    "id": 128,
                    "module_type": "n3s",
                    "dry_time": 0,
                    "humidity_raw": "75",
                    "dry_sf_reason": [],
                    "tray": [{"id": "0", "tray_type": "TPU", "tray_info_idx": "GFU01"}],
                }
            ]
        }
        state.firmware_version = "01.03.00.00"
        state.state = "IDLE"
        mock_pm.get_status.return_value = state
        mock_pm.is_connected.return_value = True
        mock_pm.get_model.return_value = "H2D"
        mock_pm.send_drying_command.return_value = True
        scheduler = PrintScheduler()
        scheduler._is_printer_idle = MagicMock(return_value=True)
        db = AsyncMock()
        settings = {
            "queue_drying_enabled": self._make_setting("false"),
            "ambient_drying_enabled": self._make_setting("true"),
            "ams_humidity_fair": self._make_setting("60"),
            "queue_drying_block": self._make_setting("false"),
            "drying_presets": None,
        }
        db.execute = AsyncMock(side_effect=self._make_db_side_effect(settings))

        await scheduler._check_auto_drying(db, [], set())

        # Studio recommends 75 °C; TPU 95A's heat distortion temp in an AMS HT is 45 °C.
        mock_pm.send_drying_command.assert_called_once_with(1, 128, 45, 18, mode=1, filament="TPU")
