"""The library trash hold, for jobs with versions and staged jobs (#4023).

Follow-up to #3968. A job with versions for several models (#671) has no file
of its own; the row carries the version a pass checked last. It is held for
the trash only when none of its versions is left to print, and then names
every trashed one. A staged job keeps what it waits for behind the trash
text, so the wait is back once the file is restored, also after a restart.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.queue_todo import KIND_RESTORE_FILE, FilamentHold, TodoJob, build_todo
from backend.tests.unit import test_carried_hold_reread_3968 as carried, test_scheduler_cross_model_variants as variants
from backend.tests.unit.test_carried_hold_reread_3968 import NEEDS_RED, RED, TRAYS
from backend.tests.unit.test_scheduler_model_filament_short_3137 import queue_db  # noqa: F401 - fixture
from backend.tests.unit.test_trashed_file_hold_3968 import TRASH, _trash

MISSING_RED = [{"type": "PLA", "color": "#FF0000", "color_name": "Red"}]
H2S_FILE = "job_H2S.gcode.3mf"
H2C_FILE = "job_H2C.gcode.3mf"


async def _version_file(ctx, item_id, model) -> int:
    async with ctx.session_maker() as db:
        return (
            await db.execute(
                select(PrintQueueVariant.library_file_id).where(
                    PrintQueueVariant.queue_item_id == item_id, PrintQueueVariant.target_model == model
                )
            )
        ).scalar_one()


async def _set_file(ctx, file_id, *, trashed=None, row_of=None):
    async with ctx.session_maker() as db:
        if trashed is not None:
            (await db.get(LibraryFile, file_id)).deleted_at = datetime.now(timezone.utc) if trashed else None
        if row_of is not None:
            (await db.get(PrintQueueItem, row_of)).library_file_id = file_id
        await db.commit()


class TestJobWithVersions:
    @pytest.fixture
    async def ctx(self):
        """The H2S and H2C database of the cross-model tests."""
        async for ctx in variants.queue_db.__wrapped__():
            yield ctx

    @pytest.mark.asyncio
    async def test_a_trashed_version_on_the_row_does_not_hold_the_job(self, ctx):
        """The issue's case: the row carries the H2S file, which goes to the trash."""
        item_id = await variants._add_variant_item(ctx, [{"model": "H2S"}, {"model": "H2C"}])
        h2s_file = await _version_file(ctx, item_id, "H2S")
        await _set_file(ctx, h2s_file, trashed=True, row_of=item_id)

        await variants._run_check_queue(ctx, PrintScheduler(), variants._finder_for({"H2C": 2}))

        item = await variants._get_item(ctx, item_id)
        assert (item.printer_id, item.target_model, item.waiting_reason) == (2, "H2C", None)
        assert item.library_file_id == await _version_file(ctx, item_id, "H2C")

    @pytest.mark.asyncio
    async def test_every_version_in_the_trash_names_them_all(self, ctx):
        item_id = await variants._add_variant_item(
            ctx, [{"model": "H2S", "trashed": True}, {"model": "H2C", "trashed": True}]
        )
        finder = variants._finder_for({"H2S": 1, "H2C": 2})

        await variants._run_check_queue(ctx, PrintScheduler(), finder)

        finder.assert_not_awaited()
        item = await variants._get_item(ctx, item_id)
        assert item.printer_id is None
        assert item.waiting_reason == (
            f"'{H2S_FILE}', '{H2C_FILE}' are in the library trash — restore one to print this job"
        )

    @pytest.mark.asyncio
    async def test_a_trashed_and_a_deleted_version_ask_for_the_restore(self, ctx):
        item_id = await variants._add_variant_item(ctx, [{"model": "H2S", "trashed": True}, {"model": "H2C"}])
        h2c_file = await _version_file(ctx, item_id, "H2C")
        async with ctx.session_maker() as db:
            # SQLite runs with foreign keys off: the version stays, pointing at nothing.
            await db.execute(delete(LibraryFile).where(LibraryFile.id == h2c_file))
            await db.commit()

        await variants._run_check_queue(ctx, PrintScheduler(), variants._finder_for({"H2S": 1, "H2C": 2}))

        item = await variants._get_item(ctx, item_id)
        assert item.waiting_reason == f"'{H2S_FILE}' is in the library trash — restore it to print this job"

    @pytest.mark.asyncio
    async def test_every_version_deleted_still_says_deleted(self, ctx):
        item_id = await variants._add_variant_item(ctx, [{"model": "H2S"}])
        h2s_file = await _version_file(ctx, item_id, "H2S")
        async with ctx.session_maker() as db:
            await db.execute(delete(LibraryFile).where(LibraryFile.id == h2s_file))
            await db.commit()

        await variants._run_check_queue(ctx, PrintScheduler(), variants._finder_for({"H2S": 1}))

        assert "has been deleted" in (await variants._get_item(ctx, item_id)).waiting_reason


class TestTodo:
    def test_each_trashed_version_is_a_restore_entry(self):
        job = TodoJob(1, "Job", frozenset({1, 2}), None, "h2s", "H2S", False, True, (H2S_FILE, H2C_FILE))

        body = build_todo([job], {1: "A", 2: "B"}, {}, [], {}, [])

        (group,) = body["groups"]
        assert [(e["kind"], e["detail"]) for e in group["entries"]] == [
            (KIND_RESTORE_FILE, H2S_FILE),
            (KIND_RESTORE_FILE, H2C_FILE),
        ]


class TestStagedWait:
    async def _trash_pass(self, ctx, scheduler, item_id):
        await _trash(ctx, item_id)
        await carried._pass(ctx, scheduler, TRAYS, missing=MISSING_RED)
        row = await carried_get(ctx, item_id)
        assert row.waiting_reason == f"{TRASH}; {NEEDS_RED}"
        assert item_id not in scheduler.filament_holds_snapshot()

    @pytest.mark.parametrize("restart", [False, True], ids=["same-run", "after-restart"])
    @pytest.mark.asyncio
    async def test_the_wait_is_back_once_the_file_is_restored(self, queue_db, restart):
        scheduler = PrintScheduler()
        item_id = await carried._staged_unmatched(queue_db, scheduler, TRAYS)
        await self._trash_pass(queue_db, scheduler, item_id)
        if restart:
            scheduler = PrintScheduler()

        await _trash(queue_db, item_id, restore=True)
        await carried._pass(queue_db, scheduler, TRAYS, missing=MISSING_RED)

        assert (await carried_get(queue_db, item_id)).waiting_reason == NEEDS_RED
        assert scheduler.filament_holds_snapshot()[item_id] == [FilamentHold(item_id, 1, "X1C", (RED,))]

    @pytest.mark.asyncio
    async def test_a_second_trash_pass_does_not_stack_the_text(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await carried._staged_unmatched(queue_db, scheduler, TRAYS)
        await self._trash_pass(queue_db, scheduler, item_id)

        await carried._pass(queue_db, scheduler, TRAYS, missing=MISSING_RED)

        assert (await carried_get(queue_db, item_id)).waiting_reason == f"{TRASH}; {NEEDS_RED}"


async def carried_get(ctx, item_id):
    async with ctx.session_maker() as db:
        return await db.get(PrintQueueItem, item_id)
