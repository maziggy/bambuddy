"""A pinned job's filament wait names a missing filament next to a short spool (#3966).

Naming only the short spool made the row offer "Print Anyway", which would
print without the filament nobody was asked about.
"""

from unittest.mock import AsyncMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.queue_todo import FilamentHold, TodoFilament
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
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
BROWN = TodoFilament("PLA", "Earth Brown")


@pytest.mark.asyncio
async def test_short_and_missing_are_both_named(ctx):
    await _mode(ctx)
    item_id = await _add_item(ctx, printer_id=1)
    scheduler = PrintScheduler()

    result = await _run(
        ctx,
        scheduler,
        deficit_items={item_id},
        unmatched_items={item_id},
        extra_patches=[
            patch.object(scheduler, "_deficit_todo_filaments", AsyncMock(return_value=[PLA])),
            patch("backend.app.services.print_scheduler.todo_filament_from_requirement", return_value=BROWN),
        ],
    )

    assert _dispatched(result) == []
    assert (await _get(ctx, item_id)).waiting_reason == (
        f"Waiting for filament: {_BROWN_TEXT}, {_DEFICIT_TEXT} · priority in 38 h"
    )
    assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, None, (BROWN, PLA))]


@pytest.mark.asyncio
@pytest.mark.parametrize(("short", "missing", "text"), [(True, False, _DEFICIT_TEXT), (False, True, _BROWN_TEXT)])
async def test_either_alone_reads_as_before(ctx, short, missing, text):
    await _mode(ctx)
    item_id = await _add_item(ctx, printer_id=1)

    await _run(
        ctx,
        PrintScheduler(),
        deficit_items={item_id} if short else set(),
        unmatched_items={item_id} if missing else set(),
    )

    assert (await _get(ctx, item_id)).waiting_reason == f"Waiting for filament: {text} · priority in 38 h"
