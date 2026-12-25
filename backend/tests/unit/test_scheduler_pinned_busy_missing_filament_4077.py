"""A pinned job keeps its filament wait while its printer is taken (#4077).

Follow-up to #3964 and #4020, with Loaded filament first on. A job pinned to a
printer that is printing, or kept free for a prioritised job, only named what
it waits for when a spool was short. A job whose forced colour is not loaded
read plain "Busy: X1C-1" and lost its "To do" entry. The missing filament is
named now whether or not a spool is short, and also when the mapping resolves
nothing.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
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
