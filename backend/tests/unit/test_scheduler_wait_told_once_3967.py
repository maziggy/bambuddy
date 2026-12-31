"""A queue wait is told once per printer or model and kind of ask (#3967).

"Queue Job Waiting" and "Filament Out of Stock" went out once per job, once per
copy, again after every refused upload and again after every busy/idle change of
a printer, for the same thing to do. One test per numbered case of the issue
("Sent too often", cases 1-4), plus the cases that must still be told.
"""

import json
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import selectinload

from backend.app.core.filament_scope import file_hold_message
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.services.bambu_ftp import FtpFailureKind
from backend.app.services.inventory_stock import StockEntry
from backend.app.services.print_scheduler import (
    _FILAMENT,
    _HAS_PRIORITY,
    _NO_STOCK_SUFFIX,
    _STOCK,
    PrintScheduler,
    _asks_for,
    _asks_of,
    _wait_asks,
    _WaitNotices,
)
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _add_item,
    _get,
    _mode,
    _run,
    _set,
    ctx,  # noqa: F401 - fixture
)
from backend.tests.unit.test_scheduler_out_of_stock_3590 import FORCED, MISSING, _entries

STOCK = "backend.app.services.notification_service.notification_service.on_filament_out_of_stock"
WAITING = "backend.app.services.notification_service.notification_service.on_queue_job_waiting"
PLATE = "Waiting for plate confirmation: X1C-1"


def _told(mock) -> list[str]:
    return [c.kwargs["waiting_reason"] for c in mock.await_args_list]


# A forced colour and a preferred one: the waiting reason names the printer
# lacking the forced colour even while another printer is busy.
FORCED_AND_PREFERRED = json.dumps([FORCED[0], {"slot_id": 2, "type": "PETG", "color": "#0000FF", "color_name": "Blue"}])


def _plate_on(pids):
    return patch(
        "backend.app.services.print_scheduler._plate_clear_holds",
        MagicMock(side_effect=lambda pid, req: pid in pids),
    )


def _colour_missing_on(pids):
    """The forced colour of FORCED is missing on the printers in *pids* and loaded elsewhere."""

    def pairs(printer_id, overrides, raw=None, external_only=False):
        return [(MISSING[0], FORCED[0])] if printer_id in pids else []

    return MagicMock(side_effect=pairs)


def _stock_patches(scheduler, missing_on, stock, left=(0, 0.0)):
    """The forced colour missing on *missing_on*, *left* of it in the inventory, and the out-of-stock notice."""
    return [
        patch.object(scheduler, "_missing_force_color_pairs", _colour_missing_on(missing_on)),
        # The printers with the forced colour have the preferred one too, and
        # every printer has the types: only the forced colour is missing.
        patch.object(scheduler, "_get_missing_filament_types", MagicMock(return_value=[])),
        patch.object(
            scheduler,
            "_count_override_color_matches",
            MagicMock(side_effect=lambda pid, *a, **k: 0 if pid in missing_on else 1),
        ),
        _entries(left),
        patch(STOCK, stock),
    ]


async def _plates(ctx, pid, remaining):
    async with ctx.session_maker() as db:
        await db.execute(update(Printer).where(Printer.id == pid).values(plate_capacity=5, plates_remaining=remaining))
        await db.commit()


async def _status(ctx, item_id, status):
    async with ctx.session_maker() as db:
        await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(status=status))
        await db.commit()


async def _refuse(ctx, scheduler, item_id, pid, waiting):
    """The upload of *item_id* to printer *pid* was refused, as the dispatch reports it."""
    async with ctx.session_maker() as db:
        item = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
        printer = (await db.execute(select(Printer).where(Printer.id == pid))).scalar_one()
        assert item.printer_id == pid, "the pass before must have matched the job to this printer"
        with (
            patch(WAITING, waiting),
            patch("backend.app.services.print_scheduler.ws_manager.send_queue_item_failed", AsyncMock()),
        ):
            await scheduler._requeue_after_upload_refused(db, item, printer, "refused", None, FtpFailureKind.NETWORK)


# ---------------------------------------------------------------------------
# Case 1: one notice per job on the same printer
# ---------------------------------------------------------------------------


class TestCase1OnePerPrinter:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("filament_first", [False, True])
    async def test_one_plate_is_told_once_for_five_jobs_on_the_printer(self, ctx, filament_first):
        await _mode(ctx, on=filament_first, hours=None)
        for position in range(1, 6):
            await _add_item(ctx, printer_id=1, position=position)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False)
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])

        assert _told(waiting) == [PLATE]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("position", [1, 9])
    async def test_a_job_queued_later_in_front_or_behind_does_not_tell_the_plate_again(self, ctx, position):
        await _mode(ctx, on=False, hours=None)
        await _add_item(ctx, printer_id=1, position=5)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])

        await _add_item(ctx, printer_id=1, position=position)
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])

        assert _told(waiting) == [PLATE]

    @pytest.mark.asyncio
    async def test_each_plate_is_told_once(self, ctx):
        """The printer prints in between: the next plate is something new to do."""
        await _mode(ctx, on=False, hours=None)
        for position in range(1, 5):
            await _add_item(ctx, printer_id=1, position=position)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        per_plate = []
        for _ in range(3):
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False)
            before = waiting.await_count
            for _ in range(2):
                await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])
            per_plate.append(waiting.await_count - before)
        assert per_plate == [1, 1, 1]

    @pytest.mark.asyncio
    async def test_a_printer_offline_twice_is_told_twice_as_before(self, ctx):
        """The documented `hold_item` behaviour stays: it went wrong twice."""
        await _mode(ctx, on=False, hours=None)
        await _add_item(ctx, printer_id=1)
        await _add_item(ctx, printer_id=1, position=2)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        for offline in (True, False, True):
            await _run(
                ctx, scheduler, waiting=waiting, idle=lambda pid: False, connected=lambda pid, off=offline: not off
            )
        assert _told(waiting) == ["Offline, no Auto On smart plug: X1C-1"] * 2

    @pytest.mark.asyncio
    async def test_another_printer_is_told_on_its_own(self, ctx):
        await _mode(ctx, on=False, hours=None)
        await _add_item(ctx, printer_id=1)
        await _add_item(ctx, printer_id=2, position=2)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1, 2})])
        assert sorted(_told(waiting)) == [PLATE, "Waiting for plate confirmation: X1C-2"]


# ---------------------------------------------------------------------------
# Case 2: one notice per copy
# ---------------------------------------------------------------------------


class TestCase2OnePerCopy:
    @pytest.mark.asyncio
    async def test_a_pinned_filament_wait_is_told_once_for_all_copies(self, ctx):
        """Loaded filament first, no maximum wait: five copies on X1C-1 lacking the filament."""
        await _mode(ctx, hours="None")
        ids = [await _add_item(ctx, printer_id=1, position=n) for n in range(1, 6)]
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        for _ in range(2):
            await _run(ctx, scheduler, waiting=waiting, unmatched_items=set(ids))
        told = _told(waiting)
        assert len(told) == 1 and told[0].startswith("Waiting for filament: "), told

    @pytest.mark.asyncio
    async def test_any_model_copies_with_every_printer_offline_are_told_once(self, ctx):
        await _mode(ctx, on=False, hours=None)
        for n in range(1, 6):
            await _add_item(ctx, position=n)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        for _ in range(2):
            await _run(ctx, scheduler, waiting=waiting, connected=lambda pid: pid > 3)
        assert _told(waiting) == ["Offline, no Auto On smart plug: X1C-1, X1C-2, X1C-3"]

    @pytest.mark.asyncio
    async def test_out_of_stock_is_told_once_for_all_copies(self, ctx):
        await _mode(ctx, on=False, hours=None)
        await _set(ctx, "filament_override_inventory", "true")
        for n in range(1, 4):
            await _add_item(ctx, position=n, filament_overrides=json.dumps(FORCED))
        scheduler = PrintScheduler()
        stock, waiting = AsyncMock(), AsyncMock()
        for _ in range(2):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                extra_patches=_stock_patches(scheduler, {1, 2, 3}, stock, (0, 0.0)),
            )
        assert stock.await_count == 1
        assert stock.await_args.kwargs["filament"] == MISSING[0]
        assert len(_told(waiting)) == 1

    @pytest.mark.asyncio
    async def test_copies_gaining_priority_in_one_pass_are_told_once(self, ctx):
        await _mode(ctx, hours="48")
        for n in range(1, 4):
            await _add_item(ctx, position=n, age_hours=49)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, unmatched_on={1, 2, 3})
        told = _told(waiting)
        assert len(told) == 1 and told[0].endswith(_HAS_PRIORITY), told


class TestStagedCopies:
    @pytest.mark.asyncio
    async def test_copies_staged_for_a_missing_filament_are_told_once(self, ctx):
        """Loaded filament first off: each copy is staged for the user to start, the filament is told once."""
        await _mode(ctx, on=False, hours=None)
        first = await _add_item(ctx, printer_id=1, position=1)
        lib_id = (await _get(ctx, first)).library_file_id
        ids = [first] + [await _add_item(ctx, printer_id=1, position=n, library_file_id=lib_id) for n in (2, 3)]
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting, unmatched_items=set(ids))
        assert all([(await _get(ctx, i)).manual_start for i in ids])
        assert len(_told(waiting)) == 1, _told(waiting)


class TestStagedAndLoadedInBetween:
    """A staged job keeps its reason until it is started. The filament being on its printer
    in between ends the ask all the same: running out again is new for the next job."""

    BLUE = {"slot_id": 2, "type": "PLA", "color": "#0000FF", "color_name": "Blue", "force_color_match": True}

    async def _pass(self, ctx, scheduler, waiting, stock, *, mapping=None, reported=True, grams=None, match=None):
        """One pass in which X1C-1 to 3 have the filaments of *mapping* loaded (None: neither).

        *grams*: what the inventory has, by colour (default none). *match*: the
        mock standing in for the matcher, instead of *mapping* on every printer.
        """
        match = match or AsyncMock(return_value=mapping)

        def trays(status):
            return [{"global_tray_id": 0, "type": "PLA", "color": str(mapping)}] if reported else []

        await _run(
            ctx,
            scheduler,
            waiting=waiting,
            real_unmatched=True,
            extra_patches=[
                patch.object(scheduler, "_compute_ams_mapping_for_printer", match),
                patch.object(scheduler, "_build_loaded_filaments", MagicMock(side_effect=trays)),
                patch(
                    "backend.app.services.print_scheduler.printer_manager.get_status",
                    MagicMock(return_value=SimpleNamespace(raw_data={}, fila_switch=None)),
                ),
                # A model job is matched to a printer and staged by the check after it.
                patch.object(scheduler, "_missing_force_color_pairs", MagicMock(return_value=[])),
                patch.object(scheduler, "_get_missing_filament_types", MagicMock(return_value=[])),
                patch.object(
                    scheduler,
                    "_stock_entries",
                    AsyncMock(
                        return_value=[
                            StockEntry("PLA", color, "", "", "", None, None, None, bool(left), left)
                            for color in ("#8B5A2B", "#0000FF")
                            for left in [(grams or {}).get(color, 0.0)]
                        ]
                    ),
                ),
                patch(STOCK, stock),
            ],
        )

    async def _staged(self, ctx, fields, overrides=FORCED, position=1):
        return await _add_item(ctx, position=position, filament_overrides=json.dumps(overrides), **fields)

    async def _start(self, ctx):
        await _mode(ctx, on=False, hours=None)
        await _set(ctx, "filament_override_inventory", "true")
        return PrintScheduler(), AsyncMock(), AsyncMock()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fields", [{"printer_id": 1}, {}], ids=["pinned", "model"])
    @pytest.mark.parametrize("restart", [False, True])
    async def test_running_out_again_is_told_to_the_next_job(self, ctx, fields, restart):
        scheduler, waiting, stock = await self._start(ctx)
        first = await self._staged(ctx, fields)
        for _ in range(2):
            await self._pass(ctx, scheduler, waiting, stock)
        reason = (await _get(ctx, first)).waiting_reason
        assert reason == ("X1C-1 needs " if fields else "Needs ") + f"PLA Earth Brown{_NO_STOCK_SUFFIX}"
        assert (waiting.await_count, stock.await_count) == (1, 1)

        # Loaded, and another job prints with it; the first stays staged with its reason.
        printing = await _add_item(ctx, printer_id=1, position=2)
        await self._pass(ctx, scheduler, waiting, stock, mapping=[0])
        await _status(ctx, printing, "completed")
        assert (await _get(ctx, first)).waiting_reason == reason
        if restart:
            scheduler = PrintScheduler()

        # Used up again: the next job tells it, its copy does not.
        for position in (3, 4):
            await self._staged(ctx, fields, position=position)
        await self._pass(ctx, scheduler, waiting, stock)
        await self._pass(ctx, scheduler, waiting, stock)
        assert (waiting.await_count, stock.await_count) == (2, 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reported", [True, False], ids=["another-filament", "no-trays-reported"])
    async def test_not_loaded_in_between_is_not_told_again(self, ctx, reported):
        scheduler, waiting, stock = await self._start(ctx)
        await self._staged(ctx, {"printer_id": 1})
        await self._pass(ctx, scheduler, waiting, stock)
        await self._pass(ctx, scheduler, waiting, stock, mapping=None if reported else [0], reported=reported)

        await self._staged(ctx, {"printer_id": 1}, position=2)
        await self._pass(ctx, scheduler, waiting, stock)
        assert (waiting.await_count, stock.await_count) == (1, 1)

    @pytest.mark.asyncio
    async def test_one_of_two_filaments_loaded_ends_only_its_stock(self, ctx):
        """The job lacks brown and blue. Brown was there in between, blue was not."""
        scheduler, waiting, stock = await self._start(ctx)
        await self._staged(ctx, {"printer_id": 1}, [*FORCED, self.BLUE])
        await self._pass(ctx, scheduler, waiting, stock)
        await self._pass(ctx, scheduler, waiting, stock, mapping=[0, -1])

        await self._staged(ctx, {"printer_id": 1}, [{**self.BLUE, "slot_id": 1}], position=2)
        await self._pass(ctx, scheduler, waiting, stock)
        assert (waiting.await_count, stock.await_count) == (2, 1)
        await self._staged(ctx, {"printer_id": 1}, position=3)
        await self._pass(ctx, scheduler, waiting, stock)
        assert (waiting.await_count, stock.await_count) == (3, 2)
        assert stock.await_args.kwargs["filament"] == "PLA Earth Brown"

    @pytest.mark.asyncio
    async def test_a_filament_loaded_all_along_keeps_the_ask(self, ctx):
        """The job lacks brown; its blue was loaded from the start. That says nothing of the brown."""
        scheduler, waiting, stock = await self._start(ctx)
        for position in (1, 2):
            fields = {"printer_id": 1, "ams_mapping": "[-1, 1]"}
            item_id = await self._staged(ctx, fields, [*FORCED, self.BLUE], position)
            for _ in range(2):
                await self._pass(ctx, scheduler, waiting, stock, mapping=[-1, 1])
            assert (await _get(ctx, item_id)).waiting_reason == f"X1C-1 needs PLA Earth Brown{_NO_STOCK_SUFFIX}"
        assert (waiting.await_count, stock.await_count) == (1, 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fields", [{"printer_id": 1}, {}], ids=["pinned", "model"])
    async def test_bought_and_used_up_again_is_out_of_stock_again(self, ctx, fields):
        """The staged job keeps its "none left in inventory"; a spool bought in between ends it."""
        scheduler, waiting, stock = await self._start(ctx)
        await self._staged(ctx, fields)
        await self._pass(ctx, scheduler, waiting, stock)
        for grams in ({"#0000FF": 500.0}, {}):  # another filament bought: nothing new
            await self._staged(ctx, fields, position=2)
            await self._pass(ctx, scheduler, waiting, stock, grams=grams)
        assert (waiting.await_count, stock.await_count) == (1, 1)

        await self._pass(ctx, scheduler, waiting, stock, grams={"#8B5A2B": 500.0})
        await self._staged(ctx, fields, position=3)
        await self._pass(ctx, scheduler, waiting, stock)
        # Loading it was asked for already; that none is left is new.
        assert stock.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bought", ["#8B5A2B", "#0000FF"])
    async def test_any_approved_colour_bought_ends_it(self, ctx, bought):
        """Brown or blue will do (#3721), and neither was left."""
        scheduler, waiting, stock = await self._start(ctx)
        either = [{**FORCED[0], "alt_colors": [{"color": "#0000FF", "color_name": "Blue"}]}]
        await self._staged(ctx, {"printer_id": 1}, either)
        await self._pass(ctx, scheduler, waiting, stock)
        await self._pass(ctx, scheduler, waiting, stock, grams={bought: 500.0})
        await self._staged(ctx, {"printer_id": 1}, either, position=2)
        await self._pass(ctx, scheduler, waiting, stock)
        assert stock.await_count == 2

    @pytest.mark.asyncio
    async def test_buying_one_of_two_filaments_ends_only_its_stock(self, ctx):
        """The job lacks brown and blue. Blue is bought: the brown stays told."""
        scheduler, waiting, stock = await self._start(ctx)
        item_id = await self._staged(ctx, {"printer_id": 1}, [*FORCED, self.BLUE])
        await self._pass(ctx, scheduler, waiting, stock)
        asks = {text for _, kind, text in scheduler._wait_notices.held_by(item_id) if kind == _STOCK}
        assert asks == {"PLA Earth Brown", "PLA Blue"}
        await self._pass(ctx, scheduler, waiting, stock, grams={"#0000FF": 500.0})
        asks = {text for _, kind, text in scheduler._wait_notices.held_by(item_id) if kind == _STOCK}
        assert asks == {"PLA Earth Brown"}

    @pytest.mark.asyncio
    async def test_an_unread_inventory_does_not_end_out_of_stock(self, ctx):
        scheduler, waiting, stock = await self._start(ctx)
        await self._staged(ctx, {"printer_id": 1})
        await self._pass(ctx, scheduler, waiting, stock)
        with patch.object(scheduler, "_has_stock", wraps=scheduler._has_stock) as has_stock:
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                extra_patches=[patch.object(scheduler, "_stock_entries", AsyncMock(return_value=None))],
            )
        assert has_stock.await_count == 1
        await self._staged(ctx, {"printer_id": 1}, position=2)
        await self._pass(ctx, scheduler, waiting, stock)
        assert stock.await_count == 1

    @pytest.mark.asyncio
    async def test_the_trays_are_matched_again_only_when_they_changed(self, ctx):
        scheduler, waiting, stock = await self._start(ctx)
        item_id = await self._staged(ctx, {"printer_id": 1})
        await self._pass(ctx, scheduler, waiting, stock)
        match = AsyncMock(return_value=None)
        with patch.object(scheduler, "_get_filament_requirements", AsyncMock(return_value=[])) as read:
            await self._pass(ctx, scheduler, waiting, stock, match=match)
            first = (match.await_count, read.await_count)
            for _ in range(3):
                await self._pass(ctx, scheduler, waiting, stock, match=match)
            assert (match.await_count, read.await_count) == first
            await self._pass(ctx, scheduler, waiting, stock, match=match, mapping=[0])  # other trays
            assert match.await_count > first[0]
        await _status(ctx, item_id, "cancelled")
        await _add_item(ctx, printer_id=2)
        await self._pass(ctx, scheduler, waiting, stock)
        assert scheduler._staged_loaded == {}

    @pytest.mark.asyncio
    async def test_a_version_for_another_model_is_asked_on_that_models_printers(self, ctx):
        """Staged for X1C or P1S. The brown is loaded on the P1S only, for the P1S version's file."""
        scheduler, waiting, stock = await self._start(ctx)
        async with ctx.session_maker() as db:
            p1s = Printer(name="P1S-1", serial_number="P1S1", ip_address="10.0.0.9", access_code="1", model="P1S")
            db.add(p1s)
            await db.commit()
            p1s_id = p1s.id
        item_id = await _add_item(ctx, variants=["X1C", "P1S"], manual_start=True)
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps(FORCED)))
            await db.execute(
                update(PrintQueueItem)
                .where(PrintQueueItem.id == item_id)
                .values(waiting_reason=f"Needs PLA Earth Brown{_NO_STOCK_SUFFIX}")
            )
            await db.commit()
        before = await _get(ctx, item_id)
        asked = []

        async def match(db, printer_id, item):
            asked.append((printer_id, item.library_file_id))
            return [0] if printer_id == p1s_id else None

        async with ctx.session_maker() as db:
            item = await db.get(
                PrintQueueItem,
                item_id,
                options=[selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file)],
            )
            files = {v.target_model: v.library_file_id for v in item.variants}
            notices = scheduler._wait_notices
            scope = ("model", ("P1S", "X1C"))
            notices.claim(item_id, scope, {(_STOCK, "PLA Earth Brown")})
            with (
                patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(side_effect=match)),
                patch.object(scheduler, "_tray_state", MagicMock(return_value=(("tray",),))),
            ):
                await scheduler._release_loaded_staged_waits(db, [item])
            assert not db.dirty, "the staged job's own row stays as it is"
        assert (p1s_id, files["P1S"]) in asked and (1, files["X1C"]) in asked
        assert (p1s_id, files["X1C"]) not in asked and (1, files["P1S"]) not in asked
        assert notices.held_by(item_id) == set()
        assert (await _get(ctx, item_id)).library_file_id == before.library_file_id

    @pytest.mark.asyncio
    async def test_a_failing_query_does_not_take_the_pass_with_it(self, ctx):
        """The read runs in a savepoint: what it did is undone, and the rest of the pass still commits."""
        scheduler, waiting, stock = await self._start(ctx)
        staged = await self._staged(ctx, {"printer_id": 1})
        await self._pass(ctx, scheduler, waiting, stock)
        other = await _add_item(ctx, printer_id=2, position=2)

        async def failing(db, item, printers):
            await db.execute(text(f"UPDATE print_queue SET position = 99 WHERE id = {staged}"))
            await db.execute(text("SELECT * FROM no_such_table"))

        with patch.object(scheduler, "_staged_filaments_loaded", AsyncMock(side_effect=failing)) as read:
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False)
        assert read.await_count == 1
        assert (await _get(ctx, staged)).position == 1
        assert (await _get(ctx, other)).waiting_reason == "Busy: X1C-2"

    @pytest.mark.asyncio
    async def test_a_failed_read_keeps_what_was_told(self, ctx):
        scheduler, waiting, stock = await self._start(ctx)
        await self._staged(ctx, {"printer_id": 1})
        await self._pass(ctx, scheduler, waiting, stock)
        with patch.object(scheduler, "_staged_filaments_loaded", AsyncMock(side_effect=RuntimeError("db"))):
            await self._pass(ctx, scheduler, waiting, stock)

        await self._staged(ctx, {"printer_id": 1}, position=2)
        await self._pass(ctx, scheduler, waiting, stock)
        assert (waiting.await_count, stock.await_count) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_fails", [False, True])
async def test_a_job_that_left_is_read_as_not_started_when_the_read_fails(ctx, read_fails):
    """Jobs A and B were told the brown on X1C-1, and A printed. When that cannot be read,
    B keeps the ask: telling it twice is what this is here to stop."""
    printed = await _add_item(ctx, printer_id=1, status="completed")
    waits = await _add_item(ctx, printer_id=1, position=2)
    scheduler = PrintScheduler()
    notices = scheduler._wait_notices
    asks = {(_FILAMENT, "PLA Earth Brown")}
    for item_id in (printed, waits):
        notices.claim(item_id, ("printer", 1), asks)

    async with ctx.session_maker() as db:
        failing = patch.object(db, "execute", AsyncMock(side_effect=RuntimeError("db"))) if read_fails else None
        with failing or nullcontext():
            await scheduler._prune_wait_notices(db, {waits})

    told = {(("printer", 1), _FILAMENT, "PLA Earth Brown")}
    assert notices.held_by(waits) == (told if read_fails else set())
    assert notices.held_by(printed) == set()


class TestDifferentJobs:
    """Copies share what they ask for; other jobs only where the ask says the same thing."""

    @pytest.mark.asyncio
    async def test_two_jobs_short_on_one_printer_are_each_told(self, ctx):
        """A short spool does not say which spool: another job may need another one."""
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1)
        second = await _add_item(ctx, printer_id=1, position=2)
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting, deficit_items={first, second})
        assert len(_told(waiting)) == 2, _told(waiting)

    @pytest.mark.asyncio
    async def test_copies_short_on_one_printer_are_told_once(self, ctx):
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1)
        lib_id = (await _get(ctx, first)).library_file_id
        second = await _add_item(ctx, printer_id=1, position=2, library_file_id=lib_id)
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting, deficit_items={first, second})
        assert len(_told(waiting)) == 1, _told(waiting)

    @pytest.mark.asyncio
    async def test_a_copy_tells_again_once_the_ask_ended_while_another_copy_uploads(self, ctx):
        """X1C-3 (no plug) is told offline; copy A goes to X1C-1 with a slow upload, X1C-3 comes
        back and prints, then goes off again: copy B tells it again, as a single job would."""
        await _mode(ctx, on=False, hours=None)
        first = await _add_item(ctx, position=1)
        await _add_item(ctx, position=2)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, connected=lambda pid: pid != 3)
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid == 1, connected=lambda pid: pid != 3)
        assert (await _get(ctx, first)).printer_id == 1
        scheduler._inflight[first] = (MagicMock(), 1)
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False)
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, connected=lambda pid: pid != 3)
        offline = "Busy: X1C-1, X1C-2 | Offline, no Auto On smart plug: X1C-3"
        assert _told(waiting) == [offline, offline]


class TestAskEndedByAPrint:
    """What a printer that took a job asked for is done, so the same ask later is new."""

    @pytest.mark.asyncio
    async def test_a_filament_needed_again_after_a_job_printed_it_is_told_again(self, ctx):
        """A and B wait for the brown on X1C-1; it is loaded and A prints it, B waits behind the
        busy printer. The brown runs out and C needs it too: that is a new wait."""
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1)
        second = await _add_item(ctx, printer_id=1, position=2)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={first, second})
        assert len(_told(waiting)) == 1, _told(waiting)

        await _run(ctx, scheduler, waiting=waiting)
        assert (await _get(ctx, first)).printer_id == 1
        await _status(ctx, first, "printing")
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False)
        await _status(ctx, first, "completed")

        third = await _add_item(ctx, printer_id=1, position=3)
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={second, third})
        told = _told(waiting)
        assert len(told) == 2 and told[-1].startswith("Waiting for filament: "), told

    @pytest.mark.asyncio
    async def test_a_filament_needed_again_after_a_copy_printed_it_is_told_again_for_a_model(self, ctx):
        """Two "Any X1C" copies wait for the white on every X1C. It is loaded on X1C-1 and copy A
        prints it while B waits behind busy printers. The white runs out: B's wait is new."""
        await _mode(ctx, on=False, hours=None)
        first = await _add_item(ctx, position=1)
        await _add_item(ctx, position=2)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        every = {1, 2, 3}
        await _run(ctx, scheduler, waiting=waiting, unmatched_on=every, idle=lambda pid: pid in every)
        await _run(ctx, scheduler, waiting=waiting, unmatched_on={2, 3}, idle=lambda pid: pid == 1)
        assert (await _get(ctx, first)).printer_id == 1
        await _status(ctx, first, "printing")
        await _run(ctx, scheduler, waiting=waiting, unmatched_on={2, 3}, idle=lambda pid: False)
        await _status(ctx, first, "completed")
        await _run(ctx, scheduler, waiting=waiting, unmatched_on=every, idle=lambda pid: pid in every)

        told = _told(waiting)
        assert len(told) == 2 and told[-1].startswith("Waiting for filament: X1C-1 (needs PLA #FFFFFF)"), told

    @pytest.mark.asyncio
    async def test_offline_again_after_a_refused_upload_is_told_again(self, ctx):
        """X1C-1 is off and told; it comes back and takes the job, refuses the upload, and goes off again."""
        await _mode(ctx, on=False, hours=None)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        offline = "Offline, no Auto On smart plug: X1C-1"
        await _run(ctx, scheduler, waiting=waiting, connected=lambda pid: pid != 1)
        await _run(ctx, scheduler, waiting=waiting)
        await _refuse(ctx, scheduler, item_id, 1, waiting)
        scheduler._upload_backoff.pop(1)  # the retry window has run out
        await _run(ctx, scheduler, waiting=waiting, connected=lambda pid: pid != 1)

        assert [r for r in _told(waiting) if r == offline] == [offline, offline], _told(waiting)


# ---------------------------------------------------------------------------
# Case 3: again after every refused upload
# ---------------------------------------------------------------------------


class TestCase3RefusedUpload:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("slow_upload", [False, True])
    async def test_the_plate_changer_is_not_told_again_after_a_refusal(self, ctx, slow_upload):
        """Plate changer empty on X1C-2, X1C-1 and X1C-3 print. X1C-3 frees up, takes the job, refuses it."""
        await _mode(ctx, on=False, hours=None)
        await _plates(ctx, 2, 0)
        item_id = await _add_item(ctx)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid == 2)
        assert _told(waiting) == ["Plate changer empty: X1C-2 | Busy: X1C-1, X1C-3"]

        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid in (2, 3))
        if slow_upload:
            # The upload outlasts a pass, and the queue empties meanwhile.
            scheduler._inflight[item_id] = (MagicMock(), 3)
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid == 2)
            del scheduler._inflight[item_id]
        await _refuse(ctx, scheduler, item_id, 3, waiting)
        refused = _told(waiting)[-1]
        assert "X1C-3" in refused
        for _ in range(3):
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid in (2, 3))

        assert "Plate changer empty: X1C-2" in (await _get(ctx, item_id)).waiting_reason
        assert _told(waiting) == ["Plate changer empty: X1C-2 | Busy: X1C-1, X1C-3", refused]

    @pytest.mark.asyncio
    async def test_out_of_stock_is_not_told_again_after_a_refusal(self, ctx):
        """Forced and preferred colours: X1C-2 lacks the forced one (none in stock), X1C-1 has it."""
        await _mode(ctx, on=False, hours=None)
        await _set(ctx, "filament_override_inventory", "true")
        item_id = await _add_item(ctx, filament_overrides=FORCED_AND_PREFERRED)
        scheduler = PrintScheduler()
        stock, waiting = AsyncMock(), AsyncMock()

        async def run(idle):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                idle=idle,
                extra_patches=_stock_patches(scheduler, {2}, stock, (0, 0.0)),
            )

        await run(lambda pid: pid == 2)
        assert _NO_STOCK_SUFFIX in (await _get(ctx, item_id)).waiting_reason
        assert stock.await_count == 1
        await run(lambda pid: pid in (1, 2))
        await _refuse(ctx, scheduler, item_id, 1, waiting)
        for _ in range(3):
            await run(lambda pid: pid in (1, 2))

        assert _NO_STOCK_SUFFIX in (await _get(ctx, item_id)).waiting_reason
        assert stock.await_count == 1

    @pytest.mark.asyncio
    async def test_a_told_filament_wait_is_not_told_again_after_a_slow_refused_upload(self, ctx):
        """Loaded filament first: X1C-1 and X1C-2 lack the filament, X1C-3 prints. X1C-3 takes the job."""
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, unmatched_on={1, 2}, idle=lambda pid: pid != 3)
        assert len(_told(waiting)) == 1

        await _run(ctx, scheduler, waiting=waiting, unmatched_on={1, 2})
        # The upload outlasts the next pass, in which no other job is pending.
        scheduler._inflight[item_id] = (MagicMock(), 3)
        await _run(ctx, scheduler, waiting=waiting, unmatched_on={1, 2})
        del scheduler._inflight[item_id]
        await _refuse(ctx, scheduler, item_id, 3, waiting)
        refused = _told(waiting)[-1]
        for _ in range(2):
            await _run(ctx, scheduler, waiting=waiting, unmatched_on={1, 2})

        assert (await _get(ctx, item_id)).waiting_reason.startswith("Waiting for filament: ")
        assert len(_told(waiting)) == 2 and _told(waiting)[-1] == refused


# ---------------------------------------------------------------------------
# Case 4: "Filament Out of Stock" once per print
# ---------------------------------------------------------------------------


class TestCase4BusyFlaps:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("filament_first", [False, True])
    async def test_out_of_stock_and_waiting_are_told_once_over_the_printers_jobs(self, ctx, filament_first):
        """X1C-1 and X1C-3 have the forced colour and print; X1C-2 lacks it (none in stock) and prints other jobs."""
        await _mode(ctx, on=filament_first, hours="None")
        await _set(ctx, "filament_override_inventory", "true")
        item_id = await _add_item(ctx, filament_overrides=FORCED_AND_PREFERRED)
        scheduler = PrintScheduler()
        stock, waiting = AsyncMock(), AsyncMock()
        reasons = []
        for idle2 in (True, False, True, False, True):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                idle=lambda pid, idle2=idle2: pid == 2 and idle2,
                extra_patches=_stock_patches(scheduler, {2}, stock, (0, 0.0)),
            )
            reasons.append((await _get(ctx, item_id)).waiting_reason)
        assert reasons[1].startswith("Busy: ") and _NO_STOCK_SUFFIX in reasons[-1], reasons
        assert stock.await_count == 1, reasons
        assert len(_told(waiting)) == 1, (_told(waiting), reasons)

    @pytest.mark.asyncio
    async def test_restocked_and_out_again_is_told_again(self, ctx):
        await _mode(ctx, on=False, hours=None)
        await _set(ctx, "filament_override_inventory", "true")
        await _add_item(ctx, filament_overrides=FORCED_AND_PREFERRED)
        scheduler = PrintScheduler()
        stock = AsyncMock()
        for left in ((0, 0.0), (2, 500.0), (0, 0.0)):
            await _run(
                ctx,
                scheduler,
                idle=lambda pid: pid == 2,
                extra_patches=_stock_patches(scheduler, {2}, stock, left),
            )
        assert stock.await_count == 2


# ---------------------------------------------------------------------------
# Restarts and the reading of a reason
# ---------------------------------------------------------------------------


class TestRestart:
    @pytest.mark.asyncio
    async def test_after_a_restart_a_new_copy_does_not_tell_the_plate_again(self, ctx):
        await _mode(ctx, on=False, hours=None)
        await _add_item(ctx, printer_id=1)
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])

        restarted = PrintScheduler()
        await _add_item(ctx, printer_id=1, position=2)
        await _run(ctx, restarted, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])

        assert _told(waiting) == [PLATE]

    @pytest.mark.asyncio
    async def test_after_a_restart_out_of_stock_is_not_told_again_after_a_busy_flap(self, ctx):
        await _mode(ctx, on=False, hours=None)
        await _set(ctx, "filament_override_inventory", "true")
        await _add_item(ctx, filament_overrides=FORCED_AND_PREFERRED)
        stock = AsyncMock()

        async def run(scheduler, idle2):
            await _run(
                ctx,
                scheduler,
                idle=lambda pid: pid == 2 and idle2,
                extra_patches=_stock_patches(scheduler, {2}, stock, (0, 0.0)),
            )

        await run(PrintScheduler(), True)
        restarted = PrintScheduler()
        for idle2 in (True, False, True):
            await run(restarted, idle2)
        assert stock.await_count == 1

    @pytest.mark.asyncio
    async def test_after_a_restart_an_ask_never_told_is_still_told(self, ctx):
        """A plate changer that ran empty while the job already asked for something else
        was not told (#3967 case 6, left as it is). After a restart a new copy tells it."""
        await _mode(ctx, on=False, hours=None)
        await _add_item(ctx)
        waiting = AsyncMock()
        first = PrintScheduler()
        await _run(ctx, first, waiting=waiting, idle=lambda pid: False, connected=lambda pid: pid != 1)
        await _plates(ctx, 2, 0)
        await _run(ctx, first, waiting=waiting, idle=lambda pid: pid == 2, connected=lambda pid: pid != 1)
        assert len(_told(waiting)) == 1

        await _add_item(ctx, position=2)
        await _run(ctx, PrintScheduler(), waiting=waiting, idle=lambda pid: pid == 2, connected=lambda pid: pid != 1)

        told = _told(waiting)
        assert len(told) == 2 and "Plate changer empty: X1C-2" in told[1], told

    def test_a_read_after_a_failed_one_keeps_what_was_told_meanwhile(self):
        """The first read failed and the pass told a plate; the next read adds the saved row to it."""
        saved = _WaitNotices()
        saved.claim(1, ("printer", 2), {("ask", "Plate changer empty: X1C-2")})
        notices = _WaitNotices()
        notices.claim(3, ("printer", 1), {("ask", PLATE)})
        notices.loads(saved.dumps(), keep=True)
        assert notices.held_by(1) and notices.held_by(3)
        assert notices.dumps() != notices.saved, "what was told meanwhile is still to be written"

    @pytest.mark.asyncio
    async def test_a_reason_nobody_shows_any_more_is_told_again(self, ctx):
        """The only job waiting on the plate is deleted; a job queued later asks again."""
        await _mode(ctx, on=False, hours=None)
        first = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == first).values(status="cancelled"))
            await db.commit()
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])

        await _add_item(ctx, printer_id=1, position=2)
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=[_plate_on({1})])

        assert _told(waiting) == [PLATE, PLATE]


class TestWaitAsks:
    def test_printer_names_busy_parts_and_refusals_are_left_out(self):
        reason = (
            "X1C-3 is not accepting files — Bambuddy will retry automatically | "
            "Waiting for filament: X1C-2 (needs PLA (Red)); X1C-1 (needs PLA (Red), PETG Blue) | "
            "Plate changer empty: X1C-4 | Busy: X1C-5"
        )
        assert _wait_asks(reason) == {
            (_FILAMENT, "PLA Red"),
            (_FILAMENT, "PETG Blue"),
            ("ask", "Plate changer empty: X1C-4"),
        }

    def test_the_same_filament_on_another_printer_is_the_same_ask(self):
        assert _wait_asks("Waiting for filament: X1C-2 (needs PLA (Red))") == _wait_asks(
            "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-2"
        )

    def test_grams_and_countdown_hours_are_left_out(self):
        first = _wait_asks("Waiting for filament: PLA (40 g left, needs 120 g) · priority in 38 h", job="file 1")
        assert first == _wait_asks("Waiting for filament: PLA (-3 g left, needs 120 g) · priority in 2 h", job="file 1")
        assert first != _wait_asks(f"Waiting for filament: PLA (40 g left, needs 120 g){_HAS_PRIORITY}", job="file 1")

    def test_a_short_spool_is_the_jobs_own_ask(self):
        short = "Waiting for filament: X1C-1: PLA Red in A1 (40 g left, needs 120 g)"
        assert _wait_asks(short, job="file 1") != _wait_asks(short, job="file 2")
        assert _wait_asks("Waiting for filament: PLA (40 g left, needs 120 g), PLA #FFFFFF", job="file 1") == {
            (_FILAMENT, "PLA [file 1]"),
            (_FILAMENT, "PLA #FFFFFF"),
        }

    def test_a_short_spool_is_one_ask_on_every_printer_and_slot(self):
        """It is named with its printer, slot and grams (#4033): none of them makes it another ask."""
        named = {(_FILAMENT, "PLA Red [file 1]"), (_FILAMENT, "PETG [file 1]")}
        on_two = (
            "Waiting for filament: X1C-1: PLA Red in A1 (40 g left, needs 120 g), PETG in HT-A (needs 80 g); "
            "X1C-2: PLA Red in Ext-L (7 g left, needs 120 g)"
        )
        assert _wait_asks(on_two, job="file 1") == named
        pinned = "Waiting for filament: PLA Red in B3 (39 g left, needs 120 g), PETG in A2 (needs 80 g) | Busy: X1C-1"
        assert _wait_asks(pinned, job="file 1") == named
        assert _wait_asks(on_two, job="file 1", on="X1C-2") == {(_FILAMENT, "PLA Red [file 1]")}

    def test_an_added_model_keeps_its_own_asks(self):
        """A job for X1C that may also print on P1S (#2590) words its reason per model."""
        item = PrintQueueItem(id=1, target_model="X1C", library_file_id=1, extra_target_models=json.dumps(["P1S"]))
        item.waiting_reason = "X1C: Waiting for filament: PLA Red; P1S: Waiting for filament: PETG Blue"
        assert _asks_of(item) == {(_FILAMENT, "X1C: PLA Red"), (_FILAMENT, "P1S: PETG Blue")}

    @pytest.mark.parametrize(
        "reason",
        [
            "File was sliced for P1S, which is not compatible with X1C — move it to a printer of a compatible model",
            "Its owner no longer has access to this printer — move it to another printer",
            "It would print from a loaded spool the job creator's group can't print with: PLA (Red)",
            file_hold_message([{"type": "PLA", "color_name": "Red"}]),
            "Every file for this job has been deleted — add a file back or remove the item",
            "'job.gcode.3mf' is in the library trash — restore it to print this job",
        ],
    )
    def test_a_hold_about_the_job_itself_is_the_jobs_own_ask(self, reason):
        """Two different files sliced for another model each have to be moved: each is told."""
        assert _wait_asks(reason, job="file 1") != _wait_asks(reason, job="file 2")
        assert _wait_asks(reason, job="file 1") == _wait_asks(reason, job="file 1")
        assert _wait_asks(PLATE, job="file 1") == _wait_asks(PLATE, job="file 2")

    def test_a_colour_in_brackets_is_the_same_filament(self):
        """A switched-off printer's trays word it "PLA (Lava Red)", a live printer's mapping "PLA Lava Red"."""
        assert _wait_asks("Waiting for filament: PLA (Lava Red)") == _wait_asks("Waiting for filament: PLA Lava Red")
        assert _wait_asks(f"Waiting for filament: PLA (Lava Red){_NO_STOCK_SUFFIX}") == {
            (_FILAMENT, "PLA Lava Red"),
            (_STOCK, "PLA Lava Red"),
        }
        # A nozzle in brackets is not a colour: the left and the right spool stay apart.
        assert _wait_asks("Waiting for filament: PLA Red (left nozzle)") == {(_FILAMENT, "PLA Red (left nozzle)")}

    def test_out_of_stock(self):
        reason = f"No matching material/color. Waiting on PLA (Red){_NO_STOCK_SUFFIX}, PETG (Blue)"
        assert _wait_asks(reason) == {
            (_FILAMENT, "PLA Red"),
            (_STOCK, "PLA Red"),
            (_FILAMENT, "PETG Blue"),
        }

    def test_a_cross_model_reason_keeps_each_models_asks(self):
        reason = "X1C: Waiting for filament: X1C-1 (needs PLA) | Busy: X1C-2; P1S: Plate changer empty: P1S-4"
        assert _wait_asks(reason, ("P1S", "X1C")) == {
            (_FILAMENT, "X1C: PLA"),
            ("ask", "P1S: Plate changer empty: P1S-4"),
        }

    def test_busy_only_asks_nothing(self):
        assert _wait_asks("Busy: X1C-1, X1C-2 | Busy: P1S-4") == set()
        assert _wait_asks(None) == set()


# ---------------------------------------------------------------------------
# Notices dev sent that must still go out (review of #3997)
# ---------------------------------------------------------------------------


class TestStillTold:
    @pytest.mark.asyncio
    async def test_two_plates_of_one_file_short_on_one_printer_are_each_told(self, ctx):
        """Plates 1 and 2 of one 3MF are two jobs: plate 2's short spool may be another spool."""
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1, plate_id=1)
        lib_id = (await _get(ctx, first)).library_file_id
        second = await _add_item(ctx, printer_id=1, position=2, library_file_id=lib_id, plate_id=2)
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting, deficit_items={first, second})
        assert len(_told(waiting)) == 2, _told(waiting)

    @pytest.mark.asyncio
    async def test_plate_2_short_while_plate_1_waits_is_told(self, ctx):
        """Plate 1 is short and told; plate 2 of the same file is queued and is short too."""
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1, plate_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, deficit_items={first})
        lib_id = (await _get(ctx, first)).library_file_id
        second = await _add_item(ctx, printer_id=1, position=2, library_file_id=lib_id, plate_id=2)
        await _run(ctx, scheduler, waiting=waiting, deficit_items={first, second})
        assert len(_told(waiting)) == 2, _told(waiting)

    @pytest.mark.asyncio
    async def test_copies_of_one_plate_are_still_told_once(self, ctx):
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1, plate_id=2)
        lib_id = (await _get(ctx, first)).library_file_id
        second = await _add_item(ctx, printer_id=1, position=2, library_file_id=lib_id, plate_id=2)
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting, deficit_items={first, second})
        assert len(_told(waiting)) == 1, _told(waiting)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("leaves", ["deleted", "cancelled"])
    async def test_a_copy_that_leaves_without_printing_does_not_tell_the_filament_again(self, ctx, leaves):
        """Copies A and B wait for the brown on X1C-1. A is deleted or cancelled; X1C-1 goes busy
        and idle once: B still waits for the same brown, already told."""
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1)
        lib_id = (await _get(ctx, first)).library_file_id
        second = await _add_item(ctx, printer_id=1, position=2, library_file_id=lib_id)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={first, second})
        assert len(_told(waiting)) == 1, _told(waiting)

        async with ctx.session_maker() as db:
            if leaves == "deleted":
                await db.execute(delete(PrintQueueItem).where(PrintQueueItem.id == first))
            else:
                await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == first).values(status="cancelled"))
            await db.commit()
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={second}, idle=lambda pid: False)
        # The wait stays named while the printer is taken (#4077).
        assert (await _get(ctx, second)).waiting_reason.endswith(" | Busy: X1C-1")
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={second})

        assert (await _get(ctx, second)).waiting_reason.startswith("Waiting for filament: ")
        assert len(_told(waiting)) == 1, _told(waiting)

    @pytest.mark.asyncio
    async def test_a_copy_cancelled_while_printing_lets_go_of_the_filament(self, ctx):
        """A started, so its filament was on X1C-1: once it leaves, the brown missing again is new."""
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1)
        lib_id = (await _get(ctx, first)).library_file_id
        second = await _add_item(ctx, printer_id=1, position=2, library_file_id=lib_id)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={first, second})
        async with ctx.session_maker() as db:
            await db.execute(
                update(PrintQueueItem)
                .where(PrintQueueItem.id == first)
                .values(status="cancelled", started_at=datetime.now(timezone.utc))
            )
            await db.commit()
        # Loaded for A: B lacks nothing while A prints.
        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False)
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={second})
        assert len(_told(waiting)) == 2, _told(waiting)

    @pytest.mark.asyncio
    async def test_two_jobs_whose_files_are_trashed_are_each_told(self, ctx):
        """Two files of the same name, both in the trash: restoring one does not restore the other."""
        await _mode(ctx, on=False, hours=None)
        ids = [await _add_item(ctx, printer_id=1, position=n) for n in (1, 2)]
        async with ctx.session_maker() as db:
            for item_id in ids:
                item = await db.get(PrintQueueItem, item_id)
                (await db.get(LibraryFile, item.library_file_id)).deleted_at = datetime.now(timezone.utc)
            await db.commit()
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting)
        trashed = "'job.gcode.3mf' is in the library trash — restore it to print this job"
        assert _told(waiting) == [trashed, trashed]

    @pytest.mark.asyncio
    async def test_two_jobs_whose_every_version_is_trashed_are_each_told(self, ctx):
        await _mode(ctx, on=False, hours=None)
        ids = [await _add_item(ctx, position=n, variants=["X1C"]) for n in (1, 2)]
        async with ctx.session_maker() as db:
            variants = (
                await db.execute(select(PrintQueueVariant).where(PrintQueueVariant.queue_item_id.in_(ids)))
            ).scalars()
            for variant in variants:
                (await db.get(LibraryFile, variant.library_file_id)).deleted_at = datetime.now(timezone.utc)
            await db.commit()
        waiting = AsyncMock()
        await _run(ctx, PrintScheduler(), waiting=waiting)
        told = _told(waiting)
        assert told == ["'job_X1C.gcode.3mf' is in the library trash — restore it to print this job"] * 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("live", "off"),
        [
            # A forced colour: the trays name it in brackets.
            ({"type": "PLA", "color": "Earth Brown"}, "PLA (Earth Brown)"),
            # A type not loaded at all: the trays name only the type.
            ({"type": "PLA", "color": "Earth Brown"}, "PLA"),
            # A dual-nozzle printer: the live mapping names the nozzle, the trays do not.
            ({"type": "PLA", "color": "Earth Brown", "nozzle_id": 1}, "PLA (Earth Brown)"),
        ],
    )
    async def test_a_filament_wait_told_live_is_not_told_again_once_the_printer_is_switched_off(self, ctx, live, off):
        """X1C-1 waits for a filament and is told. It prints another job and auto-off switches it
        off: its last trays word the same filament their own way."""
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        plug = SimpleNamespace(
            id=1, name="plug", auto_on=True, enabled=True, printer_id=1, ha_entity_id=None, controls_printer_power=True
        )
        missing = [patch.object(scheduler, "_unmatched_requirements", AsyncMock(return_value=[{"slot_id": 1, **live}]))]
        switched_off = [
            patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[plug])),
            patch.object(scheduler, "_power_on_and_wait", AsyncMock(return_value=False)),
            patch.object(scheduler, "_cached_filament_shortfall", MagicMock(return_value=[off])),
        ]
        await _run(ctx, scheduler, waiting=waiting, extra_patches=missing)
        told = _told(waiting)
        assert len(told) == 1 and told[0].startswith("Waiting for filament: PLA Earth Brown"), told
        for _ in range(2):
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=missing)
            await _run(ctx, scheduler, waiting=waiting, connected=lambda pid: pid != 1, extra_patches=switched_off)
            assert (await _get(ctx, item_id)).waiting_reason == f"Waiting for filament: {off}"
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: False, extra_patches=missing)
            await _run(ctx, scheduler, waiting=waiting, extra_patches=missing)

        assert _told(waiting) == told

    @pytest.mark.asyncio
    async def test_another_job_waiting_for_another_filament_on_the_switched_off_printer_is_told(self, ctx):
        """The per-job memory is the job's own: a different job on the same printer is told."""
        await _mode(ctx, hours="None")
        first = await _add_item(ctx, printer_id=1, position=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        await _run(ctx, scheduler, waiting=waiting, unmatched_items={first})
        second = await _add_item(ctx, printer_id=1, position=2)
        await _run(ctx, scheduler, waiting=waiting, deficit_items={second}, unmatched_items={first})
        assert len(_told(waiting)) == 2, _told(waiting)


@pytest.mark.parametrize(
    "files",
    ["'a.3mf' is in the library trash — restore it", "'a.3mf', 'b.3mf' are in the library trash — restore one"],
    ids=["one file", "every version's file"],
)
def test_a_trash_hold_is_the_jobs_own_ask_without_the_wait_behind_it(files):
    """A staged job keeps its filament wait behind the trash text (#4023); only the file is asked for."""
    from backend.app.services.print_scheduler import _wait_asks

    hold = f"{files} to print this job"
    expected = {("ask", f"{hold} [job 1]")}

    assert _wait_asks(hold, job="job 1") == expected
    assert _wait_asks(f"{hold}; Needs PLA Red", job="job 1") == expected


class TestRestockRelease:
    """What a restock lets go of, and which filaments it is matched by (#3967)."""

    def test_a_filament_is_matched_whole_with_its_model_label_and_nozzle(self):
        assert _asks_for("PLA Red", "PLA Red", ())
        assert _asks_for("PLA Red (left nozzle)", "PLA Red", ())
        assert _asks_for("X1C: PLA Red", "PLA Red", ("P1S", "X1C"))
        assert not _asks_for("PLA Red Matte", "PLA Red", ())
        assert not _asks_for("P1S: PLA Red", "PLA Red", ("X1C",))

    async def _release(self, ctx, item_id, held, *, in_stock=True, variants=False):
        scheduler = PrintScheduler()
        options = [selectinload(PrintQueueItem.variants)] if variants else []
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id, options=options)
            scheduler._wait_notices.claim(item_id, ("printer", 1), held)
            with patch.object(scheduler, "_has_stock", AsyncMock(return_value=in_stock)):
                await scheduler._release_restocked_waits(db, [item])
        return {(kind, text) for _, kind, text in scheduler._wait_notices.held_by(item_id)}

    @pytest.mark.asyncio
    async def test_only_none_left_is_let_go_of(self, ctx):
        item_id = await _add_item(ctx, printer_id=1, filament_overrides=json.dumps(FORCED))
        held = {(_STOCK, "PLA Earth Brown"), (_FILAMENT, "PLA Earth Brown")}

        assert await self._release(ctx, item_id, held) == {(_FILAMENT, "PLA Earth Brown")}
        assert await self._release(ctx, item_id, held, in_stock=False) == held

    @pytest.mark.asyncio
    async def test_a_versions_overrides_are_read(self, ctx):
        item_id = await _add_item(ctx, variants=["X1C", "P1S"])
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps(FORCED)))
            await db.commit()

        assert await self._release(ctx, item_id, {(_STOCK, "X1C: PLA Earth Brown")}, variants=True) == set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["PA-CF Black", "PA12-CF Black"], ids=["model-matcher", "staged-hold"])
    async def test_an_equivalent_type_is_let_go_of_by_either_name(self, ctx, text):
        """The model matcher writes PA12-CF as its canonical PA-CF, a staged hold as PA12-CF."""
        pa12 = [{**FORCED[0], "type": "PA12-CF", "color": "#000000", "color_name": "Black"}]
        item_id = await _add_item(ctx, printer_id=1, filament_overrides=json.dumps(pa12))

        assert await self._release(ctx, item_id, {(_STOCK, text)}) == set()


class TestStagedLoadedCache:
    """What a staged job's loaded-filament answer is kept by, and when it is read again (#3967)."""

    def _item(self, **fields):
        return SimpleNamespace(
            **{
                "id": 7,
                "archive_id": None,
                "library_file_id": 1,
                "plate_id": None,
                "filament_overrides": json.dumps(FORCED),
                "created_by_id": None,
                **fields,
            }
        )

    async def _reads(self, scheduler, calls, fts=None):
        """How often the matcher ran for *calls*, each an item, on X1C-1 with its trays unchanged."""
        match = AsyncMock(return_value=[0])
        status = SimpleNamespace(fila_switch=fts)
        with (
            patch.object(scheduler, "_tray_state", MagicMock(return_value=(("tray",),))),
            patch.object(scheduler, "_compute_ams_mapping_for_printer", match),
            patch.object(scheduler, "_unmatched_requirements", AsyncMock(return_value=[])),
            patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)),
        ):
            for item in calls:
                await scheduler._loaded_for(None, item, 1)
        return match.await_count

    @pytest.mark.asyncio
    async def test_unchanged_is_not_read_again(self):
        scheduler = PrintScheduler()
        assert await self._reads(scheduler, [self._item(), self._item()]) == 1

    @pytest.mark.asyncio
    async def test_edited_overrides_are_read_again(self):
        scheduler = PrintScheduler()
        edited = self._item(filament_overrides=json.dumps([{**FORCED[0], "color": "#0000FF"}]))
        assert await self._reads(scheduler, [self._item(), edited]) == 2

    @pytest.mark.asyncio
    async def test_two_versions_for_one_model_keep_their_own_answer(self):
        scheduler = PrintScheduler()
        first, second = self._item(library_file_id=1), self._item(library_file_id=2)
        assert await self._reads(scheduler, [first, second, first, second]) == 2

    @pytest.mark.asyncio
    async def test_the_filament_track_switch_fitted_or_removed_is_read_again(self):
        scheduler = PrintScheduler()
        await self._reads(scheduler, [self._item()], fts=SimpleNamespace(installed=False))
        assert await self._reads(scheduler, [self._item()], fts=SimpleNamespace(installed=True)) == 1
