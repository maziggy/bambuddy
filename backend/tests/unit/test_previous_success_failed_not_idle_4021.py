"""'Only if the previous print succeeded' on a printer that is not idle (#4021).

Follow-up to #3965. A printer whose last print failed holds a job set to the
gate whatever else keeps it from the job: a plate to confirm (which every
failed print raises), a sensor, drying. Only a print running or starting on it
makes it "Busy", as that print becomes its last. A job on such a printer goes
back to its model, or is skipped when the user pinned it, before the printer is
switched on or its plate waited for.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import plate_changer
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _add_item,
    _get,
    _mode,
    _run,
    ctx,  # noqa: F401 - fixture
)

PLUG = SimpleNamespace(
    id=1, name="plug", auto_on=True, enabled=True, printer_id=1, ha_entity_id=None, controls_printer_power=True
)


async def _failed(ctx, printer_id: int) -> None:
    async with ctx.session_maker() as db:
        db.add(
            PrintQueueItem(printer_id=printer_id, status="failed", position=0, completed_at=datetime.now(timezone.utc))
        )
        await db.commit()


async def _find(ctx, scheduler, *, idle=lambda pid: True, status=None, exclude=frozenset(), **kwargs):
    """The matcher for X1C-1..3, all connected."""
    with (
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)),
        patch.object(scheduler, "_is_printer_idle", MagicMock(side_effect=lambda pid, *a, **k: idle(pid))),
    ):
        async with ctx.session_maker() as db:
            return await scheduler._find_idle_printer_for_model(db, "X1C", set(exclude), **kwargs)


class TestMatcher:
    @pytest.mark.asyncio
    async def test_a_failed_printer_waiting_for_its_plate_is_named(self, ctx):
        result = await _find(
            ctx, PrintScheduler(), idle=lambda pid: False, exclude={2, 3}, failed_ids={1}, printing_ids={2, 3}
        )
        assert result == (None, "Last print failed: X1C-1 | Busy: X1C-2, X1C-3")

    @pytest.mark.asyncio
    async def test_a_failed_printer_held_by_a_sensor_or_drying_is_named(self, ctx):
        result = await _find(
            ctx, PrintScheduler(), exclude={1, 2, 3}, drying_ids={1}, failed_ids={1}, printing_ids={2, 3}
        )
        assert result == (None, "Last print failed: X1C-1 | Busy: X1C-2, X1C-3")

    @pytest.mark.asyncio
    async def test_a_short_failed_printer_waiting_for_its_plate_gets_no_filament_hold(self, ctx):
        holds: dict = {}

        async def is_short(pid):
            return pid == 1

        result = await _find(
            ctx,
            PrintScheduler(),
            idle=lambda pid: False,
            exclude={2, 3},
            failed_ids={1},
            printing_ids={2, 3},
            is_short=is_short,
            short_is_missing=True,
            holds_out=holds,
        )

        assert result == (None, "Last print failed: X1C-1 | Busy: X1C-2, X1C-3")
        assert holds == {}

    @pytest.mark.asyncio
    async def test_a_failed_printer_without_the_forced_colour_gets_no_filament_hold(self, ctx):
        scheduler = PrintScheduler()
        holds: dict = {}
        overrides = [{"slot_id": 1, "type": "PLA", "color": "#FF0000", "force_color_match": True}]
        pairs = MagicMock(side_effect=lambda pid, ovr, **_: [("PLA (#FF0000)", ovr[0])])

        with patch.object(scheduler, "_missing_force_color_pairs", pairs):
            result = await _find(
                ctx,
                scheduler,
                idle=lambda pid: False,
                failed_ids={1},
                filament_overrides=overrides,
                holds_out=holds,
            )

        assert "Last print failed: X1C-1" in result[1]
        assert 1 not in holds

    @pytest.mark.asyncio
    async def test_a_print_started_on_the_printer_reads_busy(self, ctx):
        """Not one of the queue's: the printer reports it running."""
        result = await _find(
            ctx, PrintScheduler(), idle=lambda pid: False, status=SimpleNamespace(state="RUNNING"), failed_ids={1}
        )
        assert result == (None, "Busy: X1C-1, X1C-2, X1C-3")


class TestJobOnAFailedPrinter:
    def _plug(self, scheduler):
        power_on = AsyncMock(return_value=False)
        return power_on, [
            patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[PLUG])),
            patch.object(scheduler, "_power_on_and_wait", power_on),
            patch.object(scheduler, "_cached_filament_shortfall", MagicMock(return_value=[])),
        ]

    @pytest.mark.asyncio
    async def test_a_staged_model_job_goes_back_without_waking_the_printer(self, ctx):
        await _mode(ctx, on=False)
        await _failed(ctx, 1)
        item_id = await _add_item(ctx, printer_id=1, target_model="X1C", require_previous_success=True)
        scheduler = PrintScheduler()
        power_on, patches = self._plug(scheduler)

        await _run(ctx, scheduler, connected=lambda pid: pid != 1, extra_patches=patches)

        power_on.assert_not_awaited()
        assert (await _get(ctx, item_id)).printer_id is None

    @pytest.mark.asyncio
    async def test_a_pinned_job_is_skipped_without_waking_the_printer(self, ctx):
        await _mode(ctx, on=False)
        await _failed(ctx, 1)
        item_id = await _add_item(ctx, printer_id=1, require_previous_success=True)
        scheduler = PrintScheduler()
        power_on, patches = self._plug(scheduler)

        with patch("backend.app.services.notification_service.notification_service.on_queue_job_skipped", AsyncMock()):
            await _run(ctx, scheduler, connected=lambda pid: pid != 1, extra_patches=patches)

        power_on.assert_not_awaited()
        assert (await _get(ctx, item_id)).status == "skipped"

    @pytest.mark.asyncio
    async def test_a_staged_job_does_not_wait_for_the_failed_printers_plate(self, ctx):
        await _mode(ctx, on=False)
        await _failed(ctx, 1)
        item_id = await _add_item(ctx, printer_id=1, target_model="X1C", require_previous_success=True)

        await _run(ctx, PrintScheduler(), idle=lambda pid: pid != 1)

        item = await _get(ctx, item_id)
        assert (item.printer_id, item.waiting_reason) == (None, None)

    @pytest.mark.asyncio
    async def test_a_pinned_job_behind_a_new_print_waits(self, ctx):
        """The print running there becomes the printer's last: nothing to skip for yet."""
        await _mode(ctx, on=False)
        await _failed(ctx, 1)
        await _add_item(ctx, printer_id=1, status="printing")
        item_id = await _add_item(ctx, printer_id=1, require_previous_success=True, position=2)

        await _run(ctx, PrintScheduler(), idle=lambda pid: pid != 1)

        item = await _get(ctx, item_id)
        assert (item.status, item.waiting_reason) == ("pending", "Busy: X1C-1")


class TestWhatCountsAsPrinting:
    """A pass names a failed X1C-1 "Busy" only while a print runs or starts there.

    X1C-2 and X1C-3 are printing queue jobs, so a model job with the gate has
    nowhere to go and its reason says why of each printer.
    """

    async def _pass(self, ctx, scheduler, *, extra=(), first=None):
        await _mode(ctx, on=False)
        await _failed(ctx, 1)
        for pid in (2, 3):
            await _add_item(ctx, printer_id=pid, status="printing")
        item_id = await _add_item(ctx, target_model="X1C", require_previous_success=True, position=5)
        await _run(ctx, scheduler, idle=lambda pid: pid == 1, extra_patches=extra)
        return (await _get(ctx, item_id)).waiting_reason

    @pytest.mark.asyncio
    async def test_idle_it_reads_last_print_failed(self, ctx):
        reason = await self._pass(ctx, PrintScheduler())
        assert reason.startswith("Last print failed: X1C-1")

    @pytest.mark.asyncio
    async def test_a_queue_job_printing_there(self, ctx):
        await _add_item(ctx, printer_id=1, status="printing")
        reason = await self._pass(ctx, PrintScheduler())
        assert "Last print failed" not in reason
        assert "Busy: X1C-1, X1C-2, X1C-3" in reason

    @pytest.mark.asyncio
    async def test_an_upload_in_flight(self, ctx):
        scheduler = PrintScheduler()
        scheduler._inflight = {999: (MagicMock(), 1)}
        reason = await self._pass(ctx, scheduler)
        assert "Busy: X1C-1, X1C-2, X1C-3" in reason

    @pytest.mark.asyncio
    async def test_inside_the_post_dispatch_hold(self, ctx):
        scheduler = PrintScheduler()
        scheduler._dispatch_holds = {1: object()}
        reason = await self._pass(
            ctx, scheduler, extra=[patch.object(scheduler, "_printer_in_dispatch_hold", MagicMock(return_value=True))]
        )
        assert "Busy: X1C-1, X1C-2, X1C-3" in reason

    @pytest.mark.asyncio
    async def test_reading_the_spools_before_a_print(self, ctx):
        scheduler = PrintScheduler()
        scheduler._rfid_reads = {1: MagicMock()}
        reason = await self._pass(ctx, scheduler)
        assert "X1C-1" in reason
        assert "Last print failed" not in reason

    @pytest.mark.asyncio
    async def test_a_print_being_closed_out_on_a_plate_changer(self, ctx):
        scheduler = PrintScheduler()
        plate_changer._count_pending.add(1)
        try:
            reason = await self._pass(
                ctx,
                scheduler,
                extra=[
                    patch.object(scheduler, "_load_plate_changers", AsyncMock()),
                    patch.object(scheduler, "_plate_changer_ids", {1}),
                ],
            )
        finally:
            plate_changer._count_pending.discard(1)
        assert "Busy: X1C-1, X1C-2, X1C-3" in reason

    @pytest.mark.asyncio
    async def test_claimed_by_a_job_this_pass(self, ctx):
        """A job without the gate takes X1C-1 first; the print it starts becomes the last."""
        await _add_item(ctx, printer_id=1, position=1)
        reason = await self._pass(ctx, PrintScheduler())
        assert "Busy: X1C-1, X1C-2, X1C-3" in reason
