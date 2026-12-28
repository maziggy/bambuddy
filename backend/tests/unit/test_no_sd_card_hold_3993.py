"""A printer that says its card slot is empty gets no queue jobs (#3993).

Measured: a P1S without its card refused every upload with 550, and an H2D
(internal eMMC or not) with 553. The queue sent job after job there anyway,
each spending its retries, and the 550 was described as a Bambuddy-side
problem. Now such a printer is held with "No SD card or USB drive: <printer>", shows in the
To do list, and a refused upload says the card is missing. The A1 and A1 mini
have no slot and a printer that never reported one is unchanged (#2780).
"""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.bambu_ftp import FtpFailure, FtpFailureKind, describe_upload_failure
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.print_storage import reports_no_card
from backend.app.services.queue_todo import KIND_NO_SD_CARD, TodoJob, build_todo
from backend.tests.unit.test_plate_changer_capacity_3575 import (  # noqa: F401 - fixtures
    SCHED,
    _add_item,
    _add_printer,
    _item,
    ctx,
)


def _state(*, sdcard: bool, reported: bool) -> SimpleNamespace:
    """An idle printer's status, as far as the queue reads it."""
    return SimpleNamespace(sdcard=sdcard, sdcard_reported=reported, state="IDLE", gcode_state="IDLE", connected=True)


NO_CARD = _state(sdcard=False, reported=True)
CARD = _state(sdcard=True, reported=True)
NEVER_SAID = _state(sdcard=False, reported=False)


class TestReportsNoCard:
    @pytest.mark.parametrize("model", ["P1S", "X1C", "H2D", "P2S", None])
    def test_an_empty_slot_on_a_printer_with_one(self, model):
        assert reports_no_card(NO_CARD, model) is True

    @pytest.mark.parametrize("model", ["A1", "A1 Mini", "N2S"])
    def test_a_printer_without_a_slot_never_counts(self, model):
        assert reports_no_card(NO_CARD, model) is False

    @pytest.mark.parametrize("state", [CARD, NEVER_SAID, None])
    def test_a_card_or_nothing_said_is_not_empty(self, state):
        assert reports_no_card(state, "P1S") is False


class TestUploadMessage:
    @pytest.mark.parametrize(
        ("kind", "code"),
        [(FtpFailureKind.NOT_FOUND, "550"), (FtpFailureKind.STORAGE, "553")],
    )
    def test_a_refused_upload_without_a_card_names_the_card(self, kind, code):
        message = describe_upload_failure(FtpFailure(kind, "refused", code), no_card=True)
        assert message == "The printer reports no SD card. Check that the card is inserted and detected on the printer."

    def test_with_a_card_the_550_reads_as_before(self):
        message = describe_upload_failure(FtpFailure(FtpFailureKind.NOT_FOUND, "refused", "550"))
        assert "Bambuddy-side" in message

    def test_a_timeout_is_not_blamed_on_the_card(self):
        message = describe_upload_failure(FtpFailure(FtpFailureKind.TIMEOUT, "timeout"), no_card=True)
        assert "SD card" not in message


async def _run(ctx, scheduler, statuses):
    """One check_queue pass with each printer's status. Returns the _launch_uploads mock."""
    launched = MagicMock()
    patches = [
        patch(f"{SCHED}.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch(f"{SCHED}.printer_manager.is_connected", MagicMock(return_value=True)),
        patch(f"{SCHED}.printer_manager.get_status", MagicMock(side_effect=lambda pid: statuses.get(pid))),
        patch(f"{SCHED}.printer_manager.is_awaiting_plate_clear", MagicMock(return_value=False)),
        patch(f"{SCHED}.ha_sensor_manager.blocked_printers", AsyncMock(return_value={})),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_assigned", AsyncMock()),
        patch(f"{SCHED}.compute_deficit_for_queue_item", AsyncMock(return_value=[])),
        patch.object(scheduler, "_filament_short_on", AsyncMock(return_value=False)),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=None)),
        patch.object(scheduler, "_block_on_filament_deficit", AsyncMock(return_value=False)),
        patch.object(scheduler, "_block_on_unmatched_filament", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[])),
        patch.object(scheduler, "_launch_uploads", launched),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()
    return launched


class TestPinnedItem:
    @pytest.mark.asyncio
    async def test_a_printer_without_its_card_holds_the_job(self, ctx):
        await _add_printer(ctx, 1, model="P1S", name="P1S-01")
        item_id = await _add_item(ctx, printer_id=1)

        launched = await _run(ctx, PrintScheduler(), {1: NO_CARD})

        launched.assert_not_called()
        row = await _item(ctx, item_id)
        assert (row.status, row.waiting_reason) == ("pending", "No SD card or USB drive: P1S-01")

    @pytest.mark.asyncio
    async def test_the_card_back_releases_it(self, ctx):
        await _add_printer(ctx, 1, model="P1S", name="P1S-01")
        item_id = await _add_item(ctx, printer_id=1)
        scheduler = PrintScheduler()
        await _run(ctx, scheduler, {1: NO_CARD})

        launched = await _run(ctx, scheduler, {1: CARD})

        assert launched.call_args[0][0] == [item_id]

    @pytest.mark.asyncio
    async def test_a_printer_that_never_said_dispatches_as_before(self, ctx):
        await _add_printer(ctx, 1, model="P1S")
        item_id = await _add_item(ctx, printer_id=1)

        launched = await _run(ctx, PrintScheduler(), {1: NEVER_SAID})

        assert launched.call_args[0][0] == [item_id]

    @pytest.mark.asyncio
    async def test_an_a1_has_no_slot_to_be_empty(self, ctx):
        await _add_printer(ctx, 1, model="A1", name="A1-01")
        await _add_printer(ctx, 2, model="P1S", name="P1S-02")
        await _add_item(ctx, printer_id=2)
        scheduler = PrintScheduler()

        await _run(ctx, scheduler, {1: NO_CARD, 2: NO_CARD})

        assert scheduler._no_sd_card == {2: "P1S-02"}


class TestModelBasedItem:
    @pytest.mark.asyncio
    async def test_the_job_goes_to_a_printer_with_a_card(self, ctx):
        await _add_printer(ctx, 1)
        await _add_printer(ctx, 2)
        item_id = await _add_item(ctx, target_model="X1C")

        launched = await _run(ctx, PrintScheduler(), {1: NO_CARD, 2: CARD})

        launched.assert_called_once()
        assert (await _item(ctx, item_id)).printer_id == 2

    @pytest.mark.asyncio
    async def test_only_printers_without_a_card_say_so(self, ctx):
        await _add_printer(ctx, 1)
        item_id = await _add_item(ctx, target_model="X1C")

        launched = await _run(ctx, PrintScheduler(), {1: NO_CARD})

        launched.assert_not_called()
        reason = (await _item(ctx, item_id)).waiting_reason or ""
        assert "No SD card or USB drive: X1C-01" in reason
        assert "Busy" not in reason


class TestTodo:
    def test_a_printer_without_its_card_is_on_the_list(self):
        job = TodoJob(7, "Benchy", frozenset({1}), 1, None, None, False, False, None)
        todo = build_todo([job], {1: "P1S-01"}, {}, [], {}, [], None, {1: "P1S"}, [1])

        [group] = todo["groups"]
        assert [(e["kind"], [j["id"] for j in e["jobs"]]) for e in group["entries"]] == [(KIND_NO_SD_CARD, [7])]


class TestForcedColour:
    """A forced colour loaded only on a printer without its card (#4039)."""

    @pytest.mark.asyncio
    async def test_the_reason_names_the_card_not_the_colour(self):
        from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import ctx as make_ctx
        from backend.tests.unit.test_scheduler_out_of_stock_3590 import FORCED, MISSING

        async for fleet in make_ctx.__wrapped__():
            scheduler = PrintScheduler()
            scheduler._no_sd_card = {5: "P1S-5"}
            holds: dict = {}
            # P1S-4 is idle without the colour; P1S-5 has it but no card.
            with (
                patch(f"{SCHED}.printer_manager.is_connected", MagicMock(return_value=True)),
                patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
                patch.object(
                    scheduler, "_missing_force_color_pairs", MagicMock(return_value=[(MISSING[0], FORCED[0])])
                ),
            ):
                async with fleet.session_maker() as db:
                    printer, reason = await scheduler._find_idle_printer_for_model(
                        db, "P1S", set(), filament_overrides=FORCED, holds_out=holds
                    )

            assert printer is None
            assert reason == "No SD card or USB drive: P1S-5"
            assert holds == {}
