"""A pinned job keeps its filament wait while its printer is taken (#4077).

Follow-up to #3964 and #4020, with Loaded filament first on. A job pinned to a
printer that is printing, or kept free for a prioritised job, only named what
it waits for when a spool was short. A job whose forced colour is not loaded
read plain "Busy: X1C-1" and lost its "To do" entry. The missing filament is
named now whether or not a spool is short, and also when the mapping resolves
nothing.
"""

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import update

from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import PrintScheduler, _hold_part
from backend.app.services.queue_todo import FilamentHold, todo_filament_from_requirement
from backend.tests.unit.test_scheduler_filament_wait_taken_4020 import PLA
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _BROWN,
    _BROWN_TEXT,
    _DEFICIT_TEXT,
    _add_item,
    _dispatched,
    _get,
    _mode,
    _run,
    _set,
    ctx,  # noqa: F401 - fixture
)

BROWN = todo_filament_from_requirement(_BROWN[0])
KEPT_FREE = "Busy: X1C-1 (kept free for a job waiting for filament)"
_FORCED_BLACK = [{"slot_id": 1, "type": "PLA", "color": "#000000", "color_name": "Black", "force_color_match": True}]


def _mapping(scheduler, mapping=(0,)):
    """The mapping the pinned check gets, and the short spools as the To do list records them."""
    return [
        patch.object(
            scheduler,
            "_compute_ams_mapping_for_printer",
            AsyncMock(return_value=list(mapping) if mapping is not None else None),
        ),
        patch.object(scheduler, "_deficit_todo_filaments", AsyncMock(return_value=[PLA])),
    ]


class TestPrintingPrinter:
    @pytest.mark.asyncio
    async def test_a_forced_colour_not_loaded_is_named_with_busy(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, unmatched_items={item_id}, idle=lambda pid: False, extra_patches=_mapping(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_BROWN_TEXT} | Busy: X1C-1 · priority in 38 h"
        )
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, None, (BROWN,))]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mapping", [None, ()], ids=["no-mapping", "empty-mapping"])
    async def test_a_mapping_that_resolves_nothing_still_names_it(self, ctx, mapping):
        """The real finder, on a printer with trays where the forced colour is not one of them."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1, filament_overrides=json.dumps(_FORCED_BLACK))
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            real_unmatched=True,
            idle=lambda pid: False,
            extra_patches=_mapping(scheduler, mapping),
        )

        reason = (await _get(ctx, item_id)).waiting_reason
        assert reason.startswith("Waiting for filament: PLA")
        assert " | Busy: X1C-1" in reason
        holds = scheduler.filament_holds_snapshot()[item_id]
        assert [h.printer_id for h in holds] == [1]

    @pytest.mark.asyncio
    async def test_the_missing_filament_comes_before_the_short_spool(self, ctx):
        """The short-spool case (#4020) reads as before."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            deficit_items={item_id},
            unmatched_items={item_id},
            idle=lambda pid: False,
            extra_patches=_mapping(scheduler),
        )

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_BROWN_TEXT}, {_DEFICIT_TEXT} | Busy: X1C-1 · priority in 38 h"
        )
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, None, (BROWN, PLA))]

    @pytest.mark.asyncio
    async def test_print_anyway_reads_plain_busy(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1, skip_filament_check=True)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, unmatched_items={item_id}, idle=lambda pid: False, extra_patches=_mapping(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"
        assert scheduler.filament_holds_snapshot().get(item_id) in (None, [])

    @pytest.mark.asyncio
    async def test_lacking_nothing_it_reads_plain_busy(self, ctx):
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, idle=lambda pid: False, extra_patches=_mapping(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"
        assert scheduler.filament_holds_snapshot().get(item_id) in (None, [])

    @pytest.mark.asyncio
    async def test_mode_off_keeps_plain_busy(self, ctx):
        await _mode(ctx, on=False)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, unmatched_items={item_id}, idle=lambda pid: False, extra_patches=_mapping(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("first_idle", [False, True], ids=["busy-first", "idle-first"])
    async def test_the_job_waiting_notification_goes_out_once(self, ctx, first_idle):
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1, age_hours=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for idle in (first_idle, not first_idle, False, True, False):
            await _run(
                ctx,
                scheduler,
                waiting=waiting,
                unmatched_items={item_id},
                idle=lambda pid, idle=idle: idle,
                extra_patches=_mapping(scheduler),
            )

        assert (await _get(ctx, item_id)).waiting_reason == f"Waiting for filament: {_BROWN_TEXT} | Busy: X1C-1"
        assert waiting.await_count == 1


class TestStoredMapping:
    """The job's own mapping counts while it fits the printer, as on an idle printer."""

    @staticmethod
    def _two_pla_slots_one_pla_tray(scheduler):
        """A plate with two PLA slots on a printer with one PLA tray; the matcher itself is real."""
        tray = {"type": "PLA", "color": "#000000", "tray_info_idx": "", "ams_id": 0, "tray_id": 0, "global_tray_id": 0}

        async def required(db, item):
            return [{"slot_id": slot, "type": "PLA", "color": "#000000", "used_grams": 10} for slot in (1, 2)]

        return [
            patch.object(scheduler, "_get_filament_requirements", AsyncMock(side_effect=required)),
            patch.object(scheduler, "_build_loaded_filaments", MagicMock(return_value=[tray])),
        ]

    @pytest.mark.asyncio
    async def test_two_slots_mapped_by_hand_to_one_tray_read_plain_busy(self, ctx):
        """The matcher never gives two slots one tray; the job prints as mapped once the printer is free."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1, ams_mapping="[0, 0]")
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        async def one_pass(idle):
            return await _run(
                ctx,
                scheduler,
                waiting=waiting,
                real_unmatched=True,
                idle=lambda pid: idle,
                extra_patches=self._two_pla_slots_one_pla_tray(scheduler),
            )

        await one_pass(idle=False)
        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"
        assert scheduler.filament_holds_snapshot().get(item_id) in (None, [])
        waiting.assert_not_awaited()

        assert _dispatched(await one_pass(idle=True)) == [item_id]

    @pytest.mark.asyncio
    async def test_the_same_job_without_a_mapping_names_the_second_slot(self, ctx):
        """Left to the matcher, slot 2 gets no tray, on the busy printer as on the idle one."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            real_unmatched=True,
            idle=lambda pid: False,
            extra_patches=self._two_pla_slots_one_pla_tray(scheduler),
        )

        assert (await _get(ctx, item_id)).waiting_reason.startswith("Waiting for filament: PLA")

    @pytest.mark.asyncio
    async def test_a_mapping_to_a_tray_no_longer_loaded_does_not_count(self, ctx):
        """The spool was taken out since: dispatch would match again, so the missing filament is named."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1, ams_mapping="[0, 3]")
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            real_unmatched=True,
            idle=lambda pid: False,
            extra_patches=self._two_pla_slots_one_pla_tray(scheduler),
        )

        assert (await _get(ctx, item_id)).waiting_reason.startswith("Waiting for filament: PLA")

    @pytest.mark.asyncio
    async def test_without_a_mapping_here_the_jobs_own_columns_name_no_short_spool(self, ctx):
        """The stored mapping does not fit and nothing matches: its short spool is not what the job would use."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1, ams_mapping="[7]")
        scheduler = PrintScheduler()

        await _run(
            ctx,
            scheduler,
            deficit_items={item_id},
            idle=lambda pid: False,
            extra_patches=[
                *_mapping(scheduler, None),
                patch.object(scheduler, "_stored_mapping_conflict", AsyncMock(return_value="tray 7 is not loaded")),
            ],
        )

        assert (await _get(ctx, item_id)).waiting_reason == "Busy: X1C-1"
        assert scheduler.filament_holds_snapshot().get(item_id) in (None, [])


class TestPrinterKeptFree:
    """Printer 1 is kept free for an older job that has waited past the limit."""

    @pytest.mark.asyncio
    async def test_a_forced_colour_not_loaded_is_named_with_busy(self, ctx):
        await _mode(ctx)
        await _add_item(ctx, printer_id=1, position=1, age_hours=49)
        item_id = await _add_item(ctx, printer_id=1, position=2, age_hours=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, deficit_items={1}, unmatched_items={item_id}, extra_patches=_mapping(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == (
            f"Waiting for filament: {_BROWN_TEXT} | {KEPT_FREE} · priority in 47 h"
        )
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, None, (BROWN,))]

    @pytest.mark.asyncio
    async def test_lacking_nothing_it_reads_plain_busy(self, ctx):
        await _mode(ctx)
        await _add_item(ctx, printer_id=1, position=1, age_hours=49)
        item_id = await _add_item(ctx, printer_id=1, position=2, age_hours=1)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, deficit_items={1}, extra_patches=_mapping(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == KEPT_FREE

    @pytest.mark.asyncio
    async def test_print_anyway_reads_plain_busy(self, ctx):
        await _mode(ctx)
        await _add_item(ctx, printer_id=1, position=1, age_hours=49)
        item_id = await _add_item(ctx, printer_id=1, position=2, age_hours=1, skip_filament_check=True)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, deficit_items={1}, unmatched_items={item_id}, extra_patches=_mapping(scheduler))

        assert (await _get(ctx, item_id)).waiting_reason == KEPT_FREE


class TestThePrintersOwnHoldIsTold:
    """A plate to confirm, an empty plate changer or a missing card is said once, also
    when the filament wait next to it was said before."""

    HOLDS = {
        "plate": "Waiting for plate confirmation: X1C-1",
        "changer": "Plate changer empty: X1C-1",
        "card": "No SD card or USB drive: X1C-1",
    }

    async def _pass(self, ctx, scheduler, item_id, waiting, hold=None, *, lacks=True, extra=()):
        """One pass with X1C-1 taken: printing, or held by *hold*."""
        await _set(ctx, "require_plate_clear", "true")

        def loads(attr, on):
            async def load(_db):
                setattr(scheduler, attr, {1: "X1C-1"} if on else {})

            return load

        await _run(
            ctx,
            scheduler,
            waiting=waiting,
            unmatched_items={item_id} if lacks else frozenset(),
            idle=lambda pid: False,
            extra_patches=[
                *_mapping(scheduler),
                patch.object(scheduler, "_load_plate_changers", loads("_plate_changer_empty", hold == "changer")),
                patch.object(scheduler, "_load_no_sd_card", loads("_no_sd_card", hold == "card")),
                patch(
                    "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
                    MagicMock(return_value=hold == "plate"),
                ),
                *extra,
            ],
        )
        return (await _get(ctx, item_id)).waiting_reason

    @staticmethod
    def _told(waiting):
        return [c.kwargs["waiting_reason"] for c in waiting.await_args_list]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hold", list(HOLDS))
    async def test_after_the_filament_wait_was_told(self, ctx, hold):
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()
        missing = f"Waiting for filament: {_BROWN_TEXT}"

        await self._pass(ctx, scheduler, item_id, waiting)
        assert self._told(waiting) == [f"{missing} | Busy: X1C-1"]

        # The print ends: told once, not on every pass, and not again once the filament is loaded.
        for lacks in (True, True, False):
            reason = await self._pass(ctx, scheduler, item_id, waiting, hold, lacks=lacks)
        assert reason == self.HOLDS[hold]
        assert self._told(waiting) == [f"{missing} | Busy: X1C-1", self.HOLDS[hold]]

        # The next print's end is another one.
        await self._pass(ctx, scheduler, item_id, waiting)
        await self._pass(ctx, scheduler, item_id, waiting, hold)
        assert self._told(waiting)[2:] == [self.HOLDS[hold]]

    @pytest.mark.asyncio
    async def test_the_priority_countdown_does_not_repeat_it(self, ctx):
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for hours in ("30", "29", "28"):
            await _mode(ctx, hours=hours)
            await self._pass(ctx, scheduler, item_id, waiting, "plate")

        assert self._told(waiting) == [self.HOLDS["plate"]]

    @pytest.mark.asyncio
    async def test_a_filament_notice_that_names_it_is_the_only_one(self, ctx):
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1)
        waiting = AsyncMock()

        reason = await self._pass(ctx, PrintScheduler(), item_id, waiting, "plate")

        assert reason == f"Waiting for filament: {_BROWN_TEXT} | {self.HOLDS['plate']}"
        assert self._told(waiting) == [reason]

    @pytest.mark.asyncio
    async def test_loading_as_the_printer_reaches_its_plate_tells_the_plate(self, ctx):
        """The filament loaded and the print ended between two passes: the plate is still news."""
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        await self._pass(ctx, scheduler, item_id, waiting)
        reason = await self._pass(ctx, scheduler, item_id, waiting, "plate", lacks=False)

        assert reason == self.HOLDS["plate"]
        assert self._told(waiting) == [f"Waiting for filament: {_BROWN_TEXT} | Busy: X1C-1", self.HOLDS["plate"]]

    @pytest.mark.asyncio
    async def test_a_printer_in_its_upload_cool_off_stays_silent(self, ctx):
        """Its refusal already told the job waits (#3409, #3474): the hold next to the filament is not told again."""
        await _mode(ctx, hours="None")
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        await self._pass(ctx, scheduler, item_id, waiting)
        scheduler._upload_backoff[1] = time.monotonic() + 600
        reason = await self._pass(ctx, scheduler, item_id, waiting)

        assert reason.startswith(f"Waiting for filament: {_BROWN_TEXT} | ")
        assert "Busy: X1C-1" not in reason
        assert self._told(waiting) == [f"Waiting for filament: {_BROWN_TEXT} | Busy: X1C-1"]

    @pytest.mark.asyncio
    async def test_a_separator_in_the_printers_name_tells_its_hold_once(self, ctx):
        await _mode(ctx, hours="None")
        async with ctx.session_maker() as db:
            await db.execute(update(Printer).where(Printer.id == 1).values(name="Farm | X1C"))
            await db.commit()
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        waiting = AsyncMock()

        for _ in range(3):
            reason = await self._pass(ctx, scheduler, item_id, waiting, "plate")

        assert reason == f"Waiting for filament: {_BROWN_TEXT} | Waiting for plate confirmation: Farm | X1C"
        assert self._told(waiting) == [reason]

    @pytest.mark.asyncio
    async def test_a_sensor_hold_stays_silent(self, ctx):
        """An open door shows on the row and is never an alert (#1148)."""
        await _mode(ctx)
        item_id = await _add_item(ctx, printer_id=1)
        waiting = AsyncMock()
        door = patch(
            "backend.app.services.print_scheduler.ha_sensor_manager.blocked_printers",
            AsyncMock(return_value={1: "Enclosure Door"}),
        )

        reason = await self._pass(ctx, PrintScheduler(), item_id, waiting, extra=[door])

        assert " | Waiting on Enclosure Door" in reason
        waiting.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_stored_empty_mapping_is_kept_for_start(ctx):
    """ "[]" is the job's own mapping: Start keeps it, as dispatch does, and matches nothing afresh."""
    item_id = await _add_item(ctx, printer_id=1, ams_mapping="[]")
    scheduler = PrintScheduler()
    compute = AsyncMock(return_value=[0])

    with patch.object(scheduler, "_compute_ams_mapping_for_printer", compute):
        async with ctx.session_maker() as db:
            assert await scheduler._mapping_on_own_printer(db, 1, await _get(ctx, item_id)) == []

    compute.assert_not_awaited()


@pytest.mark.parametrize(
    ("reason", "hold"),
    [
        ("Waiting for filament: PLA Red | Busy: X1C-1", "Busy: X1C-1"),
        ("Waiting for filament: PLA Red | Busy: Farm | X1C · priority in 5 h", "Busy: Farm | X1C"),
        ("Waiting for plate confirmation: X1C-1", "Waiting for plate confirmation: X1C-1"),
        ("Waiting for filament: PLA Red", "Waiting for filament: PLA Red"),
        (None, ""),
    ],
)
def test_the_hold_part_of_a_reason(reason, hold):
    assert _hold_part(reason) == hold
