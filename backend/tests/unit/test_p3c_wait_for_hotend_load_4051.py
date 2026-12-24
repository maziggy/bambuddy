"""A P3C job waits until the filament it uses is in a hotend (#4051).

The P3C reads a spool's tag by itself but feeds the filament into a hotend only
when asked on its screen. A queued job that went out in between found no
filament and stopped. The AMS 3P reports the same tray state for every slot,
so the hotends' ``snow`` (``(ams_id << 8) | slot``) is what says it is loaded.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import update

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import _not_loaded_reason, _unloaded_rack_slots
from backend.tests.unit.test_scheduler_busy_reasons_3018 import _scheduler, one_printer  # noqa: F401

# The reporter's AMS 3P: unit 33, info low nibble 7, seven slots (global trays 37-43).
_AMS3P = {"id": "33", "info": "140001007", "tray": [{"id": str(i), "state": 27} for i in range(7)]}
# The AMS 3H of an H3C: unit 32, low nibble 6 (global trays 28-36).
_AMS3H = {"id": "32", "info": "10001006", "tray": [{"id": str(i), "state": 26} for i in range(9)]}


def _status(units, hotend_snows, state="IDLE"):
    return SimpleNamespace(
        state=state,
        subtask_id=None,
        gcode_file=None,
        raw_data={"ams": units},
        nozzle_rack=[{"id": 16 + i, "snow": snow} for i, snow in enumerate(hotend_snows)],
    )


def _item(mapping):
    return SimpleNamespace(ams_mapping=json.dumps(mapping))


class TestUnloadedRackSlots:
    def test_a_slot_no_hotend_holds_is_unloaded(self):
        # Hotend 16 holds slot 1 (0x2100); the job also uses slot 2.
        status = _status([_AMS3P], [0x2100, 0xFEFF])
        assert _unloaded_rack_slots(status, _item([37, 38])) == [38]

    def test_every_used_slot_in_a_hotend_is_loaded(self):
        status = _status([_AMS3P], [0x2100, 0x2101])
        assert _unloaded_rack_slots(status, _item([37, -1, 38])) == []

    def test_slots_the_plate_does_not_use_do_not_count(self):
        status = _status([_AMS3P], [0x2100])
        assert _unloaded_rack_slots(status, _item([37, -1, -1])) == []

    def test_the_ams_3h_is_not_checked(self):
        # Tray state 26 there: held at the inlet, not in its hotend.
        status = _status([_AMS3H], [])
        assert _unloaded_rack_slots(status, _item([28])) == []

    def test_no_mapping_holds_nothing(self):
        status = _status([_AMS3P], [])
        assert _unloaded_rack_slots(status, SimpleNamespace(ams_mapping=None)) == []
        assert _unloaded_rack_slots(None, _item([37])) == []

    def test_the_reason_names_the_printer_and_slots(self):
        status = _status([_AMS3P], [])
        assert _not_loaded_reason(status, [37, 39], "P3C") == "Waiting for filament to be loaded: P3C B-1, B-3"
        assert _not_loaded_reason(status, [37], "") == "Waiting for filament to be loaded: B-1"


async def _run(ctx, item_id, status):
    async with _scheduler(ctx, idle=True) as scheduler:
        with patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)):
            await scheduler.check_queue()
    async with ctx.session_maker() as db:
        return await db.get(PrintQueueItem, item_id)


class TestAJobOnItsOwnP3C:
    @pytest.mark.asyncio
    async def test_waits_while_its_filament_is_only_in_the_ams(self, one_printer):  # noqa: F811
        item_id = await one_printer.add_item()
        async with one_printer.session_maker() as db:
            await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(ams_mapping="[37]"))
            await db.commit()

        item = await _run(one_printer, item_id, _status([_AMS3P], [0xFEFF]))

        assert item.status == "pending"
        assert item.waiting_reason == "Waiting for filament to be loaded: Printer B-1"

    @pytest.mark.asyncio
    async def test_goes_out_once_a_hotend_holds_it(self, one_printer):  # noqa: F811
        item_id = await one_printer.add_item()
        async with one_printer.session_maker() as db:
            await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(ams_mapping="[37]"))
            await db.commit()

        item = await _run(one_printer, item_id, _status([_AMS3P], [0x2100]))

        assert item.status != "pending"


class TestAJobForAnyP3C:
    """The model path picks the printer first, so the hold gives it back."""

    async def _any_p3c_item(self, ctx):
        from backend.app.models.printer import Printer

        item_id = await ctx.add_item()
        async with ctx.session_maker() as db:
            await db.execute(update(Printer).where(Printer.id == ctx.printer_id).values(model="P3C"))
            await db.execute(
                update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(printer_id=None, target_model="P3C")
            )
            await db.commit()
        return item_id

    async def _run_with_mapping(self, ctx, item_id, status, passes=1):
        async def mapped(_db, _printer_id, item):
            item.ams_mapping = "[37]"
            return None

        async def computed(_db, _printer_id, _item, **_kw):
            return [37]

        async with _scheduler(ctx, idle=True) as scheduler:
            with (
                patch(
                    "backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)
                ),
                patch.object(scheduler, "_ensure_ams_mapping", mapped),
                patch.object(scheduler, "_compute_ams_mapping_for_printer", computed),
                patch(
                    "backend.app.services.notification_service.notification_service.on_queue_job_waiting",
                    AsyncMock(),
                ) as waiting,
            ):
                for _ in range(passes):
                    await scheduler.check_queue()
        async with ctx.session_maker() as db:
            return await db.get(PrintQueueItem, item_id), waiting

    @pytest.mark.asyncio
    async def test_is_given_back_and_waits(self, one_printer):  # noqa: F811
        item_id = await self._any_p3c_item(one_printer)

        item, waiting = await self._run_with_mapping(one_printer, item_id, _status([_AMS3P], [0xFEFF]))

        assert item.status == "pending"
        assert item.printer_id is None
        assert item.waiting_reason == "Waiting for filament to be loaded: Printer B-1"
        waiting.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_says_so_once_not_on_every_pass(self, one_printer):  # noqa: F811
        item_id = await self._any_p3c_item(one_printer)

        item, waiting = await self._run_with_mapping(one_printer, item_id, _status([_AMS3P], [0xFEFF]), passes=3)

        assert item.waiting_reason == "Waiting for filament to be loaded: Printer B-1"
        waiting.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_goes_out_once_a_hotend_holds_it(self, one_printer):  # noqa: F811
        item_id = await self._any_p3c_item(one_printer)

        item, _ = await self._run_with_mapping(one_printer, item_id, _status([_AMS3P], [0x2100]))

        assert item.status != "pending"


class TestTheJobsBehindIt:
    @pytest.mark.asyncio
    async def test_read_busy_not_the_first_jobs_slots(self, one_printer):  # noqa: F811
        first = await one_printer.add_item(position=0)
        second = await one_printer.add_item(position=1)
        async with one_printer.session_maker() as db:
            await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == first).values(ams_mapping="[37]"))
            await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == second).values(ams_mapping="[39]"))
            await db.commit()

        # Slot 3 is in a hotend, slot 1 is not.
        status = _status([_AMS3P], [0x2102])
        async with _scheduler(one_printer, idle=True) as scheduler:
            with (
                patch(
                    "backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)
                ),
                patch(
                    "backend.app.services.notification_service.notification_service.on_queue_job_waiting",
                    AsyncMock(),
                ) as waiting,
            ):
                await scheduler.check_queue()

        async with one_printer.session_maker() as db:
            held = await db.get(PrintQueueItem, first)
            behind = await db.get(PrintQueueItem, second)
        assert held.waiting_reason == "Waiting for filament to be loaded: Printer B-1"
        assert behind.status == "pending"
        assert behind.waiting_reason.startswith("Busy: ")
        assert "B-1" not in behind.waiting_reason
        # Only the first job's owner is asked to load anything.
        assert waiting.await_count == 1


class TestTwoP3Cs:
    @pytest.mark.asyncio
    async def test_the_one_with_the_filament_loaded_takes_the_job(self, one_printer):  # noqa: F811
        from backend.app.models.printer import Printer

        item_id = await one_printer.add_item()
        async with one_printer.session_maker() as db:
            await db.execute(update(Printer).where(Printer.id == one_printer.printer_id).values(model="P3C"))
            loaded = Printer(name="Loaded", serial_number="LOADED", ip_address="10.0.0.3", access_code="c", model="P3C")
            db.add(loaded)
            await db.execute(
                update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(printer_id=None, target_model="P3C")
            )
            await db.commit()
            loaded_id = loaded.id

        statuses = {one_printer.printer_id: _status([_AMS3P], [0xFEFF]), loaded_id: _status([_AMS3P], [0x2100])}

        async def mapping(_db, _printer_id, _item, **_kw):
            return [37]

        async def ensure(_db, _printer_id, item):
            item.ams_mapping = "[37]"
            return None

        async with _scheduler(one_printer, idle=True) as scheduler:
            with (
                patch(
                    "backend.app.services.print_scheduler.printer_manager.get_status",
                    MagicMock(side_effect=lambda pid: statuses.get(pid)),
                ),
                patch.object(scheduler, "_compute_ams_mapping_for_printer", mapping),
                patch.object(scheduler, "_ensure_ams_mapping", ensure),
            ):
                await scheduler.check_queue()

        async with one_printer.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
        assert item.printer_id == loaded_id
        assert item.status != "pending"


class TestFilamentChangeInProgress:
    """A load from the touchscreen keeps the print state IDLE/FINISH, and the
    hotend reports the filament before the purge ends: the AMS status says when
    the routine is done (#4051)."""

    @staticmethod
    def _idle(ams_status_main, state="FINISH"):
        from backend.app.services.print_scheduler import PrintScheduler

        status = SimpleNamespace(state=state, ams_status_main=ams_status_main)
        with (
            patch("backend.app.services.print_scheduler.printer_manager.is_connected", return_value=True),
            patch("backend.app.services.print_scheduler.printer_manager.get_status", return_value=status),
            patch("backend.app.services.print_scheduler._plate_clear_holds", return_value=False),
        ):
            return PrintScheduler()._is_printer_idle(1)

    def test_a_filament_change_holds_the_start(self):
        assert self._idle(1) is False
        assert self._idle(1, state="IDLE") is False

    def test_the_printer_is_idle_once_the_change_ends(self):
        assert self._idle(0) is True

    @pytest.mark.parametrize("main", [2, 3, 4])
    def test_other_ams_activity_does_not_hold(self, main):
        assert self._idle(main) is True
