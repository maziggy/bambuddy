"""After a smart-plug power-on the filament match waits for the AMS slots (#4079).

An A1 mini connects some seconds before its AMS sends the slots. A fixed 5 s
wait let the match run while the slot holding the job's spool was still blank,
and the job was staged as "Needs PETG #000000" with that filament loaded.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import print_scheduler as scheduler_module
from backend.app.services.print_scheduler import PrintScheduler, _ams_slots_reported
from backend.tests.unit.test_scheduler_busy_reasons_3018 import one_printer  # noqa: F401


def _ams(*trays: dict) -> dict:
    return {"ams": [{"id": "0", "tray": list(trays)}]}


BLANK_OCCUPIED = {"id": "0", "exists": True, "tray_type": "", "tray_color": ""}
RESET_OCCUPIED = {"id": "0", "exists": True, "tray_type": "", "tray_color": "00000000"}
PETG_BLACK = {"id": "0", "exists": True, "tray_type": "PETG", "tray_color": "000000FF"}
EMPTY_SLOT = {"id": "1", "exists": False, "tray_type": "", "tray_color": ""}
NO_BIT = {"id": "2", "tray_type": "", "tray_color": ""}


class TestSlotsReported:
    def test_an_occupied_slot_without_its_filament_is_not_reported(self):
        assert _ams_slots_reported(_ams(BLANK_OCCUPIED, EMPTY_SLOT)) is False
        assert _ams_slots_reported(_ams(RESET_OCCUPIED)) is False

    def test_every_occupied_slot_with_its_filament_is_reported(self):
        assert _ams_slots_reported(_ams(PETG_BLACK, EMPTY_SLOT)) is True

    def test_empty_slots_and_slots_without_a_presence_bit_are_not_waited_for(self):
        assert _ams_slots_reported(_ams(EMPTY_SLOT, NO_BIT)) is True

    def test_no_ams_unit_is_none(self):
        assert _ams_slots_reported({"ams": []}) is None
        assert _ams_slots_reported({}) is None
        assert _ams_slots_reported(None) is None


async def _wait(reports: list[dict | None]) -> tuple[int, int]:
    """Run the wait against ``reports``, one per poll (the last repeats).

    Returns (seconds slept, polls made).
    """
    scheduler = PrintScheduler()
    slept: list[float] = []
    polls = 0

    async def sleep(seconds):
        slept.append(seconds)

    def get_status(_printer_id):
        nonlocal polls
        report = reports[min(polls, len(reports) - 1)]
        polls += 1
        return None if report is None else SimpleNamespace(raw_data=report)

    with (
        patch.object(scheduler_module.asyncio, "sleep", sleep),
        patch.object(scheduler_module.printer_manager, "get_status", get_status),
    ):
        await scheduler._wait_for_ams_report(1)
    return int(sum(slept)), polls


@pytest.mark.asyncio
class TestWaitAfterPowerOn:
    async def test_the_report_waits_until_the_blank_slot_names_its_filament(self):
        # Blank for the first three polls after the 5 s, then PETG black.
        slept, polls = await _wait([_ams(BLANK_OCCUPIED)] * 3 + [_ams(PETG_BLACK)])
        assert polls == 4
        assert slept == 5 + 3

    async def test_slots_already_reported_wait_the_five_seconds_only(self):
        slept, polls = await _wait([_ams(PETG_BLACK)])
        assert (slept, polls) == (5, 1)

    async def test_a_slot_that_stays_blank_gives_up_after_the_cap(self):
        slept, _ = await _wait([_ams(BLANK_OCCUPIED)])
        assert slept == 60

    async def test_a_printer_without_an_ams_waits_the_short_time(self):
        slept, _ = await _wait([{"ams": []}])
        assert slept == 15

    async def test_an_ams_that_appears_late_is_still_waited_for(self):
        slept, polls = await _wait([{"ams": []}] * 4 + [_ams(BLANK_OCCUPIED)] * 2 + [_ams(PETG_BLACK)])
        assert polls == 7
        assert slept == 5 + 6

    async def test_no_status_yet_counts_as_no_ams(self):
        slept, _ = await _wait([None])
        assert slept == 15


@pytest.mark.asyncio
async def test_the_power_on_returns_only_once_the_slot_has_reported(one_printer):  # noqa: F811
    """The report's sequence: plug on, boot wait, connect, slot blank, then PETG black."""
    scheduler = PrintScheduler()
    plug = MagicMock(name="plug")
    plug.name = "Plug"
    service = MagicMock(
        get_status=AsyncMock(return_value={"reachable": True, "state": "OFF"}), turn_on=AsyncMock(return_value=True)
    )
    reports = [_ams(BLANK_OCCUPIED)] * 4 + [_ams(PETG_BLACK)]
    polls = 0
    after_connect: list[float] = []
    connected = False

    async def connect(_printer):
        nonlocal connected
        connected = True
        return True

    async def sleep(seconds):
        if connected:
            after_connect.append(seconds)

    def get_status(_printer_id):
        nonlocal polls
        report = reports[min(polls, len(reports) - 1)]
        polls += 1
        return SimpleNamespace(raw_data=report)

    async with one_printer.session_maker() as db:
        with (
            patch.object(scheduler_module.smart_plug_manager, "get_service_for_plug", AsyncMock(return_value=service)),
            patch.object(scheduler_module, "publish_plug_state", AsyncMock()),
            patch.object(scheduler_module.asyncio, "sleep", sleep),
            patch.object(scheduler_module.printer_manager, "connect_printer", connect),
            patch.object(scheduler_module.printer_manager, "get_status", get_status),
        ):
            assert await scheduler._power_on_and_wait(plug, one_printer.printer_id, db)

    assert polls == 5
    assert sum(after_connect) == 5 + 4
