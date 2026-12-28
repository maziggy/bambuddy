"""The filament waits added by #3964, #3966 and #3993 carry their filaments to the notification (#3641).

A short spool named next to "Busy", and a missing filament named next to a
short spool, are filament waits like the others: the notification gets the
filaments the reason names, in the reason's order.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.notification_content import NotificationFilament
from backend.app.services.print_scheduler import PrintScheduler, _ams_slot_label
from backend.app.services.queue_todo import ShortTray, TodoFilament
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _BROWN_TEXT,
    _DEFICIT_TEXT,
    _add_item,
    _get,
    _mode,
    _run,
    ctx,  # noqa: F401 - fixture
)

PLA = TodoFilament("PLA", "")
SHORT_PLA = TodoFilament(
    type="PLA",
    color="#B39DDB",
    short=True,
    short_trays=(ShortTray(0, 0, 40.0),),
    required_grams=120.0,
)
SHORT_SLOT = NotificationFilament(type="PLA", slot=_ams_slot_label(0, 0))
BROWN = NotificationFilament(type="PLA", color_hex="Earth Brown")


def _todo(scheduler):
    """The short spools as the To do list records them, and a mapping for the pinned check."""
    return [
        patch.object(scheduler, "_short_filaments_on", AsyncMock(return_value=[SHORT_PLA])),
        patch.object(scheduler, "_deficit_todo_filaments", AsyncMock(return_value=[PLA])),
        patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=[0])),
    ]


@pytest.mark.asyncio
async def test_a_pinned_short_spool_on_a_busy_printer_names_the_slot(ctx):
    """#3964: the pinned job's short spool next to its printer's "Busy"."""
    await _mode(ctx, hours="None")
    item_id = await _add_item(ctx, printer_id=1)
    scheduler = PrintScheduler()

    result = await _run(ctx, scheduler, deficit_items={item_id}, idle=lambda pid: False, extra_patches=_todo(scheduler))

    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert kwargs["waiting_reason"] == f"Waiting for filament: {_DEFICIT_TEXT} | Busy: X1C-1"
    assert kwargs["printer_id"] == 1
    assert kwargs["filaments"] == [SHORT_SLOT]


@pytest.mark.asyncio
async def test_a_model_job_names_the_short_spool_of_a_busy_printer(ctx):
    """#3964: a busy printer of the model whose spool is too short."""
    await _mode(ctx, hours="None")
    await _add_item(ctx)
    scheduler = PrintScheduler()
    status = SimpleNamespace(
        raw_data={"ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "B39DDBFF"}]}]},
        state="IDLE",
    )
    patches = [
        *_todo(scheduler),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)),
    ]

    result = await _run(ctx, scheduler, short={1}, idle=lambda pid: False, extra_patches=patches)

    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert (
        kwargs["waiting_reason"]
        == "Waiting for filament: X1C-1: PLA in A1 (40 g left, needs 120 g) | Busy: X1C-1, X1C-2, X1C-3"
    )
    assert kwargs["filaments"] == [NotificationFilament(type="PLA", color_hex="B39DDBFF", slot="A1")]


@pytest.mark.asyncio
async def test_a_missing_filament_and_a_short_spool_are_both_carried_in_order(ctx):
    """#3966: the missing filament first, then the short spool, as the reason names them."""
    await _mode(ctx, hours="None")
    item_id = await _add_item(ctx, printer_id=1)
    scheduler = PrintScheduler()

    result = await _run(
        ctx,
        scheduler,
        deficit_items={item_id},
        unmatched_items={item_id},
        extra_patches=[patch.object(scheduler, "_deficit_todo_filaments", AsyncMock(return_value=[PLA]))],
    )

    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert kwargs["waiting_reason"] == f"Waiting for filament: X1C-1: {_BROWN_TEXT}, {_DEFICIT_TEXT}"
    assert kwargs["filaments"] == [BROWN, SHORT_SLOT]


@pytest.mark.asyncio
async def test_a_pinned_short_spool_on_a_printer_without_its_card_names_the_slot(ctx):
    """#3993: the "No SD card" hold names the short spool like the other printer holds."""
    await _mode(ctx, hours="None")
    item_id = await _add_item(ctx, printer_id=1)
    scheduler = PrintScheduler()

    async def no_card(db):
        scheduler._no_sd_card = {1: "X1C-1"}

    patches = [*_todo(scheduler), patch.object(scheduler, "_load_no_sd_card", AsyncMock(side_effect=no_card))]

    result = await _run(ctx, scheduler, deficit_items={item_id}, extra_patches=patches)

    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert kwargs["waiting_reason"] == f"Waiting for filament: {_DEFICIT_TEXT} | No SD card or USB drive: X1C-1"
    assert kwargs["printer_id"] == 1
    assert kwargs["filaments"] == [SHORT_SLOT]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attr", "words"),
    [("_plate_changer_empty", "Plate changer empty: X1C-3"), ("_no_sd_card", "No SD card or USB drive: X1C-3")],
    ids=["plate-changer-empty", "no-sd-card"],
)
async def test_a_model_job_names_the_short_spool_of_a_printer_that_cannot_take_it(ctx, attr, words):
    """#4020: a printer out of plates or without its card, and short, names its short spool."""
    await _mode(ctx, hours="None")
    await _add_item(ctx)
    scheduler = PrintScheduler()
    setattr(scheduler, attr, {3: "X1C-3"})
    status = SimpleNamespace(
        raw_data={"ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "B39DDBFF"}]}]},
        state="IDLE",
    )
    patches = [
        *_todo(scheduler),
        patch.object(scheduler, "_load_plate_changers", AsyncMock()),
        patch.object(scheduler, "_load_no_sd_card", AsyncMock()),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)),
    ]

    result = await _run(ctx, scheduler, short={3}, idle=lambda pid: pid == 3, extra_patches=patches)

    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert kwargs["waiting_reason"] == (
        f"Waiting for filament: X1C-3: PLA in A1 (40 g left, needs 120 g) | {words} | Busy: X1C-1, X1C-2"
    )
    assert kwargs["filaments"] == [NotificationFilament(type="PLA", color_hex="B39DDBFF", slot="A1")]


@pytest.mark.asyncio
async def test_a_pinned_job_on_a_busy_printer_carries_the_missing_filament_before_the_short_spool(ctx):
    """#4020: on a taken printer the missing filament is named next to the short spool, first."""
    await _mode(ctx, hours="None")
    item_id = await _add_item(ctx, printer_id=1)
    scheduler = PrintScheduler()

    result = await _run(
        ctx,
        scheduler,
        deficit_items={item_id},
        unmatched_items={item_id},
        idle=lambda pid: False,
        extra_patches=_todo(scheduler),
    )

    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert kwargs["waiting_reason"] == f"Waiting for filament: {_BROWN_TEXT}, {_DEFICIT_TEXT} | Busy: X1C-1"
    assert kwargs["printer_id"] == 1
    assert kwargs["filaments"] == [BROWN, SHORT_SLOT]


@pytest.mark.asyncio
async def test_a_model_job_that_lost_its_filament_after_the_printer_was_taken_carries_it(ctx):
    """#3587: the matcher found enough filament, the check on the taken printer does not."""
    await _mode(ctx, hours="None")
    item_id = await _add_item(ctx)
    scheduler = PrintScheduler()

    result = await _run(
        ctx,
        scheduler,
        deficit_items={item_id},
        unmatched_items={item_id},
        extra_patches=_todo(scheduler),
    )

    assert (await _get(ctx, item_id)).printer_id is None
    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert kwargs["waiting_reason"] == f"Waiting for filament: X1C-1: {_BROWN_TEXT}, {_DEFICIT_TEXT}"
    assert kwargs["filaments"] == [BROWN, SHORT_SLOT]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"printer_id": 1}, {}], ids=["pinned", "model"])
async def test_filament_still_to_be_loaded_into_a_hotend_is_carried(ctx, fields):
    """#4051: the slots a P3C job waits for, with what the AMS 3P reports in them."""
    await _mode(ctx, hours="None", on=False)
    await _add_item(ctx, ams_mapping="[37, 38, 39]", **fields)
    scheduler = PrintScheduler()
    trays = [
        {"id": "0", "tray_type": "PLA", "tray_color": "B39DDBFF"},
        {"id": "1", "tray_type": "PETG", "tray_color": "000000FF"},
        {"id": "2", "tray_type": "PETG", "tray_color": "FFFFFFFF"},
    ]
    status = SimpleNamespace(
        state="IDLE",
        subtask_id=None,
        gcode_file=None,
        raw_data={"ams": [{"id": "33", "info": "140001007", "tray": trays}]},
        nozzle_rack=[{"id": 16, "snow": 0x2101}],  # slot 2 is in a hotend
    )

    async def mapped(_db, _printer_id, item):
        item.ams_mapping = "[37, 38, 39]"

    patches = [
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)),
        patch.object(scheduler, "_ensure_ams_mapping", mapped),
        patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=[37, 38, 39])),
    ]

    result = await _run(ctx, scheduler, idle=lambda pid: pid == 1, extra_patches=patches)

    result.waiting.assert_awaited_once()
    kwargs = result.waiting.await_args.kwargs
    assert kwargs["waiting_reason"] == "Waiting for filament to be loaded: X1C-1 B-1, B-3"
    assert kwargs["filaments"] == [
        NotificationFilament(type="PLA", color_hex="B39DDBFF", slot="B-1"),
        NotificationFilament(type="PETG", color_hex="FFFFFFFF", slot="B-3"),
    ]
