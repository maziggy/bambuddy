"""What a job waits for stays named while its printer cannot take it (#4020).

Follow-up to #3964, with Loaded filament first on:

1. An "Any <model>" job whose only printer with its filament is out of plates
   or without a card, and short there, read only "Plate changer empty" (or "No
   SD card"): no filament hold, no "To do" entry, no filament-wait notice. The
   short spool is now named next to it, as for a busy printer.
2. A job pinned to a printer that is taken named its short spool but not a
   filament that is not loaded, so the row offered "Print Anyway" and the "To
   do" list left out the filament to load. Both are named now, as on an idle
   printer (#3966).
"""

from unittest.mock import AsyncMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.queue_todo import FilamentHold, TodoFilament, todo_filament_from_requirement
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _BROWN,
    _BROWN_TEXT,
    _DEFICIT_TEXT,
    _add_item,
    _dispatched,
    _get,
    _mode,
    _run,
    ctx,  # noqa: F401 - fixture
)

PLA = TodoFilament("PLA", "")
BROWN = todo_filament_from_requirement(_BROWN[0])
SHORT = "(needs more filament)"


def _todo(scheduler):
    return [
        patch.object(scheduler, "_short_filaments_on", AsyncMock(return_value=[PLA])),
        patch.object(scheduler, "_deficit_todo_filaments", AsyncMock(return_value=[PLA])),
        patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=[0])),
        patch.object(scheduler, "_load_plate_changers", AsyncMock()),
        patch.object(scheduler, "_load_no_sd_card", AsyncMock()),
    ]


class TestModelJobOnAPrinterThatCannotTakeIt:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("attr", "words"),
        [("_plate_changer_empty", "Plate changer empty: X1C-3"), ("_no_sd_card", "No SD card or USB drive: X1C-3")],
        ids=["plate-changer-empty", "no-sd-card"],
    )
    async def test_its_short_spool_is_named_with_its_hold(self, ctx, attr, words):
        await _mode(ctx)
        item_id = await _add_item(ctx)
        scheduler = PrintScheduler()
        setattr(scheduler, attr, {3: "X1C-3"})
        waiting = AsyncMock()

        result = await _run(
            ctx, scheduler, short={3}, unmatched_on={1, 2}, waiting=waiting, extra_patches=_todo(scheduler)
        )

        assert _dispatched(result) == []
        reason = (await _get(ctx, item_id)).waiting_reason
        assert f"X1C-3 {SHORT}" in reason
        assert words in reason
        assert FilamentHold(item_id, 3, "X1C", (PLA,)) in scheduler.filament_holds_snapshot()[item_id]

    @pytest.mark.asyncio
    async def test_without_a_short_spool_it_keeps_its_own_words(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx)
        scheduler = PrintScheduler()
        scheduler._plate_changer_empty = {3: "X1C-3"}

        await _run(ctx, scheduler, unmatched_on={1, 2}, extra_patches=_todo(scheduler))

        reason = (await _get(ctx, item_id)).waiting_reason
        assert SHORT not in reason
        assert "Plate changer empty: X1C-3" in reason
        assert scheduler.filament_holds_snapshot().get(item_id) in (None, [])


class TestPinnedJobOnATakenPrinter:
    @pytest.mark.asyncio
    async def test_a_filament_not_loaded_is_named_before_the_short_spool(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            deficit_items={item_id},
            unmatched_items={item_id},
            idle=lambda pid: False,
            extra_patches=_todo(scheduler),
        )

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_BROWN_TEXT}, {_DEFICIT_TEXT} | Busy: X1C-1 · priority in 38 h"
        )
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, None, (BROWN, PLA))]

    @pytest.mark.asyncio
    async def test_lacking_nothing_it_reads_plain_busy(self, ctx):
        """Nothing short and nothing missing; a missing filament alone is named (#4077)."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, idle=lambda pid: False, extra_patches=_todo(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"
