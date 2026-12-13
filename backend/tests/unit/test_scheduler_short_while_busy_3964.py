"""A short spool on a taken printer is named next to its "Busy" (#3964).

With Loaded filament first on, a job whose spool is too short waits for
filament while its printer is idle. Once that printer is printing, waiting for
its plate, out of plates or held by a sensor, "Busy" alone would say the job
starts when the printer is free, where the short spool would only hold it
again, and the To do list would lose the spool. Both are named instead.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.queue_todo import FilamentHold, TodoFilament
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _DEFICIT_TEXT,
    _add_item,
    _dispatched,
    _get,
    _mode,
    _run,
    ctx,  # noqa: F401 - fixture
)

PLA = TodoFilament("PLA", "")
SHORT = "(needs more filament)"


def _todo(scheduler):
    """The short spools as the To do list records them, and a mapping for the pinned check."""
    return [
        patch.object(scheduler, "_short_filaments_on", AsyncMock(return_value=[PLA])),
        patch.object(scheduler, "_deficit_todo_filaments", AsyncMock(return_value=[PLA])),
        patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=[0])),
    ]


class TestModelJob:
    @pytest.mark.asyncio
    async def test_a_busy_short_printer_is_named_with_its_hold(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx)
        scheduler = PrintScheduler()

        result = await _run(
            ctx, scheduler, short={3}, idle=lambda pid: pid != 3, unmatched_on={1, 2}, extra_patches=_todo(scheduler)
        )

        assert _dispatched(result) == []
        reason = (await _get(ctx, item_id)).waiting_reason
        assert f"X1C-3 {SHORT}" in reason
        assert " | Busy: X1C-3" in reason
        assert FilamentHold(item_id, 3, "X1C", (PLA,)) in scheduler.filament_holds_snapshot()[item_id]

    @pytest.mark.asyncio
    async def test_a_claimed_short_printer_is_named_too(self, ctx):
        """A printer another job took earlier in the same pass."""
        await _mode(ctx)
        first = await _add_item(ctx, printer_id=3, position=1)
        item_id = await _add_item(ctx, position=2, age_hours=1)
        scheduler = PrintScheduler()

        result = await _run(ctx, scheduler, short={item_id: {3}}, unmatched_on={1, 2}, extra_patches=_todo(scheduler))

        assert _dispatched(result) == [first]
        reason = (await _get(ctx, item_id)).waiting_reason
        assert f"X1C-3 {SHORT}" in reason
        assert " | Busy: X1C-3" in reason

    @pytest.mark.asyncio
    async def test_only_the_short_busy_printer_is_named(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx)

        await _run(ctx, PrintScheduler(), short={1}, idle=lambda pid: False)

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: X1C-1 {SHORT} | Busy: X1C-1, X1C-2, X1C-3 · priority in 38 h"
        )

    @pytest.mark.asyncio
    async def test_a_busy_printer_missing_a_type_is_not_asked(self, ctx):
        """It may be given the filament before it is free: plain "Busy", as before."""
        await _mode(ctx)
        item_id = await _add_item(ctx, required_filament_types='["PETG"]')
        scheduler = PrintScheduler()
        short_on = AsyncMock(return_value=True)

        await _run(
            ctx,
            scheduler,
            idle=lambda pid: False,
            extra_patches=[
                patch.object(scheduler, "_get_missing_filament_types", MagicMock(return_value=["PETG"])),
                patch.object(scheduler, "_filament_short_on", short_on),
            ],
        )

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1, X1C-2, X1C-3"
        short_on.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mode_off_keeps_plain_busy(self, ctx):
        await _mode(ctx, on=False)
        item_id = await _add_item(ctx)

        await _run(ctx, PrintScheduler(), short={1, 2, 3}, idle=lambda pid: False)

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1, X1C-2, X1C-3"

    @pytest.mark.asyncio
    async def test_idle_then_busy_notifies_once(self, ctx):
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, age_hours=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for idle in (True, False, True, False):
            await _run(ctx, scheduler, waiting=waiting, short={1, 2, 3}, idle=lambda pid, idle=idle: idle)

        assert " | Busy: " in (await _get(ctx, item_id)).waiting_reason
        assert waiting.await_count == 1


class TestPinnedJob:
    @pytest.mark.asyncio
    async def test_printing_printer_names_the_short_spool(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        result = await _run(
            ctx, scheduler, deficit_items={item_id}, idle=lambda pid: False, extra_patches=_todo(scheduler)
        )

        assert _dispatched(result) == []
        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_DEFICIT_TEXT} | Busy: X1C-1 · priority in 38 h"
        )
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, None, (PLA,))]

    @pytest.mark.asyncio
    async def test_a_printer_taken_by_a_printing_job_names_it_too(self, ctx):
        await _mode(ctx)
        await _add_item(ctx, printer_id=1, status="printing")
        item_id = await _add_item(ctx, printer_id=1, position=2)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, deficit_items={item_id}, extra_patches=_todo(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_DEFICIT_TEXT} | Busy: X1C-1 · priority in 38 h"
        )

    @pytest.mark.asyncio
    async def test_the_job_behind_it_reads_plain_busy(self, ctx):
        """The printer's reason for the jobs behind stays its own."""
        await _mode(ctx)
        short_item = await _add_item(ctx, printer_id=1, position=1)
        behind = await _add_item(ctx, printer_id=1, position=2, age_hours=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, deficit_items={short_item}, idle=lambda pid: False, extra_patches=_todo(scheduler))

        assert (await _get(ctx, short_item)).waiting_reason.startswith("Waiting for filament: ")
        assert (await _get(ctx, behind)).waiting_reason == "Busy: X1C-1"

    @pytest.mark.asyncio
    async def test_plate_confirmation_keeps_its_own_words(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            deficit_items={item_id},
            idle=lambda pid: False,
            extra_patches=[
                *_todo(scheduler),
                patch(
                    "backend.app.services.print_scheduler._plate_clear_holds",
                    MagicMock(return_value=True),
                ),
            ],
        )

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_DEFICIT_TEXT} | Waiting for plate confirmation: X1C-1 · priority in 38 h"
        )

    @pytest.mark.asyncio
    async def test_an_empty_plate_changer_keeps_its_own_words(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        scheduler._plate_changer_empty = {1: "X1C-1"}

        await _run(
            ctx,
            scheduler,
            deficit_items={item_id},
            extra_patches=[*_todo(scheduler), patch.object(scheduler, "_load_plate_changers", AsyncMock())],
        )

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_DEFICIT_TEXT} | Plate changer empty: X1C-1 · priority in 38 h"
        )

    @pytest.mark.asyncio
    async def test_a_sensor_hold_keeps_its_own_words(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            deficit_items={item_id},
            extra_patches=[
                *_todo(scheduler),
                patch(
                    "backend.app.services.print_scheduler.ha_sensor_manager.blocked_printers",
                    AsyncMock(return_value={1: "Enclosure Door"}),
                ),
            ],
        )

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_DEFICIT_TEXT} | Waiting on Enclosure Door · priority in 38 h"
        )

    @pytest.mark.asyncio
    async def test_the_stored_mapping_is_not_touched(self, ctx):
        """Asked before the mapping is settled: nothing is written to the job."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        ensure = AsyncMock(return_value=None)

        await _run(
            ctx,
            scheduler,
            deficit_items={item_id},
            idle=lambda pid: False,
            extra_patches=[*_todo(scheduler), patch.object(scheduler, "_ensure_ams_mapping", ensure)],
        )

        ensure.assert_not_awaited()
        assert (await _get(ctx, item_id)).ams_mapping is None

    @pytest.mark.asyncio
    async def test_print_anyway_reads_plain_busy(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1, skip_filament_check=True)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, deficit_items={item_id}, idle=lambda pid: False, extra_patches=_todo(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"

    @pytest.mark.asyncio
    async def test_mode_off_keeps_plain_busy(self, ctx):
        await _mode(ctx, on=False)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, deficit_items={item_id}, idle=lambda pid: False, extra_patches=_todo(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"

    @pytest.mark.asyncio
    async def test_idle_then_busy_notifies_once(self, ctx):
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1, age_hours=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for idle in (True, False, True, False):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                deficit_items={item_id},
                idle=lambda pid, idle=idle: idle,
                extra_patches=_todo(scheduler),
            )

        assert " | Busy: X1C-1" in (await _get(ctx, item_id)).waiting_reason
        assert waiting.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("idle_after", [False, True])
    async def test_busy_from_the_first_pass_notifies_once(self, ctx, idle_after):
        """The filament wait is announced once, not also as a new hold reason."""
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1, age_hours=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for idle in (False, idle_after):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                deficit_items={item_id},
                idle=lambda pid, idle=idle: idle,
                extra_patches=_todo(scheduler),
            )

        assert (await _get(ctx, item_id)).waiting_reason.startswith("Waiting for filament: ")
        assert waiting.await_count == 1
