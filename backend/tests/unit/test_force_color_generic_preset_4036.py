"""Force color match and Bambu's generic presets (#4036).

A virtual printer in queue mode with Force color match sent a job sliced with
Generic PLA (GFL99) in clear white (#FFFFFF00). The X2D's slot A1 held exactly
that colour, a SUNLU PLA spool (GFSNL03). The forced match wanted the same
preset "when both sides name one", and Generic PLA counted as naming one, so the
job waited for a spool that was loaded. "Print anyway" then sent the job with no
AMS mapping at all, and the two-nozzle printer stopped with "Failed to get AMS
mapping table".

A generic preset names no variant: the file asks for no brand, and Bambuddy
gives it to every spool without a preset of its own (#3273). Bambu's own
variants (Basic GFA00, Matte GFA01) still keep a forced slot apart.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.spool_identity import forced_variant, forced_variants_match, identity_matches

# The file as sliced, and the override Force color match puts on it.
REQUIREMENTS = [{"slot_id": 1, "type": "PLA", "color": "#FFFFFF00", "tray_info_idx": "GFL99"}]
FORCED = [{"slot_id": 1, "type": "PLA", "color": "#FFFFFF00", "tray_info_idx": "GFL99", "force_color_match": True}]

# The reporter's X2D at the time.
X2D_TRAYS = [
    {"global_tray_id": 0, "type": "PLA", "color": "FFFFFF00", "tray_info_idx": "GFSNL03"},
    {"global_tray_id": 1, "type": "PLA", "color": "000000FF", "tray_info_idx": "GFA00"},
    {"global_tray_id": 2, "type": "PLA", "color": "98FF98FF", "tray_info_idx": "GFL99"},
    {"global_tray_id": 3, "type": "PLA", "color": "85E2DDFF", "tray_info_idx": "GFL99"},
]


def _item(**overrides):
    item = MagicMock()
    item.id = 114
    item.printer_id = 1
    item.created_by_id = None
    item.archive_id = None
    item.library_file_id = 21
    item.plate_id = 1
    item.ams_mapping = None
    item.skip_filament_check = False
    item.filament_overrides = json.dumps(FORCED)
    item.required_filament_types = None
    item.manual_start = False
    item.filament_short = False
    item.waiting_reason = None
    for key, value in overrides.items():
        setattr(item, key, value)
    return item


def _scheduler(trays):
    scheduler = PrintScheduler()
    scheduler._build_loaded_filaments = MagicMock(return_value=[dict(t) for t in trays])
    scheduler._get_filament_requirements = AsyncMock(return_value=[dict(r) for r in REQUIREMENTS])
    scheduler._get_bool_setting = AsyncMock(return_value=False)
    return scheduler


def _forced(idx, color="#FFFFFF00"):
    return {"slot_id": 1, "type": "PLA", "color": color, "tray_info_idx": idx, "force_color_match": True}


def _tray(gtid, color, idx):
    return {"global_tray_id": gtid, "type": "PLA", "color": color, "tray_info_idx": idx}


class TestGenericPresetNamesNoVariant:
    @pytest.mark.parametrize("idx", ["GFL99", "GFG99", "GFB98", "GFL96", "", None])
    def test_generic_and_empty_ids_name_no_variant(self, idx):
        assert forced_variant(idx) == ""

    @pytest.mark.parametrize("idx", ["GFA00", "GFA01", "GFSNL03", "P4d64499"])
    def test_specific_ids_and_user_presets_do(self, idx):
        assert forced_variant(idx) == idx

    def test_generic_meets_any_variant_either_way(self):
        assert forced_variants_match("GFL99", "GFSNL03")
        assert forced_variants_match("GFSNL03", "GFL99")

    def test_two_bambu_variants_still_differ(self):
        assert not forced_variants_match("GFA00", "GFA01")

    def test_the_inventory_stock_match_agrees(self):
        assert identity_matches("PLA", "#FFFFFF", "GFL99", "PLA", "#FFFFFF", "GFSNL03")
        assert not identity_matches("PLA", "#FFFFFF", "GFA00", "PLA", "#FFFFFF", "GFA01")


class TestMatcher:
    def test_the_reported_case_maps_the_sunlu_spool(self):
        mapping = PrintScheduler()._match_filaments_to_slots([_forced("GFL99")], [dict(t) for t in X2D_TRAYS])
        assert mapping == [0]

    def test_a_generic_spool_meets_a_bambu_variant(self):
        """A spool without a preset of its own carries the generic id (#3273)."""
        mapping = PrintScheduler()._match_filaments_to_slots([_forced("GFA00")], [_tray(4, "FFFFFF00", "GFL99")])
        assert mapping == [4]

    def test_a_bambu_variant_still_wins_over_a_generic_spool(self):
        trays = [_tray(4, "FFFFFF00", "GFL99"), _tray(5, "FFFFFF00", "GFA00")]
        assert PrintScheduler()._match_filaments_to_slots([_forced("GFA00")], trays) == [5]

    def test_another_bambu_variant_is_still_refused(self):
        mapping = PrintScheduler()._match_filaments_to_slots([_forced("GFA00")], [_tray(4, "FFFFFF00", "GFA01")])
        assert mapping == [-1]


class TestMissingSlotCheck:
    """``_get_missing_force_color_slots`` decides holds; it must agree with the matcher."""

    @staticmethod
    def _status(trays):
        return MagicMock(raw_data={"ams": [{"id": 0, "tray": trays}]})

    @patch("backend.app.services.print_scheduler.printer_manager")
    def test_the_reported_case_is_not_missing(self, mock_pm):
        mock_pm.get_status.return_value = self._status(
            [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFF00", "tray_info_idx": "GFSNL03"}]
        )
        assert PrintScheduler()._get_missing_force_color_slots(1, FORCED) == []

    @patch("backend.app.services.print_scheduler.printer_manager")
    def test_a_generic_spool_meets_a_bambu_variant(self, mock_pm):
        mock_pm.get_status.return_value = self._status(
            [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF", "tray_info_idx": "GFL99"}]
        )
        override = {
            "slot_id": 1,
            "type": "PLA",
            "color": "#FFFFFF",
            "tray_info_idx": "GFA00",
            "force_color_match": True,
        }
        assert PrintScheduler()._get_missing_force_color_slots(1, [override]) == []

    @patch("backend.app.services.print_scheduler.printer_manager")
    def test_another_bambu_variant_is_still_missing(self, mock_pm):
        mock_pm.get_status.return_value = self._status(
            [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF", "tray_info_idx": "GFA01"}]
        )
        override = {
            "slot_id": 1,
            "type": "PLA",
            "color": "#FFFFFF",
            "tray_info_idx": "GFA00",
            "force_color_match": True,
        }
        assert PrintScheduler()._get_missing_force_color_slots(1, [override]) != []


class TestPinnedJob:
    @pytest.mark.asyncio
    async def test_the_reported_job_goes_out_on_slot_a1(self):
        scheduler = _scheduler(X2D_TRAYS)
        item = _item()

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = MagicMock(raw_data={"ams": [{"id": 0}]}, ams_filament_backup=None)
            await scheduler._ensure_ams_mapping(AsyncMock(), 1, item)
            blocked = await scheduler._block_on_unmatched_filament(AsyncMock(), item)

        assert json.loads(item.ams_mapping) == [0]
        assert blocked is False

    @pytest.mark.asyncio
    async def test_a_stored_mapping_onto_the_sunlu_spool_fits(self):
        scheduler = _scheduler(X2D_TRAYS)
        item = _item(ams_mapping=json.dumps([0]))

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = MagicMock(raw_data={"ams": [{"id": 0}]}, ams_filament_backup=None)
            assert await scheduler._stored_mapping_conflict(AsyncMock(), 1, item, [0]) is None


class TestPrintAnyway:
    """A forced slot nothing matches is mapped as an unforced one once the user says Print anyway."""

    TRAYS = [_tray(0, "000000FF", "GFA00"), _tray(1, "F0F0F0FF", "GFA00")]  # no clear PLA loaded

    @pytest.mark.asyncio
    async def test_print_anyway_sends_a_mapping(self):
        scheduler = _scheduler(self.TRAYS)
        item = _item(skip_filament_check=True)

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = MagicMock(raw_data={"ams": [{"id": 0}]}, ams_filament_backup=None)
            mapping = await scheduler._compute_ams_mapping_for_printer(AsyncMock(), 1, item)

        assert mapping == [1]  # the nearest PLA, as an unforced slot gets

    @pytest.mark.asyncio
    async def test_without_print_anyway_the_slot_stays_unresolved(self):
        scheduler = _scheduler(self.TRAYS)
        item = _item()

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = MagicMock(raw_data={"ams": [{"id": 0}]}, ams_filament_backup=None)
            mapping = await scheduler._compute_ams_mapping_for_printer(AsyncMock(), 1, item)

        assert mapping == [-1]

    def test_a_slot_already_mapped_keeps_its_tray(self):
        """Only the unresolved forced slots are matched again, on the trays the others left free.

        Slot 1 has the near-white spool; slot 2's clear PLA would pick it too,
        so it takes the black one instead of sharing a tray.
        """
        scheduler = PrintScheduler()
        reqs = [_forced("GFA00", "#F0F0F0"), {**_forced("GFA00", "#FFFFFF00"), "slot_id": 2}]
        item = _item(skip_filament_check=True)
        mapping = scheduler._print_anyway_unforced(
            item, [1, -1], reqs, [dict(t) for t in self.TRAYS], False, None, False
        )
        assert mapping == [1, 0]
