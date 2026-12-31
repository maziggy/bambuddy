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
from backend.app.services.print_scheduler import (
    _FILAMENT,
    _HAS_PRIORITY,
    _NO_STOCK_SUFFIX,
    PrintScheduler,
    _refused_upload_hold_reason,
    _WaitNotices,
)
from backend.app.services.queue_todo import KIND_LOAD_FILAMENT, TodoFilament, TodoJob, build_todo
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _add_item,
    _dispatched,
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
SHORT = "PLA in A1 (40 g left, needs 120 g)"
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
                    short_text=AsyncMock(return_value=SHORT),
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
    async def test_the_idle_printers_are_named_next_to_one_that_refused_an_upload(self, ctx):
        # X1C-1 has the red and is tried again by itself; no printer is busy.
        (_, reason), holds, _ = await self._find(ctx, idle=lambda pid: True, exclude={1}, refused_uploads={1: None})

        assert reason == f"{WAITING} | {_refused_upload_hold_reason('X1C-1', None)}"
        assert set(holds) == {2, 3}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("external_only", [False, True])
    async def test_a_refused_printers_ams_does_not_count_for_an_external_spool_job(self, ctx, external_only):
        # X1C-1 has the red in its AMS only, where a job set to "External spool only" (#4128) finds none.
        taken: list[str] = []
        await self._find(
            ctx,
            idle=lambda pid: True,
            exclude={1},
            refused_uploads={1: None},
            colour_on_taken=taken,
            external_only=external_only,
        )

        assert taken == ([] if external_only else ["X1C-1"])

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
            f"Waiting for filament: X1C-1: {SHORT}; X1C-3 (needs PLA (Red)) | "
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

        assert reason == (f"Waiting for filament: X1C-2: {SHORT}; X1C-3 (needs PLA (Red)) | {words} | Busy: X1C-1")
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
            f"Waiting for filament: X1C-1: {SHORT}; X1C-2 (needs PLA (Red)); X1C-3 (needs PLA (Red)) | Busy: X1C-1"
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
    @pytest.mark.parametrize(("hours", "told"), [("48", 0), ("None", 1)])
    async def test_loaded_filament_first_names_it_without_a_countdown(self, ctx, hours, told):
        # Past the wait limit, but the job starts on X1C-1 by itself: no priority. With
        # a limit a filament wait is told on gaining it, so this one is not told.
        await _mode(ctx, hours=hours)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]), waiting_reason="Busy: X1C-1", age_hours=49)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for _ in range(3):
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid != 1, extra_patches=[_trays()])

        reason = (await _get(ctx, item_id)).waiting_reason
        assert reason == f"{WAITING} | Busy: X1C-1"
        assert waiting.await_count == told
        assert _load_entries(_todo(scheduler, item_id))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("colour_on_busy", [True, False])
    async def test_only_a_job_no_printer_has_the_colour_for_keeps_one_free(self, ctx, colour_on_busy):
        # Both jobs are past the wait limit. The blue one behind it fits X1C-2, the
        # only idle printer: it waits only while the red job needs that one.
        await _mode(ctx)
        red = await _add_item(ctx, filament_overrides=json.dumps([RED]), position=1, age_hours=49)
        blue = {**RED, "color": "#0000FF", "color_name": "Blue"}
        behind = await _add_item(ctx, filament_overrides=json.dumps([blue]), position=2, age_hours=49)

        with patch.dict(LOADED, {} if colour_on_busy else {1: "0000FFFF"}):
            result = await _run(ctx, PrintScheduler(), idle=lambda pid: pid == 2, extra_patches=[_trays()])

        assert (await _get(ctx, red)).waiting_reason.endswith(_HAS_PRIORITY) is not colour_on_busy
        assert _dispatched(result) == ([behind] if colour_on_busy else [])

    @pytest.mark.asyncio
    async def test_a_busy_printer_too_short_for_the_job_keeps_the_countdown(self, ctx):
        # X1C-1 has the red but too little of it: the job does not start there by itself.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        await _run(ctx, PrintScheduler(), idle=lambda pid: pid != 1, short={1}, extra_patches=[_trays()])

        reason = (await _get(ctx, item_id)).waiting_reason
        assert "X1C-2 (needs PLA (Red))" in reason
        assert "priority in" in reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize("colour_on_refused", [True, False])
    async def test_a_refused_printer_ends_the_countdown_only_with_the_colour(self, ctx, colour_on_refused):
        # X1C-1 refused an upload and is tried again by itself; the others stand idle without the red.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        scheduler._upload_backoff[1] = time.monotonic() + 600

        with patch.dict(LOADED, {} if colour_on_refused else {1: "0000FFFF"}):
            await _run(ctx, scheduler, extra_patches=[_trays()])

        reason = (await _get(ctx, item_id)).waiting_reason
        assert reason.startswith(f"{WAITING} | {_refused_upload_hold_reason('X1C-1', None)}")
        assert ("priority in" in reason) is not colour_on_refused

    @staticmethod
    async def _third_needs_someone(ctx, what):
        """X1C-3 is off without a smart plug, or its plate changer is empty. Returns who is connected."""
        if what == "offline":
            return lambda pid: pid != 3
        async with ctx.session_maker() as db:
            await db.execute(update(Printer).where(Printer.id == 3).values(plate_capacity=4, plates_remaining=0))
            await db.commit()
        return lambda pid: True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("from_start", [True, False])
    @pytest.mark.parametrize(
        ("what", "words"),
        [("offline", "Offline, no Auto On smart plug: X1C-3"), ("plates", "Plate changer empty: X1C-3")],
    )
    async def test_what_else_the_job_asks_for_is_told_with_a_maximum_wait(self, ctx, what, words, from_start):
        # X1C-1 prints with the red, X1C-2 is idle without it: no countdown and no notice
        # for the red. X1C-3 needs someone, from the start or only later.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        with patch.dict(LOADED, {3: "FF0000FF"} if what == "offline" else {}):
            if not from_start:
                await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid == 2, extra_patches=[_trays()])
                assert _load_entries(_todo(scheduler, item_id))
                waiting.assert_not_awaited()
            connected = await self._third_needs_someone(ctx, what)
            # X1C-2 starts a print of its own in the last pass.
            for idle_one in (2, 2, None):
                await _run(
                    ctx,
                    scheduler,
                    waiting=waiting,
                    idle=lambda pid, i=idle_one: pid == i,
                    connected=connected,
                    extra_patches=[_trays()],
                )

        waiting.assert_awaited_once()
        told = waiting.await_args.kwargs["waiting_reason"]
        assert "X1C-2 (needs PLA (Red))" in told
        assert words in told
        assert "priority" not in told

    @pytest.mark.asyncio
    @pytest.mark.parametrize("on", [False, True])
    @pytest.mark.parametrize(
        ("what", "words"),
        [("offline", "Offline, no Auto On smart plug: X1C-3"), ("plates", "Plate changer empty: X1C-3")],
    )
    async def test_what_joins_a_told_colour_wait_is_told_without_a_maximum_wait(self, ctx, what, words, on):
        # The red for X1C-2 is told first. X1C-3 then needs someone, with no pass
        # in between in which every printer is busy.
        await _mode(ctx, on=on, hours="None")
        await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        with patch.dict(LOADED, {3: "FF0000FF"} if what == "offline" else {}):
            for _ in range(2):
                await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid == 2, extra_patches=[_trays()])
            connected = await self._third_needs_someone(ctx, what)
            for _ in range(2):
                await _run(
                    ctx,
                    scheduler,
                    waiting=waiting,
                    idle=lambda pid: pid == 2,
                    connected=connected,
                    extra_patches=[_trays()],
                )

        told = [c.kwargs["waiting_reason"] for c in waiting.await_args_list]
        assert len(told) == 2, told
        assert words not in told[0]
        assert words in told[1]

    @pytest.mark.asyncio
    async def test_what_joins_as_the_job_stops_starting_by_itself_is_told(self, ctx):
        # Loaded filament first without a limit: the red for X1C-2 is told while X1C-1 prints
        # with it. Then X1C-1 goes off and X1C-3 runs out of plates in the same pass.
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid == 2, extra_patches=[_trays()])
        await self._third_needs_someone(ctx, "plates")
        for _ in range(2):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                idle=lambda pid: pid == 2,
                connected=lambda pid: pid != 1,
                extra_patches=[_trays()],
            )

        told = [c.kwargs["waiting_reason"] for c in waiting.await_args_list]
        assert len(told) == 2, told
        assert "Plate changer empty: X1C-3" in told[1]
        assert (await _get(ctx, item_id)).waiting_reason == told[1]

    @pytest.mark.asyncio
    async def test_priority_is_told_once_while_the_printer_with_the_colour_comes_and_goes(self, ctx):
        # Past the wait limit. X1C-1 prints with the red and has no smart plug: each time it
        # loses its connection the job has priority, and starts by itself once it is back.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]), age_hours=49)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        reasons = []

        for online in (True, False, True, False, True, False):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                idle=lambda pid: pid != 1,
                connected=lambda pid, o=online: o or pid != 1,
                extra_patches=[_trays()],
            )
            reasons.append((await _get(ctx, item_id)).waiting_reason)

        assert [r.endswith(_HAS_PRIORITY) for r in reasons] == [False, True] * 3
        assert waiting.await_count == 1, [c.kwargs["waiting_reason"] for c in waiting.await_args_list]

    def test_priority_stays_told_while_the_job_is_being_sent(self):
        # The job told of is matched to a printer; another one shows the same filament without
        # the priority. A refused upload that hands the job back does not tell it again.
        scope = ("model", ("X1C",))
        priority = {(_FILAMENT, "PLA (Red)" + _HAS_PRIORITY)}
        notices = _WaitNotices()
        assert notices.claim(1, scope, priority)
        notices.settle({1: (scope, priority)})

        notices.settle({1: None, 2: (scope, {(_FILAMENT, "PLA (Red)")})})
        assert not notices.claim(1, scope, priority)

        # Another filament in its place ends the ask.
        notices.settle({1: None, 2: (scope, {(_FILAMENT, "PLA (Blue)")})})
        assert notices.claim(1, scope, priority)

    @pytest.mark.asyncio
    async def test_a_printer_going_off_as_a_countdown_ends_is_told(self, ctx):
        # No printer has the red: the countdown runs. Then X1C-1 is given the red and prints,
        # which ends it, and X1C-3 goes off with the red in the same pass.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        with patch.dict(LOADED, {1: "0000FFFF"}):
            await _run(ctx, scheduler, waiting=waiting, idle=lambda pid: pid == 2, extra_patches=[_trays()])
        assert "priority in" in (await _get(ctx, item_id)).waiting_reason
        waiting.assert_not_awaited()
        with patch.dict(LOADED, {3: "FF0000FF"}):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                idle=lambda pid: pid == 2,
                connected=lambda pid: pid != 3,
                extra_patches=[_trays()],
            )

        waiting.assert_awaited_once()
        assert "Offline, no Auto On smart plug: X1C-3" in waiting.await_args.kwargs["waiting_reason"]

    @pytest.mark.asyncio
    async def test_a_printer_going_off_next_to_a_refused_upload_is_told(self, ctx):
        # Every printer has the red. X1C-1 refused an upload and the others print, then X1C-3 goes off.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        scheduler._upload_backoff[1] = time.monotonic() + 600
        waiting = AsyncMock()

        with patch.dict(LOADED, {2: "FF0000FF", 3: "FF0000FF"}):
            for connected in (lambda pid: True, lambda pid: pid != 3):
                await _run(
                    ctx,
                    scheduler,
                    waiting=waiting,
                    idle=lambda pid: False,
                    connected=connected,
                    extra_patches=[_trays()],
                )
                if connected(3):
                    waiting.assert_not_awaited()
                    assert _refused_upload_hold_reason("X1C-1", None) in (await _get(ctx, item_id)).waiting_reason

        waiting.assert_awaited_once()
        assert "Offline, no Auto On smart plug: X1C-3" in waiting.await_args.kwargs["waiting_reason"]

    @pytest.mark.asyncio
    async def test_what_another_model_asks_for_is_told_with_a_maximum_wait(self, ctx):
        # The X1C version starts on X1C-1 by itself; both P1S have the red but are off without a plug.
        await _mode(ctx)
        await _add_item(ctx, variants=["X1C", "P1S"], filament_overrides=json.dumps([RED]))
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps([RED])))
            await db.commit()
        waiting = AsyncMock()

        with patch.dict(LOADED, {4: "FF0000FF", 5: "FF0000FF"}):
            for connected in (lambda pid: True, lambda pid: pid not in (4, 5)):
                await _run(
                    ctx,
                    PrintScheduler(),
                    waiting=waiting,
                    idle=lambda pid: pid == 2,
                    connected=connected,
                    extra_patches=[_trays()],
                )

        waiting.assert_awaited_once()
        assert "P1S: Offline, no Auto On smart plug: P1S-4, P1S-5" in waiting.await_args.kwargs["waiting_reason"]

    @pytest.mark.asyncio
    async def test_a_printer_with_the_colour_bambuddy_can_switch_on_ends_the_countdown(self, ctx):
        # X1C-1 has the red and is off, but its smart plug switches it on by itself.
        await _mode(ctx)
        item_id = await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        plug = SimpleNamespace(
            id=1, name="plug", auto_on=True, enabled=True, printer_id=1, ha_entity_id=None, controls_printer_power=True
        )
        wake = [
            patch.object(scheduler, "_wakeable_printer_ids", AsyncMock(return_value={1})),
            patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[plug])),
            patch.object(scheduler, "_power_on_and_wait", AsyncMock(return_value=False)),
        ]

        await _run(ctx, scheduler, connected=lambda pid: pid != 1, extra_patches=[_trays(), *wake])

        assert (await _get(ctx, item_id)).waiting_reason == f"{WAITING} | Offline: X1C-1"

    @pytest.mark.asyncio
    async def test_a_wait_for_something_else_is_told_with_a_maximum_wait(self, ctx):
        # No filament wait: every printer has the red but is off, with no plug to switch it on.
        await _mode(ctx)
        await _add_item(ctx, filament_overrides=json.dumps([RED]))
        waiting = AsyncMock()

        with patch.dict(LOADED, {2: "FF0000FF", 3: "FF0000FF"}):
            await _run(ctx, PrintScheduler(), waiting=waiting, connected=lambda pid: False, extra_patches=[_trays()])

        waiting.assert_awaited_once()
        assert waiting.await_args.kwargs["waiting_reason"].startswith("Offline, no Auto On smart plug: ")

    @pytest.mark.asyncio
    async def test_a_spool_the_creator_may_not_use_is_told_with_a_maximum_wait(self, ctx):
        # The X1C version starts on X1C-1 by itself, but P1S-4 is held for a blocked external spool.
        await _mode(ctx)
        await _add_item(ctx, variants=["X1C", "P1S"], filament_overrides=json.dumps([RED]), use_ams=False)
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps([RED])))
            await db.commit()
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        blocked = "It would print from a blocked spool"
        extra = [
            patch.object(
                scheduler, "_creator_filament_scope", AsyncMock(return_value=SimpleNamespace(is_unrestricted=False))
            ),
            patch.object(scheduler, "_filament_scope_violation", AsyncMock(return_value=None)),
            patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=None)),
            patch.object(scheduler, "_blocked_external_spools", AsyncMock(return_value=blocked)),
        ]

        with patch.dict(LOADED, {4: "FF0000FF", 5: "FF0000FF"}):
            await _run(ctx, scheduler, waiting=waiting, idle={2, 4}.__contains__, extra_patches=[_trays(), *extra])

        assert [c.kwargs["waiting_reason"] for c in waiting.await_args_list] == [blocked]

    @pytest.mark.asyncio
    async def test_a_model_no_printer_has_the_colour_for_keeps_the_countdown(self, ctx):
        # X1C-1 has the red and prints, but the P1S version needs it loaded: as before.
        await _mode(ctx)
        item_id = await _add_item(ctx, variants=["X1C", "P1S"], filament_overrides=json.dumps([RED]))
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps([RED])))
            await db.commit()

        with patch.dict(LOADED, {4: "0000FFFF", 5: "0000FFFF"}):
            await _run(ctx, PrintScheduler(), idle=lambda pid: pid != 1, extra_patches=[_trays()])

        assert "priority in" in (await _get(ctx, item_id)).waiting_reason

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
    @pytest.mark.parametrize("held_by", ["plate", "door", "filament not in a hotend"])
    async def test_held_for_a_job_pinned_to_it(self, ctx, held_by):
        # The job pinned to X1C-2 is next there once the hold ends.
        pinned_id = await _add_item(ctx, printer_id=2, position=1)
        scheduler = PrintScheduler()
        module = "backend.app.services.print_scheduler"

        def idle(pid, *args, ignore_plate_clear=False, **kwargs):
            return pid == 3 or (pid == 2 and (held_by != "plate" or ignore_plate_clear))

        extra = [patch.object(scheduler, "_is_printer_idle", MagicMock(side_effect=idle))]
        if held_by == "door":
            extra.append(patch(f"{module}.ha_sensor_manager.blocked_printers", AsyncMock(return_value={2: "Door"})))
        elif held_by != "plate":
            extra.append(
                patch(f"{module}._unloaded_rack_slots", lambda status, item: [0] if item.printer_id == 2 else [])
            )
            extra.append(patch(f"{module}._not_loaded_reason", MagicMock(return_value="Load it on the screen")))
        item_id = await self._pass(ctx, scheduler, extra)

        assert (await _get(ctx, pinned_id)).waiting_reason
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
    async def test_none_left_is_told_again_after_a_restock(self, ctx):
        await _set(ctx, "queue_loaded_filament_first", "false")
        await _set(ctx, "filament_override_inventory", "true")
        await _add_item(ctx, filament_overrides=json.dumps([RED]))
        scheduler = PrintScheduler()
        restocked = patch(
            ENTRIES, AsyncMock(return_value=[StockEntry("PLA", "#FF0000", "", "", "", None, None, None, 1, 1000.0)])
        )

        with patch(OUT_OF_STOCK, AsyncMock()) as out_of_stock:
            for stock, told in ((_no_stock(), 1), (_no_stock(), 1), (restocked, 1), (_no_stock(), 2)):
                await _run(ctx, scheduler, idle=lambda pid: pid != 1, extra_patches=[_trays(), stock])
                assert out_of_stock.await_count == told

    @pytest.mark.asyncio
    async def test_printers_lacking_different_things_tell_each_change(self, ctx):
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

        # Both, and both again after each turn of X1C-3, whose red alone was told already (#3967).
        told = [c.kwargs["waiting_reason"] for c in waiting.await_args_list]
        assert len(told) == 3, told

    @pytest.mark.asyncio
    async def test_the_same_colour_for_another_model_is_told_too(self, ctx):
        # X1C-1 and P1S-5 print with the red. X1C-2 stands idle without it, then P1S-4.
        await _set(ctx, "queue_loaded_filament_first", "false")
        await _add_item(ctx, variants=["X1C", "P1S"], filament_overrides=json.dumps([RED]))
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps([RED])))
            await db.commit()
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        with patch.dict(LOADED, {4: "0000FFFF", 5: "FF0000FF"}):
            for idle_one, told in ((2, 1), (None, 1), (4, 2), (None, 2), (4, 2)):
                await _run(
                    ctx, scheduler, waiting=waiting, idle=lambda pid, i=idle_one: pid == i, extra_patches=[_trays()]
                )
                assert waiting.await_count == told, idle_one

    @pytest.mark.asyncio
    async def test_a_spool_the_creator_may_not_use_is_told_next_to_a_wait_already_told(self, ctx):
        # P1S-4 has the red and would print, but from a blocked external spool. X1C-2's
        # wait was told before; it is not what the job waits for now.
        await _set(ctx, "queue_loaded_filament_first", "false")
        await _add_item(ctx, variants=["X1C", "P1S"], filament_overrides=json.dumps([RED]), use_ams=False)
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps([RED])))
            await db.commit()
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        blocked = "It would print from a blocked spool"
        extra = [
            patch.object(
                scheduler, "_creator_filament_scope", AsyncMock(return_value=SimpleNamespace(is_unrestricted=False))
            ),
            patch.object(scheduler, "_filament_scope_violation", AsyncMock(return_value=None)),
            patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=None)),
            patch.object(scheduler, "_blocked_external_spools", AsyncMock(return_value=blocked)),
        ]

        with patch.dict(LOADED, {4: "FF0000FF", 5: "FF0000FF"}):
            for idle_ones in ({2}, set(), {2, 4}):
                await _run(
                    ctx,
                    scheduler,
                    waiting=waiting,
                    idle=idle_ones.__contains__,
                    extra_patches=[_trays(), *extra],
                )

        told = [c.kwargs["waiting_reason"] for c in waiting.await_args_list]
        assert len(told) == 2, told
        assert told[1] == blocked

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("on", "hours"), [(False, "48"), (True, "None"), (True, "48")])
    async def test_a_spool_the_creator_may_not_use_joins_a_colour_wait(self, ctx, on, hours):
        # Red is asked for on X1C-2 while X1C-1 prints with it. Directly after, P1S-4 is
        # free with the red, but would print from a blocked external spool.
        await _mode(ctx, on=on, hours=hours)
        await _add_item(ctx, variants=["X1C", "P1S"], filament_overrides=json.dumps([RED]), use_ams=False)
        async with ctx.session_maker() as db:
            await db.execute(update(PrintQueueVariant).values(filament_overrides=json.dumps([RED])))
            await db.commit()
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        blocked = "It would print from a blocked spool"
        extra = [
            patch.object(
                scheduler, "_creator_filament_scope", AsyncMock(return_value=SimpleNamespace(is_unrestricted=False))
            ),
            patch.object(scheduler, "_filament_scope_violation", AsyncMock(return_value=None)),
            patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=None)),
            patch.object(scheduler, "_blocked_external_spools", AsyncMock(return_value=blocked)),
        ]

        with patch.dict(LOADED, {4: "FF0000FF", 5: "FF0000FF"}):
            for idle_ones in ({2}, {2, 4}, {2, 4}):
                await _run(
                    ctx, scheduler, waiting=waiting, idle=idle_ones.__contains__, extra_patches=[_trays(), *extra]
                )

        told = [c.kwargs["waiting_reason"] for c in waiting.await_args_list]
        assert told[-1] == blocked
        # The colour itself is told before, unless a maximum wait keeps it quiet.
        assert len(told) == (1 if on and hours == "48" else 2), told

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
    async def test_no_stock_is_told_once_with_a_maximum_wait(self, ctx):
        # Loaded filament first: X1C-1 has the red, so no countdown runs. X1C-3 is
        # switched off with the red too, and has no plug: that part is kept. X1C-2
        # stands idle in every other pass.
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
            wait,
            others,
            wait,
            others,
            wait,
        ]
        out_of_stock.assert_awaited_once()
