"""The user's own label on a queue job, such as an order number (#3847).

Set when queueing, edited alone or in bulk, kept on every copy of the job,
filtered on in the history, and written to the run's note when the job prints
so History finds the print by it afterwards.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select

from backend.app.models.print_log import PrintLogEntry
from backend.app.models.print_queue import PrintQueueItem

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

QUEUE = "/api/v1/queue"


async def _queued(async_client, printer, archive, **extra) -> dict:
    response = await async_client.post(f"{QUEUE}/", json={"printer_id": printer.id, "archive_id": archive.id, **extra})
    assert response.status_code == 200, response.text
    return response.json()


async def _item(db_session, **fields) -> PrintQueueItem:
    item = PrintQueueItem(**{"status": "pending", "position": 1, **fields})
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


async def test_a_job_is_queued_with_its_label(async_client, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)

    body = await _queued(async_client, printer, archive, label="  Order #7652 ")

    assert body["label"] == "Order #7652"
    listed = (await async_client.get(f"{QUEUE}/")).json()
    assert [i["label"] for i in listed if i["id"] == body["id"]] == ["Order #7652"]


async def test_a_blank_label_is_none_and_a_long_one_is_refused(async_client, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)

    assert (await _queued(async_client, printer, archive, label="   "))["label"] is None
    response = await async_client.post(
        f"{QUEUE}/", json={"printer_id": printer.id, "archive_id": archive.id, "label": "x" * 101}
    )
    assert response.status_code == 422


async def test_edit_sets_and_clears_the_label(async_client, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    item_id = (await _queued(async_client, printer, archive))["id"]

    response = await async_client.patch(f"{QUEUE}/{item_id}", json={"label": "Order 1"})
    assert response.status_code == 200, response.text
    assert response.json()["label"] == "Order 1"

    response = await async_client.patch(f"{QUEUE}/{item_id}", json={"label": None})
    assert response.json()["label"] is None


async def test_bulk_edit_sets_and_clears_the_label(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    ids = [(await _queued(async_client, printer, archive))["id"] for _ in range(2)]

    response = await async_client.patch(f"{QUEUE}/bulk", json={"item_ids": ids, "label": "Order 9"})
    assert response.status_code == 200, response.text
    db_session.expire_all()
    rows = (await db_session.scalars(select(PrintQueueItem).where(PrintQueueItem.id.in_(ids)))).all()
    assert {r.label for r in rows} == {"Order 9"}

    await async_client.patch(f"{QUEUE}/bulk", json={"item_ids": ids, "label": None})
    db_session.expire_all()
    rows = (await db_session.scalars(select(PrintQueueItem).where(PrintQueueItem.id.in_(ids)))).all()
    assert {r.label for r in rows} == {None}


async def test_a_duplicate_keeps_the_label(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    original = await _item(db_session, printer_id=printer.id, archive_id=archive.id, label="Order 7")

    response = await async_client.post(f"{QUEUE}/duplicate", json={"item_ids": [original.id]})
    assert response.status_code == 200, response.text
    (copy_id,) = response.json()["created_ids"]

    db_session.expire_all()
    assert (await db_session.get(PrintQueueItem, copy_id)).label == "Order 7"


async def test_history_filters_and_clears_by_part_of_the_label(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    mine = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, status="completed", label="Order #7652"
    )
    other = await _item(db_session, printer_id=printer.id, archive_id=archive.id, status="completed", label="Order #11")
    unlabelled = await _item(db_session, printer_id=printer.id, archive_id=archive.id, status="completed")
    # A wildcard in the filter is a character, not a pattern.
    assert (await async_client.get(f"{QUEUE}/history", params={"label": "%"})).json()["items"] == []

    page = (await async_client.get(f"{QUEUE}/history", params={"label": "7652"})).json()
    assert [row["id"] for row in page["items"]] == [mine.id]

    ids = {"mine": mine.id, "other": other.id, "unlabelled": unlabelled.id}
    response = await async_client.post(f"{QUEUE}/history/clear", params={"label": "order #7652"})
    assert response.json()["cleared"] == 1
    db_session.expire_all()
    assert await db_session.get(PrintQueueItem, ids["mine"]) is None
    assert await db_session.get(PrintQueueItem, ids["other"]) is not None
    assert await db_session.get(PrintQueueItem, ids["unlabelled"]) is not None


async def test_the_run_takes_the_label_as_its_note_and_history_finds_it(
    async_client, db_session, printer_factory, archive_factory
):
    from backend.app.services.print_log import open_run

    printer = await printer_factory()
    archive = await archive_factory(printer.id, with_run=False, print_name="Benchy")
    archive.started_at = datetime(2026, 12, 3, 9)
    await _item(db_session, printer_id=printer.id, archive_id=archive.id, status="printing", label="Order #7652")

    run = await open_run(db_session, archive, printer_id=printer.id)
    assert run is not None and run.notes == "Order #7652"
    run.status = "completed"
    await db_session.commit()

    found = (await async_client.get("/api/v1/print-log/", params={"search": "7652"})).json()
    assert [row["id"] for row in found["items"]] == [run.id]


async def test_a_run_written_at_its_end_takes_the_label(db_session, printer_factory, archive_factory):
    from backend.app.services.print_log import write_log_entry

    printer = await printer_factory()
    archive = await archive_factory(printer.id, with_run=False)
    item = await _item(db_session, printer_id=printer.id, archive_id=archive.id, status="printing", label="Order 3")

    await write_log_entry(
        db_session,
        archive_id=archive.id,
        queue_item_id=item.id,
        print_name="Benchy",
        printer_id=printer.id,
        status="completed",
        started_at=datetime(2026, 12, 3, 9),
        completed_at=datetime(2026, 12, 3, 10),
    )
    await db_session.commit()

    (entry,) = (await db_session.scalars(select(PrintLogEntry).where(PrintLogEntry.archive_id == archive.id))).all()
    assert entry.notes == "Order 3"
