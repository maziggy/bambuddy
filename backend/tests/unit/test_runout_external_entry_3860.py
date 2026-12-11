"""An X2D's passing 254 at an AMS runout is no spool (#3860).

The reporter's single-filament print was mapped to tray 3, left loaded from the
previous print, so the log had no entry for it. When tray 3 ran out at layer
199 the printer reported ``tray_now`` 254, the external holder with nothing on
it, until the backup on tray 2 was loaded at layer 210: ``[(254, 199), (2,
210)]``. The split gave the 254 segment to no spool and the backup the rest of
the print (288.5 g of 293.6 g), and the remain% fallback charged tray 3's spool
its 14 % (140 g) on top. The empty holder's entry is dropped, so tray 3 goes
first (#3840) and the backup only gets what came after its load.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from backend.app.utils.tray_split import (
    drop_empty_external_entries,
    single_slot_backup_start,
    slot_tray_changes,
)

LOG = [(254, 199), (2, 210)]
GREEN = ("PLA", "3F8E43")
EMPTY = ("", "")
FIL = {3: EMPTY, 2: GREEN, 254: EMPTY, 255: EMPTY}
SLOT = {1: GREEN}


class TestSingleFilament:
    def test_the_reporters_log(self):
        assert single_slot_backup_start(LOG, 1, [3], FIL, SLOT) == [(3, 0), (2, 210)]

    def test_a_passing_254_between_two_trays_goes_with_the_tray_before_it(self):
        assert single_slot_backup_start([(3, 0), (254, 199), (2, 210)], 1, [3], FIL, SLOT) == [(3, 0), (2, 210)]

    def test_a_holder_the_state_does_not_show_is_unknown_and_kept(self):
        assert single_slot_backup_start(LOG, 1, [3], {3: EMPTY, 2: GREEN}, SLOT) == LOG

    @pytest.mark.parametrize(
        ("log", "mapping", "fil"),
        [
            (LOG, [3], {**FIL, 254: GREEN}),  # a spool on the holder
            (LOG, [-1], FIL),  # the print fed from the external spool (#3166)
            (LOG, [254], FIL),  # ... named as 254
            (LOG, None, FIL),  # no mapping from print start
        ],
    )
    def test_unchanged(self, log, mapping, fil):
        assert single_slot_backup_start(log, 1, mapping, fil, SLOT) == log


class TestDropEmptyExternalEntries:
    def test_keeps_everything_when_the_print_maps_an_external_spool(self):
        assert drop_empty_external_entries(LOG, [3, 254], FIL) == LOG

    def test_keeps_an_unreadable_entry(self):
        assert drop_empty_external_entries([("x", 1), (254, 5), (2, 9)], [3], FIL) == [("x", 1), (2, 9)]

    def test_keeps_a_holder_fed_last(self):
        """A1/P1/X1: no backup, the user feeds an untyped spool from the holder and resumes."""
        assert drop_empty_external_entries([(3, 0), (254, 100)], [3], FIL) == [(3, 0), (254, 100)]

    def test_empty_log(self):
        assert drop_empty_external_entries([], [3], FIL) == []


class TestMultiFilament:
    """The #3650 split: a passing 254 at a runout is no tray of its own."""

    MAPPING = [3, 0]
    SLOTS = [1, 2]
    FIL = {3: ("PLA", "000000"), 2: ("PLA", "000000"), 0: ("PLA", "FFFF00"), 254: EMPTY}
    WITHOUT = [(3, 0), (0, 10), (3, 11), (2, 41), (0, 42), (2, 43)]

    def test_the_254_is_dropped_and_the_split_is_as_without_it(self):
        with_254 = [(3, 0), (0, 10), (3, 11), (254, 40), (2, 41), (0, 42), (2, 43)]
        expected = slot_tray_changes(self.WITHOUT, self.MAPPING, self.SLOTS, self.FIL)
        assert expected[0] == {1: [(3, 0), (2, 41)]}
        assert slot_tray_changes(with_254, self.MAPPING, self.SLOTS, self.FIL) == expected


def _empty_holder(raw: dict) -> dict:
    return {**raw, "vt_tray": [{"id": "254", "tray_type": "", "tray_color": "00000000", "remain": 0}]}


class TestBuiltInInventory:
    @pytest.mark.asyncio
    async def test_the_run_out_tray_is_charged_up_to_the_backup(self):
        from backend.tests.unit import test_backup_spool_multi_filament_3650 as harness

        raw = _empty_holder(harness._raw())
        with patch.object(harness, "USAGE", harness.USAGE[:1]):
            with patch.object(harness, "LOG", [(254, 40), (2, 45)]):
                results = await harness._run(ams_mapping=(3,), raw=raw)
            with patch.object(harness, "LOG", [(3, 0), (2, 45)]):
                expected = await harness._run(ams_mapping=(3,), raw=raw)
        charged = harness._by_tray(results)
        assert charged == harness._by_tray(expected)
        assert set(charged) == {3, 2}
        assert sum(charged.values()) == pytest.approx(harness.USAGE[0]["used_g"], abs=0.2)

    @pytest.mark.asyncio
    async def test_the_run_out_tray_is_left_out_of_the_remain_fallback(self):
        """What double-charged the reporter: tray 3, charged by no split, was charged its remain% drop."""
        from backend.tests.unit import test_backup_spool_multi_filament_3650 as harness

        real = harness._track_from_3mf
        seen: dict = {}

        async def spy(**kwargs):
            seen["handled"] = kwargs["handled_trays"]
            return await real(**kwargs)

        with (
            patch.object(harness, "USAGE", harness.USAGE[:1]),
            patch.object(harness, "LOG", [(254, 40), (2, 45)]),
            patch.object(harness, "_track_from_3mf", spy),
        ):
            await harness._run(ams_mapping=(3,), raw=_empty_holder(harness._raw()))
        assert {(0, 3), (0, 2)} <= seen["handled"]


class TestSpoolman:
    @pytest.mark.asyncio
    async def test_the_run_out_tray_is_charged_up_to_the_backup(self):
        from backend.tests.unit.services.test_spoolman_tray_split import TestMultiFilamentBackupSplit3650

        h = TestMultiFilamentBackupSplit3650()
        raw = _empty_holder(h._raw())

        async def charged_for(log):
            tracking = h._tracking(slot_to_tray=[3])
            tracking.filament_usage = [{"slot_id": 1, "used_g": 113.2}]
            return await h._report(tracking, h._state(tray_change_log=list(log), raw_data=raw))

        charged = await charged_for([(254, 40), (2, 45)])
        assert charged == await charged_for([(3, 0), (2, 45)])
        assert set(charged) == {30, 20}
