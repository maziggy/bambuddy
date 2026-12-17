"""A job whose library file is in the trash is held up front (#3968).

It cannot start until the file is restored, so it says so instead of
waiting for filament and a plate like any other job and failing at dispatch.
The To do list shows "Restore the file" for it, and nothing else.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import PrintScheduler, _trashed_library_files
from backend.app.services.queue_todo import (
    KIND_RESTORE_FILE,
    FilamentHold,
    TodoFilament,
    TodoJob,
    build_todo,
)
from backend.tests.unit.test_scheduler_model_filament_short_3137 import (
    _add_item,
    _get_item,
    _run,
    queue_db,  # noqa: F401 - fixture
)

TRASH = "'job.gcode.3mf' is in the library trash — restore it to print this job"


async def _trash(ctx, item_id, *, restore=False):
    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
        lib = await db.get(LibraryFile, item.library_file_id)
        lib.deleted_at = None if restore else datetime.now(timezone.utc)
        await db.commit()


class TestScheduler:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "fields",
        [
            {"printer_id": 1, "target_model": None},
            {"printer_id": 1, "target_model": None, "manual_start": True},
            {"printer_id": None},
        ],
        ids=["pinned", "staged", "model"],
    )
    async def test_is_held_with_the_reason_and_asks_for_nothing_else(self, queue_db, fields):
        scheduler = PrintScheduler()
        item_id = await _add_item(queue_db, **fields)
        await _trash(queue_db, item_id)
        launched = MagicMock()

        await _run(queue_db, scheduler, short={1, 2, 3}, launched=launched)

        row = await _get_item(queue_db, item_id)
        assert row.waiting_reason == TRASH
        assert (row.status, row.printer_id) == ("pending", fields["printer_id"])
        launched.assert_not_called()
        assert item_id not in scheduler.filament_holds_snapshot()

    @pytest.mark.asyncio
    async def test_restoring_the_file_lets_it_start(self, queue_db):
        scheduler = PrintScheduler()
        item_id = await _add_item(queue_db, printer_id=1, target_model=None)
        await _trash(queue_db, item_id)
        await _run(queue_db, scheduler, short=set(), launched=MagicMock())

        await _trash(queue_db, item_id, restore=True)
        launched = MagicMock()
        await _run(queue_db, scheduler, short=set(), launched=launched)

        launched.assert_called()
        assert (await _get_item(queue_db, item_id)).waiting_reason != TRASH


class TestTrashedLibraryFile:
    def test_names_a_trashed_file_only(self):
        trashed = MagicMock(
            variants=[], library_file=MagicMock(filename="a.3mf", deleted_at=datetime.now(timezone.utc))
        )
        present = MagicMock(variants=[], library_file=MagicMock(filename="a.3mf", deleted_at=None))
        archive_job = MagicMock(variants=[], library_file=None)

        assert [_trashed_library_files(i) for i in (trashed, present, archive_job)] == [("a.3mf",), (), ()]


def _job(job_id, pinned=1, *, manual_start=False, trashed=None):
    ids = frozenset({1, 2}) if pinned is None else frozenset({pinned})
    model = "x1c" if pinned is None else None
    files = (trashed,) if trashed else ()
    return TodoJob(job_id, f"Job {job_id}", ids, pinned, model, model and "X1C", manual_start, True, files)


class TestTodo:
    def test_a_trashed_job_asks_only_for_the_restore(self):
        red = TodoFilament("PLA", "#FF0000", "Red")
        body = build_todo(
            [_job(1, manual_start=True, trashed="a.3mf")],
            {1: "A", 2: "B"},
            {1: [FilamentHold(1, 1, None, (red,))]},
            plate_clear_ids=[1],
            interlock={1: "Door"},
            power_failed_ids=[1],
            plate_changer_empty={1: 5},
        )

        (group,) = body["groups"]
        assert [(e["kind"], e["detail"], [j["id"] for j in e["jobs"]]) for e in group["entries"]] == [
            (KIND_RESTORE_FILE, "a.3mf", [1])
        ]
        assert body["count"] == 1

    def test_the_other_jobs_on_its_printer_keep_their_entries(self):
        body = build_todo(
            [_job(1, trashed="a.3mf"), _job(2)],
            {1: "A"},
            {},
            plate_clear_ids=[1],
            interlock={},
            power_failed_ids=[],
        )

        entries = body["groups"][0]["entries"]
        assert [(e["kind"], [j["id"] for j in e["jobs"]]) for e in entries] == [
            ("plate_clear", [2]),
            (KIND_RESTORE_FILE, [1]),
        ]

    def test_a_model_job_is_listed_under_its_model(self):
        body = build_todo([_job(1, None, trashed="a.3mf")], {1: "A", 2: "B"}, {}, [], {}, [])

        (group,) = body["groups"]
        assert (group["printer_id"], group["target_model"]) == (None, "X1C")
        assert group["entries"][0]["kind"] == KIND_RESTORE_FILE

    def test_a_job_on_a_printer_the_caller_cannot_see_is_left_out(self):
        assert build_todo([_job(1, 3, trashed="a.3mf")], {1: "A"}, {}, [], {}, []) == {"count": 0, "groups": []}

    def test_two_jobs_of_one_file_share_the_entry(self):
        body = build_todo([_job(1, trashed="a.3mf"), _job(2, trashed="a.3mf")], {1: "A"}, {}, [], {}, [])

        (entry,) = body["groups"][0]["entries"]
        assert [j["id"] for j in entry["jobs"]] == [1, 2]

    def test_two_files_are_two_entries(self):
        body = build_todo([_job(1, trashed="a.3mf"), _job(2, trashed="b.3mf")], {1: "A"}, {}, [], {}, [])

        entries = body["groups"][0]["entries"]
        assert [(e["detail"], [j["id"] for j in e["jobs"]]) for e in entries] == [("a.3mf", [1]), ("b.3mf", [2])]
