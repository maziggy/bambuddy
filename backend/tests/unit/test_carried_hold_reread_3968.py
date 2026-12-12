"""A staged job's filament hold follows the printer, spools and job (#3968).

The hold of a staged job is carried from pass to pass, as the job never
reaches the writers again. It is read again once what it was read from
changes: the printer's trays, the spools assigned there, the job's filament
overrides or its printer. A switched-off printer reports no trays, which is
no change to read against.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services.print_scheduler import _UNMATCHED_HOLD_PREFIX, PrintScheduler
from backend.app.services.queue_todo import FilamentHold, TodoFilament
from backend.tests.unit.test_scheduler_model_filament_short_3137 import (
    _add_item,
    _run,
    queue_db,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.asyncio

RED = TodoFilament("PLA", "#FF0000", "Red")
TRAYS = [{"global_tray_id": 0, "type": "PETG", "color": "#76D9F4"}]
RED_LOADED = [*TRAYS, {"global_tray_id": 1, "type": "PLA", "color": "#FF0000"}]
NEEDS_RED = f"{_UNMATCHED_HOLD_PREFIX}PLA Red"


async def _staged_short(ctx, scheduler) -> int:
    """A job pinned to printer 1, staged by the deficit gate in a first pass.

    No model: a short model job is released to a printer that is not short.
    """
    item_id = await _add_item(ctx, printer_id=1, target_model=None)
    await _run(ctx, scheduler, short={1}, launched=MagicMock())
    assert item_id in scheduler.filament_holds_snapshot()
    return item_id


async def _staged_unmatched(ctx, scheduler, trays) -> int:
    """A job pinned to printer 1 that waits for PLA Red, its hold read once."""
    item_id = await _add_item(ctx, printer_id=1, manual_start=True, waiting_reason=NEEDS_RED)
    await _pass(ctx, scheduler, trays, missing=[{"type": "PLA", "color": "#FF0000", "color_name": "Red"}])
    assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, "X1C", (RED,))]
    return item_id


async def _pass(ctx, scheduler, trays, *, missing, short=frozenset()):
    """A pass where printer 1 reports ``trays`` and the job misses ``missing``."""
    unmatched = AsyncMock(return_value=missing)
    with (
        patch.object(scheduler, "_build_loaded_filaments", MagicMock(return_value=list(trays))),
        patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=[-1])),
        patch.object(scheduler, "_unmatched_requirements", unmatched),
    ):
        await _run(ctx, scheduler, short=set(short), launched=MagicMock(), status=MagicMock() if trays else None)
    return unmatched


async def _assign_spool(ctx, printer_id=1, *, weight_used=0.0) -> int:
    async with ctx.session_maker() as db:
        spool = Spool(material="PLA", label_weight=1000, weight_used=weight_used)
        db.add(spool)
        await db.flush()
        db.add(SpoolAssignment(spool_id=spool.id, printer_id=printer_id, ams_id=0, tray_id=0))
        await db.commit()
        return spool.id


class TestFilamentLoaded:
    async def test_unchanged_trays_carry_the_hold_without_reading_it(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_unmatched(queue_db, scheduler, TRAYS)

        unmatched = await _pass(queue_db, scheduler, TRAYS, missing=[])

        unmatched.assert_not_awaited()
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, "X1C", (RED,))]

    async def test_loading_the_filament_takes_the_entry_away(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_unmatched(queue_db, scheduler, TRAYS)

        unmatched = await _pass(queue_db, scheduler, RED_LOADED, missing=[])

        unmatched.assert_awaited()
        assert item_id not in scheduler.filament_holds_snapshot()

    async def test_a_change_after_a_rebuild_that_found_nothing_is_read_again(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_unmatched(queue_db, scheduler, TRAYS)
        await _pass(queue_db, scheduler, RED_LOADED, missing=[])
        assert item_id not in scheduler.filament_holds_snapshot()

        # The red spool is taken out again.
        await _pass(queue_db, scheduler, TRAYS, missing=[{"type": "PLA", "color": "#FF0000", "color_name": "Red"}])

        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, "X1C", (RED,))]

    async def test_a_switched_off_printer_keeps_the_entry(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_unmatched(queue_db, scheduler, TRAYS)

        unmatched = await _pass(queue_db, scheduler, [], missing=[])

        unmatched.assert_not_awaited()
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, "X1C", (RED,))]

        # Back on with the same trays: still nothing to read again.
        unmatched = await _pass(queue_db, scheduler, TRAYS, missing=[])
        unmatched.assert_not_awaited()
        assert item_id in scheduler.filament_holds_snapshot()

    async def test_a_switched_off_printer_still_follows_an_edited_job(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)
        async with queue_db.session_maker() as db:
            (await db.get(PrintQueueItem, item_id)).filament_overrides = '[{"slot_id": 1, "color": "#00FF00"}]'
            await db.commit()

        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id not in scheduler.filament_holds_snapshot()


class TestSpoolAssigned:
    async def test_assigning_a_full_spool_takes_the_short_entry_away(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        await _assign_spool(queue_db)
        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id not in scheduler.filament_holds_snapshot()

    async def test_nothing_assigned_keeps_the_carried_entry(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        # The deficit would read as gone now, but nothing it depends on changed.
        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id in scheduler.filament_holds_snapshot()

    async def test_a_spool_on_another_printer_changes_nothing(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        await _assign_spool(queue_db, printer_id=2)
        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id in scheduler.filament_holds_snapshot()

    async def test_a_spool_weighed_again_is_read_again(self, queue_db):
        scheduler = PrintScheduler()
        spool_id = await _assign_spool(queue_db, weight_used=960.0)
        item_id = await _staged_short(queue_db, scheduler)

        async with queue_db.session_maker() as db:
            (await db.get(Spool, spool_id)).weight_used = 0.0
            await db.commit()
        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id not in scheduler.filament_holds_snapshot()

    async def test_a_spoolman_spool_assigned_is_read_again(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        async with queue_db.session_maker() as db:
            db.add(SpoolmanSlotAssignment(printer_id=1, ams_id=0, tray_id=0, spoolman_spool_id=7))
            await db.commit()
        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id not in scheduler.filament_holds_snapshot()


class TestJobEdited:
    async def test_new_overrides_are_read_again(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        async with queue_db.session_maker() as db:
            (await db.get(PrintQueueItem, item_id)).filament_overrides = '[{"slot_id": 1, "color": "#00FF00"}]'
            await db.commit()
        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id not in scheduler.filament_holds_snapshot()

    async def test_a_job_moved_to_another_printer_is_read_there(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        async with queue_db.session_maker() as db:
            (await db.get(PrintQueueItem, item_id)).printer_id = 2
            await db.commit()
        await _run(queue_db, scheduler, short={1}, launched=MagicMock())

        assert item_id not in scheduler.filament_holds_snapshot()


class TestState:
    async def test_staging_remembers_what_the_hold_was_read_from(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        async with queue_db.session_maker() as db:
            expected = await scheduler._hold_state(db, await db.get(PrintQueueItem, item_id))
        assert scheduler._hold_states == {item_id: expected}

    async def test_a_job_that_left_the_queue_is_forgotten(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        async with queue_db.session_maker() as db:
            (await db.get(PrintQueueItem, item_id)).status = "cancelled"
            await db.commit()
        await _run(queue_db, scheduler, short={1}, launched=MagicMock())

        assert scheduler._hold_states == {}

    async def test_a_state_that_cannot_be_read_is_not_remembered(self, queue_db):
        scheduler = PrintScheduler()
        scheduler._hold_states = {5: ("old",)}
        item = MagicMock(id=5)

        with patch.object(scheduler, "_hold_state", AsyncMock(side_effect=RuntimeError("db gone"))):
            await scheduler._note_hold_state(AsyncMock(), item)

        assert scheduler._hold_states == {}

    async def test_a_state_that_cannot_be_read_in_a_pass_carries_the_hold(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _staged_short(queue_db, scheduler)

        with patch.object(scheduler, "_hold_state", AsyncMock(side_effect=RuntimeError("db gone"))):
            await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        assert item_id in scheduler.filament_holds_snapshot()


class TestUnmatchedStaging:
    async def test_staging_for_a_missing_filament_remembers_it_too(self):
        from backend.tests.unit import test_scheduler_out_of_stock_3590 as stock

        scheduler = stock._pinned_scheduler()
        scheduler._pass_holds = {}
        item = stock._pinned_item(stock.FORCED)
        with (
            stock._entries((2, 300.0)),
            patch(stock.NOTIFY, AsyncMock()),
            patch("backend.app.services.print_scheduler.notification_service.on_queue_job_waiting", AsyncMock()),
            patch.object(scheduler, "_hold_state", AsyncMock(return_value=("read",))),
        ):
            assert await scheduler._block_on_unmatched_filament(AsyncMock(), item) is True

        assert scheduler._hold_states == {item.id: ("read",)}
