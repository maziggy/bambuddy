"""An AMS backup that feeds a slot from the first layer (#3840).

Two filaments on an H2S: slot 1 black PLA mapped to tray 0, slot 2 PLA-S
mapped to tray 2. Tray 0 was empty when the print began, so the printer
loaded backup tray 1 (the same black PLA) at layer 1; the log opens with it
and never names tray 0. The multi-filament split (#3650) took that for a tray
left over from the previous print and gave up; usage then went by mapping
alone, to tray 0's spool, and the remain% fallback charged tray 1's spool for
the same filament again: 221.52 g for a 111.52 g print. Placed, the backup is
charged by the split and the fallback leaves it alone. A single-filament
print the same way went to tray 0 by the mapping alone.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.utils.tray_split import single_slot_backup_start, slot_tray_changes
from backend.tests.unit.services.test_spoolman_tray_split import TestMultiFilamentBackupSplit3650, _make_db

MAPPING = [0, 2]
SLOTS = [1, 2]
FIL = {0: ("PLA", "000000"), 1: ("PLA", "000000"), 2: ("PLA-S", "FFFFFF")}
# The reporter's log at completion.
LOG = [
    (1, 1),
    (2, 7),
    (1, 8),
    (2, 9),
    (1, 10),
    (2, 22),
    (1, 23),
    (2, 24),
    (1, 25),
    (2, 41),
    (1, 42),
    (2, 43),
    (1, 44),
    (2, 59),
    (1, 60),
]


class TestTheSplit:
    def test_the_backup_the_log_opens_with_takes_the_slot_that_ran_out(self):
        assert slot_tray_changes(LOG, MAPPING, SLOTS, FIL) == ({1: [(0, 0), (1, 1)]}, None)

    def test_the_mapped_tray_the_log_never_names_tells_the_slot(self):
        """Both slots black PLA: the filament can't tell them apart, the log can."""
        fil = {**FIL, 2: ("PLA", "000000")}
        assert slot_tray_changes(LOG, MAPPING, SLOTS, fil) == ({1: [(0, 0), (1, 1)]}, None)

    def test_unknown_filaments_do_not_block_the_one_unlogged_slot(self):
        assert slot_tray_changes(LOG, MAPPING, SLOTS, {}) == ({1: [(0, 0), (1, 1)]}, None)

    def test_a_backup_of_another_filament_is_not_placed(self):
        per_slot, reason = slot_tray_changes(LOG, MAPPING, SLOTS, {**FIL, 1: ("PETG", "000000")})
        assert per_slot == {} and reason

    def test_an_emptied_mapped_tray_is_matched_by_the_slicers_filament(self):
        """Run out, tray 0 reports nothing by the end; the slicer's filament vetoes."""
        fil = {**FIL, 0: ("", "")}
        assert slot_tray_changes(LOG, MAPPING, SLOTS, fil, {1: ("PLA", "000000")}) == ({1: [(0, 0), (1, 1)]}, None)
        per_slot, reason = slot_tray_changes(LOG, MAPPING, SLOTS, fil, {1: ("PLA", "FFFFFF")})
        assert per_slot == {} and reason

    def test_with_two_unlogged_slots_only_a_single_filament_match_places_it(self):
        mapping, slots = [0, 2, 3], [1, 2, 3]
        log = [(1, 1), (2, 7), (1, 8)]
        fil = {**FIL, 3: ("PETG", "FF0000")}
        assert slot_tray_changes(log, mapping, slots, fil) == ({1: [(0, 0), (1, 1)]}, None)
        per_slot, _reason = slot_tray_changes(log, mapping, slots, {**fil, 3: ("PLA", "000000")})
        assert per_slot == {}
        per_slot, _reason = slot_tray_changes(log, mapping, slots, {**fil, 1: ("", "")})
        assert per_slot == {}

    def test_a_slot_whose_tray_was_logged_is_never_the_one(self):
        """Tray 0 printed later, so slot 1 did not run out at the start."""
        log = [(1, 1), (2, 7), (0, 9)]
        per_slot, reason = slot_tray_changes(log, MAPPING, SLOTS, {**FIL, 2: ("PLA", "000000")})
        assert per_slot == {} and reason

    def test_the_tray_left_loaded_from_the_previous_print_is_a_leftover(self):
        """Seeded at layer 0, it fed nothing, even with the print's first load at layer 1."""
        log = [(3, 0), (0, 1), (2, 5), (0, 6), (2, 9)]
        fil = {**FIL, 3: ("PLA", "000000")}
        per_slot, reason = slot_tray_changes(log, MAPPING, SLOTS, fil)
        assert per_slot == {} and reason
        assert slot_tray_changes([(3, 0), (0, 0), (2, 5), (0, 6)], MAPPING, SLOTS, fil) == ({}, None)

    def test_a_leftover_loaded_with_the_first_mapped_tray_is_still_a_leftover(self):
        log = [(1, 0), (0, 0), (2, 7), (0, 8), (1, 40)]
        assert slot_tray_changes(log, MAPPING, SLOTS, FIL) == ({1: [(0, 0), (1, 40)]}, None)

    def test_a_leftover_before_the_backup_still_fails(self):
        per_slot, reason = slot_tray_changes([(3, 0), *LOG], MAPPING, SLOTS, {**FIL, 3: ("PETG", "FF0000")})
        assert per_slot == {} and reason

    def test_an_external_spool_is_no_backup(self):
        per_slot, reason = slot_tray_changes([(254, 1), (2, 7), (254, 8)], MAPPING, SLOTS, {})
        assert per_slot == {} and reason

    def test_an_external_slot_is_never_the_one_that_ran_out(self):
        """H2S, mixed print: the idle AMS slot 0 is logged while the external spool feeds slot 1."""
        slicer = {1: ("PLA", "000000"), 2: ("PLA", "FF0000")}
        per_slot, _reason = slot_tray_changes([(0, 1), (2, 5), (0, 6), (2, 9)], [254, 2], SLOTS, {}, slicer)
        assert per_slot == {}

    def test_a_tray_seen_only_at_layer_0_stays_a_leftover(self):
        """Its own load may have been missed; the seed alone names no backup."""
        per_slot, reason = slot_tray_changes([(1, 0), (2, 7), (1, 8)], MAPPING, SLOTS, FIL)
        assert per_slot == {} and reason

    def test_a_backup_loaded_in_the_layer_of_the_first_colour_change(self):
        log = [(1, 3), (2, 3), (1, 8), (2, 9)]
        assert slot_tray_changes(log, MAPPING, SLOTS, FIL) == ({1: [(0, 0), (1, 3)]}, None)

    def test_an_unknown_backup_matches_no_unknown_slot(self):
        mapping, slots = [0, 2, 3], [1, 2, 3]
        fil = {0: ("", ""), 1: ("", ""), 2: ("PLA-S", "FFFFFF"), 3: ("PETG", "FF0000")}
        per_slot, _reason = slot_tray_changes([(1, 1), (2, 7), (1, 8)], mapping, slots, fil)
        assert per_slot == {}

    def test_a_shared_tray_is_never_the_one(self):
        """Both slots on tray 0: which of them the backup fed, nothing says."""
        slicer = {1: ("PLA", "000000"), 2: ("PLA-S", "FFFFFF")}
        per_slot, _reason = slot_tray_changes([(1, 1), (1, 5)], [0, 0], SLOTS, {1: ("PLA", "000000")}, slicer)
        assert per_slot == {}

    def test_one_unknown_side_is_no_veto(self):
        fil = {**FIL, 0: ("", "")}
        assert slot_tray_changes(LOG, MAPPING, SLOTS, fil) == ({1: [(0, 0), (1, 1)]}, None)


class TestSingleSlotStart:
    def test_the_mapped_tray_goes_first(self):
        assert single_slot_backup_start([(1, 1)], 1, [0], FIL) == [(0, 0), (1, 1)]
        assert single_slot_backup_start([[1, 1], [4, 50]], 1, [0], {}) == [(0, 0), [1, 1], [4, 50]]

    def test_the_slicers_filament_stands_in_for_an_emptied_tray(self):
        fil = {**FIL, 0: ("", "")}
        assert single_slot_backup_start([(1, 1)], 1, [0], fil, {1: ("PLA", "000000")}) == [
            (0, 0),
            (1, 1),
        ]
        assert single_slot_backup_start([(1, 1)], 1, [0], fil, {1: ("PLA", "FFFFFF")}) == [(1, 1)]

    @pytest.mark.parametrize(
        ("log", "slot_id", "mapping", "fil"),
        [
            ([(0, 0), (1, 40)], 1, [0], FIL),  # the log names the mapped tray
            ([(1, 1), (0, 5)], 1, [0], FIL),  # ... later
            ([(1, 0)], 1, [0], FIL),  # left loaded from the previous print
            ([(254, 1)], 1, [0], FIL),  # an external spool
            ([(1, 1)], 1, [0], {**FIL, 1: ("PETG", "000000")}),  # another filament
            ([(1, 1)], 1, None, FIL),  # no mapping
            ([(1, 1)], 2, [0], FIL),  # no tray for the slot
            ([(1, 1)], 1, [-1], FIL),  # the external spool by the mapping
            ([(0, 1)], 1, [254, 2], FIL),  # ... as 254: H2S logs its idle AMS slot
            ([], 1, [0], FIL),
            ([("x", 1)], 1, [0], FIL),
        ],
    )
    def test_unchanged(self, log, slot_id, mapping, fil):
        assert single_slot_backup_start(log, slot_id, mapping, fil) == log


class TestSlotFilaments:
    def test_normalised(self):
        from backend.app.utils.tray_split import slot_filaments_from_usage

        usage = [{"slot_id": 1, "type": " pla ", "color": "#000000ff"}, {"slot_id": "2"}, "junk", {"slot_id": 3}]
        assert slot_filaments_from_usage(usage) == {1: ("PLA", "000000"), 3: ("", "")}


class TestSpoolman:
    """The #3650 harness: slot 1 black on tray 3 (113.2 g), slot 2 yellow on tray 0 (2 g)."""

    h = TestMultiFilamentBackupSplit3650()

    LOG_3840 = [(2, 1), (0, 10), (2, 11), (0, 41), (2, 42)]

    @pytest.mark.asyncio
    async def test_a_backup_from_the_start_is_split_and_not_charged_again(self):
        """Tray 3 was empty; backup tray 2 fed slot 1 from layer 1 and dropped 10 %."""
        from backend.app.services.spoolman_tracking import report_usage

        tracking = self.h._tracking(
            tray_remain_start={
                "0-0": {"remain": 90, "tray_uuid": "T0"},
                "0-2": {"remain": 100, "tray_uuid": "T2"},
                "0-3": {"remain": 12, "tray_uuid": "T3"},
            }
        )
        spool_by_tray = {0: 10, 2: 20, 3: 30}
        client = self.h._client()
        client.get_spool = AsyncMock(side_effect=lambda spool_id: {"id": spool_id, "initial_weight": 1000.0})
        printer_manager = MagicMock()
        printer_manager.get_status.return_value = self.h._state(
            tray_change_log=list(self.LOG_3840), raw_data=self.h._raw(remain_tray2=90)
        )
        with ExitStack() as stack:
            for p in self.h._patches(client, printer_manager, _make_db(tracking)):
                stack.enter_context(p)
            stack.enter_context(
                patch(
                    "backend.app.services.spoolman_tracking._resolve_spool_id_via_slot_assignment",
                    AsyncMock(side_effect=lambda printer_id, ams_id, tray_id: spool_by_tray.get(tray_id)),
                )
            )
            await report_usage(printer_id=1, archive_id=143)
        assert self.h._charged(client) == {
            30: pytest.approx(1.13, abs=0.01),
            20: pytest.approx(112.07, abs=0.01),
            10: 2.0,
        }

    @pytest.mark.asyncio
    async def test_an_emptied_tray_is_matched_by_the_slicers_filament(self):
        raw = self.h._raw()
        raw["ams"][0]["tray"][2].update(tray_type="", tray_color="")
        tracking = self.h._tracking()
        tracking.filament_usage = [
            {"slot_id": 1, "used_g": 113.2, "type": "PLA", "color": "#FF0000"},
            {"slot_id": 2, "used_g": 2.0, "type": "PLA", "color": "#FFFF00"},
        ]
        state = self.h._state(tray_change_log=list(self.LOG_3840), raw_data=raw)
        # The slicer says red, tray 2 holds black: not its backup.
        assert await self.h._report(tracking, state) == {30: 113.2, 10: 2.0}

    @pytest.mark.asyncio
    async def test_a_single_filament_print_goes_to_the_backup(self):
        tracking = self.h._tracking(slot_to_tray=[3])
        tracking.filament_usage = [{"slot_id": 1, "used_g": 113.2}]
        charged = await self.h._report(tracking, self.h._state(tray_change_log=[(2, 1)]))
        assert charged == {30: pytest.approx(1.13, abs=0.01), 20: pytest.approx(112.07, abs=0.01)}

    @pytest.mark.asyncio
    async def test_a_recovered_mapping_keeps_the_log_as_it_is(self):
        """No mapping stored at print start: the one entry is no split."""
        tracking = self.h._tracking(slot_to_tray=None)
        tracking.filament_usage = [{"slot_id": 1, "used_g": 113.2}]
        charged = await self.h._report(tracking, self.h._state(tray_change_log=[(2, 1)]))
        assert charged == {20: 113.2}

    @pytest.mark.asyncio
    async def test_a_mapping_read_at_completion_keeps_the_log_as_it_is(self):
        """The printer's mapping at the end is no evidence of the tray the print started on."""
        tracking = self.h._tracking(slot_to_tray=None)
        tracking.filament_usage = [{"slot_id": 1, "used_g": 113.2}]
        raw = {**self.h._raw(), "mapping": [3]}
        charged = await self.h._report(tracking, self.h._state(tray_change_log=[(2, 1)], raw_data=raw))
        assert charged == {30: 113.2}

    @pytest.mark.asyncio
    async def test_a_stopped_single_filament_print_goes_to_the_backup(self):
        """Stopped at layer 60: 67.92 g, the layer before the backup on tray 3."""
        from backend.app.services.spoolman_tracking import _report_partial_usage

        tracking = self.h._tracking(slot_to_tray=[3])
        tracking.filament_usage = [{"slot_id": 1, "used_g": 113.2}]
        client = self.h._client()
        printer_manager = MagicMock()
        printer_manager.get_status.return_value = self.h._state(tray_change_log=[(2, 1)], layer_num=60)
        with ExitStack() as stack:
            for p in self.h._patches(client, printer_manager):
                stack.enter_context(p)
            await _report_partial_usage(printer_id=1, tracking=tracking)
        assert self.h._charged(client) == {30: pytest.approx(1.13, abs=0.01), 20: pytest.approx(66.79, abs=0.01)}


class TestBuiltInInventory:
    @pytest.mark.asyncio
    async def test_a_backup_from_the_start_is_split(self):
        from backend.tests.unit import test_backup_spool_multi_filament_3650 as harness

        with patch.object(harness, "LOG", [(2, 1), (0, 10), (2, 11), (0, 41), (2, 42)]):
            results = await harness._run()
        assert harness._by_tray(results) == {3: 1.1, 2: 112.1, 0: 2.0}

    @pytest.mark.asyncio
    async def test_an_emptied_tray_is_matched_by_the_slicers_filament(self):
        from backend.tests.unit import test_backup_spool_multi_filament_3650 as harness

        raw = harness._raw()
        raw["ams"][0]["tray"][3].update(tray_type="", tray_color="")
        usage = [{**harness.USAGE[0], "color": "#FF0000"}, harness.USAGE[1]]
        with (
            patch.object(harness, "LOG", [(2, 1), (0, 10), (2, 11), (0, 41), (2, 42)]),
            patch.object(harness, "USAGE", usage),
        ):
            results = await harness._run(raw=raw)
        assert harness._by_tray(results) == {3: 113.2, 0: 2.0}

    @pytest.mark.asyncio
    async def test_a_single_filament_print_goes_to_the_backup(self):
        from backend.tests.unit import test_backup_spool_multi_filament_3650 as harness

        with (
            patch.object(harness, "LOG", [(2, 1)]),
            patch.object(harness, "USAGE", harness.USAGE[:1]),
        ):
            results = await harness._run(ams_mapping=(3,))
        assert harness._by_tray(results) == {3: 1.1, 2: 112.1}

    @pytest.mark.asyncio
    async def test_a_single_filament_backup_of_another_slicer_colour_is_not_moved(self):
        from backend.tests.unit import test_backup_spool_multi_filament_3650 as harness

        raw = harness._raw()
        raw["ams"][0]["tray"][3].update(tray_type="", tray_color="")
        with (
            patch.object(harness, "LOG", [(2, 1)]),
            patch.object(harness, "USAGE", [{**harness.USAGE[0], "color": "#FF0000"}]),
        ):
            results = await harness._run(ams_mapping=(3,), raw=raw)
        assert harness._by_tray(results) == {3: 113.2}

    @pytest.mark.asyncio
    async def test_without_a_start_mapping_the_log_stays(self):
        from backend.tests.unit import test_backup_spool_multi_filament_3650 as harness

        with (
            patch.object(harness, "LOG", [(2, 1)]),
            patch.object(harness, "USAGE", harness.USAGE[:1]),
        ):
            results = await harness._run(ams_mapping=None, raw=harness._raw(mapping=[3]))
        assert harness._by_tray(results) == {3: 113.2}
