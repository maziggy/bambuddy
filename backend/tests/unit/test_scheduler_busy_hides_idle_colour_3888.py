"""A busy printer with a job's forced colour does not hide an idle one without it (#3888).

A model job with a forced colour waited on "Busy: A1 Links" alone when A1 Links
was printing with the colour loaded and A1 rechts stood idle without it: the
idle printer was in neither the reason nor the filament holds, so the "To do"
list had nothing to load on it. The idle printer is named next to the busy one
now, and its hold feeds the "To do" list. A printer printing without the colour
stays out, as before (#3641), and so does one about to print. Two printers
without the colour that take turns standing idle are told once.
"""

import json
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import update

from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.services.inventory_stock import StockEntry
from backend.app.services.notification_content import NotificationFilament
from backend.app.services.print_scheduler import _NO_STOCK_SUFFIX, PrintScheduler, _what_wait_asks
from backend.app.services.queue_todo import KIND_LOAD_FILAMENT, TodoFilament, TodoJob, build_todo
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _add_item,
    _get,
    _mode,
    _run,
    _set,
    ctx,  # noqa: F401 - fixture
)

RED = {"slot_id": 1, "type": "PLA", "color": "#FF0000", "color_name": "Red", "force_color_match": True}
GREEN = {**RED, "color": "#00FF00", "color_name": "Green"}
RED_TODO = TodoFilament("PLA", "#FF0000", "Red")
ENTRIES = "backend.app.services.print_scheduler.PrintScheduler._stock_entries"
OUT_OF_STOCK = "backend.app.services.notification_service.notification_service.on_filament_out_of_stock"
WAITING = "Waiting for filament: X1C-2 (needs PLA (Red)); X1C-3 (needs PLA (Red))"

# X1C-1 has the red, X1C-2 and X1C-3 blue.
LOADED = {1: "FF0000FF", 2: "0000FFFF", 3: "0000FFFF"}


def _status(pid):
    loaded = LOADED.get(pid, "FFFFFFFF")
    colours = (loaded,) if isinstance(loaded, str) else loaded
    trays = [{"id": i, "tray_type": "PLA", "tray_color": colour} for i, colour in enumerate(colours)]
    return SimpleNamespace(raw_data={"ams": [{"id": 0, "tray": trays}]}, state="IDLE")


def _trays():
    return patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(side_effect=_status))


def _no_stock():
    return patch(ENTRIES, AsyncMock(return_value=[StockEntry("PLA", "#FF0000", "", "", "", None, None, None, 0, 0.0)]))


class TestMatcher:
    async def _find(
        self,
        ctx,
        *,
        idle,
        connected=lambda pid: True,
        exclude=frozenset(),
        scheduler=None,
        extra=(),
        about=None,
        **kwargs,
    ):
        scheduler = scheduler or PrintScheduler()
        holds: dict[int, list[TodoFilament]] = {}
        out_of_stock: list[str] = []
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "backend.app.services.print_scheduler.printer_manager.is_connected",
                    MagicMock(side_effect=connected),
                )
            )
            if idle is not None:  # None: the scheduler's own check, with its plate gate
                stack.enter_context(
                    patch.object(scheduler, "_is_printer_idle", MagicMock(side_effect=lambda pid, *a, **k: idle(pid)))
                )
            for p in (_trays(), *extra):
                stack.enter_context(p)
            async with ctx.session_maker() as db:
                result = await scheduler._find_idle_printer_for_model(
                    db,
                    "X1C",
                    set(exclude),
                    filament_overrides=[RED],
                    holds_out=holds,
                    out_of_stock=out_of_stock,
                    about_to_print=about,
                    **kwargs,
                )
        return result, holds, out_of_stock

    @pytest.mark.asyncio
    async def test_the_idle_printers_without_the_colour_are_named_next_to_the_busy_one(self, ctx):
        (printer_id, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid != 1)

        assert printer_id is None
        assert reason == f"{WAITING} | Busy: X1C-1"
        assert holds == {2: [RED_TODO], 3: [RED_TODO]}

    @pytest.mark.asyncio
    async def test_the_idle_printers_without_the_colour_are_named_next_to_an_offline_one(self, ctx):
        # X1C-1 is switched off with the red loaded: Bambuddy switches it on by itself.
        (printer_id, reason), holds, _ = await self._find(
            ctx, idle=lambda pid: pid != 1, connected=lambda pid: pid != 1
        )

        assert printer_id is None
        assert reason == f"{WAITING} | Offline: X1C-1"
        assert holds == {2: [RED_TODO], 3: [RED_TODO]}

    @pytest.mark.asyncio
    async def test_a_printer_busy_in_this_pass_counts_as_busy(self, ctx):
        (printer_id, reason), holds, _ = await self._find(ctx, idle=lambda pid: True, exclude={1})

        assert printer_id is None
        assert reason == f"{WAITING} | Busy: X1C-1"
        assert holds == {2: [RED_TODO], 3: [RED_TODO]}

    @pytest.mark.asyncio
    async def test_a_printer_printing_without_the_colour_stays_out(self, ctx):
        # X1C-2 prints with blue: loading red there means stopping a print (#3641).
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid == 3)

        assert reason == "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-1"
        assert holds == {3: [RED_TODO]}

    @pytest.mark.asyncio
    async def test_an_idle_printer_held_back_by_something_else_is_named_too(self, ctx):
        # X1C-2 is interlocked (or drying) yet idle and lacks the colour.
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid != 1, exclude={1, 2})

        assert reason == f"{WAITING} | Busy: X1C-1"
        assert set(holds) == {2, 3}

    @pytest.mark.asyncio
    async def test_a_held_back_printer_that_prints_is_not_named(self, ctx):
        # X1C-2 is interlocked while it prints with blue: no spool change there.
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid == 3, exclude={1, 2})

        assert reason == "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-1"
        assert set(holds) == {3}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exclude", [{1}, {1, 2}], ids=["free", "excluded"])
    @pytest.mark.parametrize("state", ["FINISH", "RUNNING"])
    async def test_a_printer_waiting_for_plate_confirmation_is_named(self, ctx, exclude, state):
        # The scheduler's own idle check: the plate gate holds the job on X1C-2,
        # not the spool change, whether or not a pinned job took it out of the
        # search. One that prints is busy, whatever its plate flag says.
        def status(pid):
            return SimpleNamespace(**{**vars(_status(pid)), "state": state if pid == 2 else "IDLE"})

        manager = "backend.app.services.print_scheduler.printer_manager"
        (_, reason), holds, _ = await self._find(
            ctx,
            idle=None,
            exclude=exclude,
            extra=(
                patch(f"{manager}.get_status", MagicMock(side_effect=status)),
                patch(f"{manager}.is_awaiting_plate_clear", MagicMock(side_effect={2}.__contains__)),
            ),
        )

        if state == "FINISH":
            assert reason == f"{WAITING} | Busy: X1C-1"
            assert set(holds) == {2, 3}
        else:
            assert reason == "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-1"
            assert set(holds) == {3}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("others", ["idle", "busy", "offline"])
    @pytest.mark.parametrize(
        ("attr", "words"),
        [("_plate_changer_empty", "Plate changer empty: X1C-1"), ("_no_sd_card", "No SD card or USB drive: X1C-1")],
    )
    async def test_a_printer_with_the_colour_that_needs_plates_or_a_card_is_all_that_is_named(
        self, ctx, attr, words, others
    ):
        # X1C-1 has the red and only waits for someone to refill it or put a card
        # in (#4039). X1C-3 is idle without the red and is not asked for it, also
        # not next to X1C-2, which has the red too and is busy or switched off.
        scheduler = PrintScheduler()
        setattr(scheduler, attr, {1: "X1C-1"})
        with patch.dict(LOADED, {} if others == "idle" else {2: "FF0000FF"}):
            (printer_id, reason), holds, _ = await self._find(
                ctx,
                idle=lambda pid: others == "idle" or pid != 2,
                connected=lambda pid: others != "offline" or pid != 2,
                scheduler=scheduler,
            )

        assert printer_id is None
        assert reason == words + {"idle": "", "busy": " | Busy: X1C-2", "offline": " | Offline: X1C-2"}[others]
        assert holds == {}

    @pytest.mark.asyncio
    async def test_too_little_of_the_colour_on_a_printer_without_a_card_does_not_count(self, ctx):
        # X1C-1 has the red but too little of it: a card alone does not let the job
        # print there, so X1C-3 is asked for the red as next to a busy printer.
        scheduler = PrintScheduler()
        scheduler._no_sd_card = {1: "X1C-1"}
        with patch.dict(LOADED, {2: "FF0000FF"}):
            (_, reason), holds, _ = await self._find(
                ctx,
                idle=lambda pid: pid != 2,
                scheduler=scheduler,
                is_short=AsyncMock(side_effect=lambda pid: pid == 1),
                short_is_missing=True,
            )

        assert reason == (
            "Waiting for filament: X1C-1 (needs more filament); X1C-3 (needs PLA (Red)) | "
            "No SD card or USB drive: X1C-1 | Busy: X1C-2"
        )
        assert set(holds) == {1, 3}

    @pytest.mark.asyncio
    async def test_an_idle_printer_whose_last_print_failed_is_not_asked_to_load_the_colour(self, ctx):
        # "Only if the previous print succeeded" (#3965): the gate would refuse
        # X1C-2 once the colour is loaded, held back by an interlock or not.
        for exclude in ({1, 2}, {1}):
            (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid != 1, exclude=exclude, failed_ids={2})

            assert "X1C-2 (needs" not in reason
            assert reason.startswith("Waiting for filament: X1C-3 (needs PLA (Red)) | ")
            assert set(holds) == {3}

    @pytest.mark.asyncio
    async def test_a_failed_printer_with_a_print_starting_is_not_asked_to_load_the_colour(self, ctx):
        # A print starting there (#4021) lifts the failure's hold, so X1C-2 reaches
        # the held-back clause idle and without the colour: still not named for it.
        (_, reason), holds, _ = await self._find(
            ctx, idle=lambda pid: pid != 1, exclude={1, 2}, failed_ids={2}, printing_ids={2}
        )

        assert reason == "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-1"
        assert set(holds) == {3}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("attr", "words"),
        [("_plate_changer_empty", "Plate changer empty: X1C-2"), ("_no_sd_card", "No SD card or USB drive: X1C-2")],
    )
    async def test_a_printer_out_of_plates_or_without_a_card_is_not_asked_for_the_colour(self, ctx, attr, words):
        # X1C-2 is idle without the colour, but takes no job until someone refills
        # it or puts a card in (#3575, #3993). It is named for that alone, as
        # without a busy printer; X1C-3 is named for the colour.
        scheduler = PrintScheduler()
        setattr(scheduler, attr, {2: "X1C-2"})
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid != 1, scheduler=scheduler)

        assert reason == f"Waiting for filament: X1C-3 (needs PLA (Red)) | {words} | Busy: X1C-1"
        assert set(holds) == {3}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("attr", "words"),
        [("_plate_changer_empty", "Plate changer empty: X1C-2"), ("_no_sd_card", "No SD card or USB drive: X1C-2")],
    )
    async def test_its_short_spool_is_named_next_to_the_idle_colour(self, ctx, attr, words):
        # Loaded filament first (#4020): the short spool of a printer out of plates
        # or without a card is named and held, next to X1C-3's colour.
        scheduler = PrintScheduler()
        setattr(scheduler, attr, {2: "X1C-2"})
        (_, reason), holds, _ = await self._find(
            ctx,
            idle=lambda pid: pid != 1,
            scheduler=scheduler,
            is_short=AsyncMock(side_effect=lambda pid: pid == 2),
            short_is_missing=True,
        )

        assert reason == (
            f"Waiting for filament: X1C-2 (needs more filament); X1C-3 (needs PLA (Red)) | {words} | Busy: X1C-1"
        )
        assert set(holds) == {2, 3}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("attr", ["_plate_changer_empty", "_no_sd_card"])
    async def test_a_failed_printer_out_of_plates_or_without_a_card_reads_failed(self, ctx, attr):
        # Its failed last print holds it whatever else does (#4021): neither its
        # plates or card nor the colour is asked for.
        scheduler = PrintScheduler()
        setattr(scheduler, attr, {2: "X1C-2"})
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid != 1, scheduler=scheduler, failed_ids={2})

        assert reason == "Waiting for filament: X1C-3 (needs PLA (Red)) | Last print failed: X1C-2 | Busy: X1C-1"
        assert set(holds) == {3}

    @pytest.mark.asyncio
    async def test_a_busy_printer_with_the_colour_and_a_short_spool_is_still_named(self, ctx):
        # Loaded filament first (#3964): X1C-1 has the red but too little of it.
        (_, reason), holds, _ = await self._find(
            ctx,
            idle=lambda pid: pid != 1,
            is_short=AsyncMock(side_effect=lambda pid: pid == 1),
            short_is_missing=True,
        )

        assert reason == (
            "Waiting for filament: X1C-1 (needs more filament); X1C-2 (needs PLA (Red)); "
            "X1C-3 (needs PLA (Red)) | Busy: X1C-1"
        )
        assert set(holds) == {1, 2, 3}

    @pytest.mark.asyncio
    async def test_a_name_two_printers_share_names_only_the_idle_one(self, ctx):
        async with ctx.session_maker() as db:
            await db.execute(update(Printer).where(Printer.id.in_((2, 3))).values(name="Twin"))
            await db.commit()
        # Twin 2 prints without the colour and stays out; Twin 3 is idle.
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: pid == 3)

        assert reason == "Waiting for filament: Twin (needs PLA (Red)) | Busy: X1C-1"
        assert set(holds) == {3}

    @pytest.mark.asyncio
    async def test_only_busy_printers_read_busy_as_before(self, ctx):
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: False)

        assert reason == "Busy: X1C-1"
        assert holds == {}

    @pytest.mark.asyncio
    async def test_no_stock_is_marked_as_without_a_busy_printer(self, ctx):
        scheduler = PrintScheduler()
        scheduler._inventory_hints = True
        (_, reason), holds, out_of_stock = await self._find(
            ctx, idle=lambda pid: pid != 1, scheduler=scheduler, extra=(_no_stock(),)
        )

        assert reason == (
            f"Waiting for filament: X1C-2 (needs PLA (Red){_NO_STOCK_SUFFIX}); "
            f"X1C-3 (needs PLA (Red){_NO_STOCK_SUFFIX}) | Busy: X1C-1"
        )
        flagged = TodoFilament("PLA", "#FF0000", "Red", no_stock=True)
        assert holds == {2: [flagged], 3: [flagged]}
        assert out_of_stock == ["PLA (Red)"]


def _todo(scheduler, item_id):
    job = TodoJob(item_id, "job", frozenset({1, 2, 3}), None, "x1c", "X1C", False)
    return build_todo([job], {1: "X1C-1", 2: "X1C-2", 3: "X1C-3"}, scheduler.filament_holds_snapshot(), [], {}, [])


def _load_entries(todo):
    return [entry for group in todo["groups"] for entry in group["entries"] if entry["kind"] == KIND_LOAD_FILAMENT]


class TestQueuePass:
    @pytest.mark.asyncio
    async def test_the_to_do_list_gets_a_load_entry_and_the_wait_is_told_once(self, ctx):
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]), waiting_reason="Busy: X1C-1")
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid != 1, extra_patches=[_trays()])

        reason = (await _get(ctx, item_id)).waiting_reason
        assert reason == f"{WAITING} | Busy: X1C-1"
        assert sorted(h.printer_id for h in scheduler.filament_holds_snapshot()[item_id]) == [2, 3]
        entries = _load_entries(_todo(scheduler, item_id))
        assert entries
        assert {p["id"] for e in entries for p in e["printers"]} == {2, 3}
        assert all([(f["type"], f["color"]) for f in e["filaments"]] == [("PLA", "#FF0000")] for e in entries)

        # Told once, when the job stopped waiting only for a busy printer.
        waiting.assert_awaited_once()
        assert waiting.await_args.kwargs["waiting_reason"] == reason
        # The colour as data too, for the notification's own fields (#3641).
        assert waiting.await_args.kwargs["filaments"] == [
            NotificationFilament(type="PLA", color_hex="#FF0000", color_name="Red")
        ]

        # The same state on the next passes says nothing again.
        for _ in range(2):
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid != 1, extra_patches=[_trays()])
        waiting.assert_awaited_once()
        assert (await _get(ctx, item_id)).waiting_reason == reason

    @pytest.mark.asyncio
    async def test_loaded_filament_first_tells_the_wait_once(self, ctx):
        # Past the wait limit: the one moment it is told is the job gaining priority.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]), waiting_reason="Busy: X1C-1", age_hours=49)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for _ in range(3):
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid != 1, extra_patches=[_trays()])

        reason = (await _get(ctx, item_id)).waiting_reason
        assert reason.startswith(f"{WAITING} | Busy: X1C-1")
        assert waiting.await_count == 1
        assert _load_entries(_todo(scheduler, item_id))

    @pytest.mark.asyncio
    async def test_no_stock_is_told_once_and_keeps_its_load_entry(self, ctx):
        await _set(ctx, "filament_override_inventory", "true")
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()

        with patch(OUT_OF_STOCK, AsyncMock()) as out_of_stock:
            for _ in range(2):
                await _run(ctx, scheduler, idle=lambda pid: pid != 1, extra_patches=[_trays(), _no_stock()])

        assert _NO_STOCK_SUFFIX in (await _get(ctx, item_id)).waiting_reason
        out_of_stock.assert_awaited_once()
        entries = _load_entries(_todo(scheduler, item_id))
        assert entries
        assert all(f["no_stock"] for e in entries for f in e["filaments"])


class TestAboutToPrint:
    """A printer out of the search only because it is about to print still reads idle
    over MQTT. The colour is not named for it: it is about to start a print."""

    REASON = "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-1"

    @pytest.mark.asyncio
    async def test_matcher_leaves_out_a_printer_about_to_print(self, ctx):
        # X1C-2 reads idle, but it is about to print.
        (_, reason), holds, _ = await TestMatcher()._find(ctx, idle=lambda pid: pid != 1, exclude={1, 2}, about={2})

        assert reason == self.REASON
        assert set(holds) == {3}

    @pytest.mark.asyncio
    async def test_kept_free_for_a_job_waiting_for_filament(self, ctx):
        # A job past its wait limit needs green, which no printer has: it keeps an
        # idle X1C free. The red job behind it does not ask for red on that printer.
        await _mode(ctx)
        await _add_item(ctx, filament_overrides=json.dumps([GREEN]), position=1, age_hours=49)
        scheduler = PrintScheduler()
        item_id = await self._pass(ctx, scheduler)

        reason = (await _get(ctx, item_id)).waiting_reason
        named = {pid for pid in (2, 3) if f"X1C-{pid} (needs" in reason}
        assert len(named) == 1, reason
        assert sorted(h.printer_id for h in scheduler.filament_holds_snapshot()[item_id]) == sorted(named)

    async def _pass(self, ctx, scheduler, extra=()):
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]), position=2)
        await _run(ctx, scheduler, idle=lambda pid: pid != 1, extra_patches=[_trays(), *extra])
        return item_id

    @pytest.mark.asyncio
    async def test_claimed_in_this_pass(self, ctx):
        # A job pinned to X1C-2, ahead in the queue, goes out to it in this pass.
        pinned_id = await _add_item(ctx, printer_id=2, position=1)
        scheduler = PrintScheduler()
        item_id = await self._pass(ctx, scheduler)

        assert (await _get(ctx, pinned_id)).waiting_reason is None
        assert (await _get(ctx, item_id)).waiting_reason == self.REASON
        assert sorted(h.printer_id for h in scheduler.filament_holds_snapshot()[item_id]) == [3]

    @pytest.mark.asyncio
    async def test_in_its_post_dispatch_hold_window(self, ctx):
        scheduler = PrintScheduler()
        scheduler._dispatch_holds[2] = (time.monotonic(), "IDLE", None)
        item_id = await self._pass(
            ctx,
            scheduler,
            [patch.object(scheduler, "_printer_in_dispatch_hold", MagicMock(side_effect={2}.__contains__))],
        )

        assert (await _get(ctx, item_id)).waiting_reason == self.REASON

    @pytest.mark.asyncio
    async def test_with_an_upload_in_flight(self, ctx):
        scheduler = PrintScheduler()
        task = MagicMock()
        task.done.return_value = False
        scheduler._inflight[999] = (task, 2)
        item_id = await self._pass(ctx, scheduler)

        assert (await _get(ctx, item_id)).waiting_reason == self.REASON


class TestTakingTurns:
    """X1C-1 has the colour and prints all day. X1C-2 and X1C-3 lack it and take
    turns standing idle between their own jobs, with passes in which both print.
    The same colour is missing the whole time, so it is told once."""

    # Which of X1C-2 and X1C-3 is idle in each pass; None: both print.
    TURNS = (2, None, 3, None, 2, 3, None, 2)

    @pytest.mark.asyncio
    async def test_the_wait_is_told_once(self, ctx):
        await _set(ctx, "queue_loaded_filament_first", "false")
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        reasons = []

        for idle_one in self.TURNS:
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid, i=idle_one: pid == i, extra_patches=[_trays()])
            reasons.append((await _get(ctx, item_id)).waiting_reason)

        assert "Waiting for filament: X1C-2 (needs PLA (Red)) | Busy: X1C-1" in reasons
        assert "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-1" in reasons
        assert "Busy: X1C-1" in reasons
        assert waiting.await_count == 1, reasons

    @pytest.mark.asyncio
    async def test_no_stock_is_told_once(self, ctx):
        await _set(ctx, "queue_loaded_filament_first", "false")
        await _set(ctx, "filament_override_inventory", "true")
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        with patch(OUT_OF_STOCK, AsyncMock()) as out_of_stock:
            for idle_one in self.TURNS:
                await _run(
                    ctx,
                    scheduler,
                    waiting=waiting,
                    idle=lambda pid, i=idle_one: pid == i,
                    extra_patches=[_trays(), _no_stock()],
                )

        assert _NO_STOCK_SUFFIX in (await _get(ctx, item_id)).waiting_reason
        out_of_stock.assert_awaited_once()
        assert waiting.await_count == 1

    @pytest.mark.asyncio
    async def test_printers_lacking_different_things_tell_each_once(self, ctx):
        # The job needs red and green. X1C-1 has both, X1C-3 the green, X1C-2 neither.
        await _set(ctx, "queue_loaded_filament_first", "false")
        await _add_item(ctx, filament_overrides=json.dumps([RED, {**GREEN, "slot_id": 2}]))
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        with patch.dict(LOADED, {1: ("FF0000FF", "00FF00FF"), 3: "00FF00FF"}):
            for idle_one in self.TURNS:
                await _run(
                    ctx, scheduler, waiting=waiting, idle=lambda pid, i=idle_one: pid == i, extra_patches=[_trays()]
                )

        told = [c.kwargs["waiting_reason"] for c in waiting.await_args_list]
        assert len(told) == 2, told

    @pytest.mark.asyncio
    async def test_a_cross_model_wait_is_told_once(self, ctx):
        # The job has a version for the P1S too, and both of those print with the red.
        await _set(ctx, "queue_loaded_filament_first", "false")
        item_id = await _add_item(ctx, variants=["X1C", "P1S"], filament_overrides=json.dumps([RED]))
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps([RED])))
            await db.commit()
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        reasons = []

        with patch.dict(LOADED, {4: "FF0000FF", 5: "FF0000FF"}):
            for idle_one in self.TURNS:
                await _run(
                    ctx, scheduler, waiting=waiting, idle=lambda pid, i=idle_one: pid == i, extra_patches=[_trays()]
                )
                reasons.append((await _get(ctx, item_id)).waiting_reason)

        for pid in (2, 3):
            assert (
                f"X1C: Waiting for filament: X1C-{pid} (needs PLA (Red)) | Busy: X1C-1; P1S: Busy: P1S-4, P1S-5"
                in reasons
            )
        assert "Busy: X1C-1 | Busy: P1S-4, P1S-5" in reasons
        assert waiting.await_count == 1, reasons

    @pytest.mark.asyncio
    async def test_no_stock_is_told_once_while_the_priority_countdown_runs(self, ctx):
        # Loaded filament first: the reason ends in "priority in N h", another N in each
        # pass. X1C-3 is switched off with the red too, and has no plug: that part is
        # kept, and the suffix follows it. X1C-2 stands idle in every other pass.
        await _set(ctx, "filament_override_inventory", "true")
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        reasons = []

        with patch(OUT_OF_STOCK, AsyncMock()) as out_of_stock, patch.dict(LOADED, {3: "FF0000FF"}):
            for hours, idle_one in enumerate((2, None, 2, None, 2), start=20):
                await _mode(ctx, hours=str(hours))
                await _run(
                    ctx,
                    scheduler,
                    idle=lambda pid, i=idle_one: pid == i,
                    connected=lambda pid: pid != 3,
                    extra_patches=[_trays(), _no_stock()],
                )
                reasons.append((await _get(ctx, item_id)).waiting_reason)

        others = "Busy: X1C-1 | Offline, no Auto On smart plug: X1C-3"
        wait = f"Waiting for filament: X1C-2 (needs PLA (Red){_NO_STOCK_SUFFIX}) | {others}"
        assert reasons == [
            f"{wait} · priority in 10 h",
            others,
            f"{wait} · priority in 12 h",
            others,
            f"{wait} · priority in 14 h",
        ]
        out_of_stock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_what_was_told_is_forgotten_with_the_job(self, ctx):
        await _set(ctx, "queue_loaded_filament_first", "false")
        gone = await _add_item(ctx, filament_overrides=json.dumps([RED]), position=1)
        kept = await _add_item(ctx, filament_overrides=json.dumps([RED]), position=2)
        scheduler = PrintScheduler()
        await _run(ctx, scheduler, idle=lambda pid: pid != 1, extra_patches=[_trays()])
        assert set(scheduler._waiting_told) == {gone, kept}

        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == gone).values(status="cancelled"))
            await db.commit()
        await _run(ctx, scheduler, idle=lambda pid: pid != 1, extra_patches=[_trays()])

        assert set(scheduler._waiting_told) == {kept}

    def test_the_ask_leaves_out_printer_names_and_busy_parts(self):
        def asks(reason, *others):
            return _what_wait_asks([("X1C", reason), *others])

        two = "Waiting for filament: X1C-2 (needs PLA (Red)) | Busy: X1C-1"
        three = "Waiting for filament: X1C-3 (needs PLA (Red)) | Busy: X1C-1, X1C-2"
        both = "Waiting for filament: X1C-3 (needs PLA (Red)); X1C-2 (needs PLA (Red))"
        assert asks(two) == asks(three) == asks(both)
        assert asks(two) != asks(two.replace("Red", "Blue"))
        assert asks(two) != asks(f"{two} | Offline, no Auto On smart plug: X1C-4")
        # Another model that is only busy changes nothing; one that asks for something does.
        assert asks(two, ("P1S", "Busy: P1S-4")) == asks(three, ("P1S", "Busy: P1S-5")) == asks(two)
        assert asks(two, ("P1S", "Waiting for filament: P1S-4 (needs PLA (Red))")) != asks(two)
        # Other asks are told as before.
        assert asks("Offline, no Auto On smart plug: X1C-1") is None
        assert asks("Busy: X1C-1", ("P1S", "Busy: P1S-4")) is None
