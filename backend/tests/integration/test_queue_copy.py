"""A new queue copy carries print settings without reviving an earlier run."""

from datetime import datetime

import pytest
from sqlalchemy import select

from backend.app.core.permissions import Permission
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.tests.integration.test_media_tokens import _admin_token, _make_user

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.mark.parametrize("original_status", ["pending", "printing"])
async def test_copy_active_item_preserves_configuration_and_resets_runtime(
    async_client, db_session, printer_factory, archive_factory, original_status
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    original = PrintQueueItem(
        printer_id=printer.id,
        archive_id=archive.id,
        label="AUF-631",
        status=original_status,
        position=11,
        scheduled_time=datetime(2026, 12, 12, 10),
        ams_mapping="[3]",
        skip_filament_check=True,
        timelapse=True,
        dispatch_attempts=3,
        dispatching_at=datetime(2026, 12, 12, 10),
    )
    db_session.add(original)
    await db_session.commit()
    item_id, archive_id, printer_id = original.id, archive.id, printer.id

    response = await async_client.post(f"/api/v1/queue/{item_id}/duplicate")
    assert response.status_code == 201
    await db_session.rollback()
    copy = await db_session.get(PrintQueueItem, response.json()["id"])
    assert copy is not None and copy.id != item_id
    assert copy.label == "AUF-631"
    assert (copy.archive_id, copy.printer_id, copy.ams_mapping, copy.timelapse) == (archive_id, printer_id, "[3]", True)
    assert (copy.status, copy.dispatch_attempts, copy.dispatching_at, copy.scheduled_time) == ("pending", 0, None, None)
    assert copy.skip_filament_check is False
    result = await db_session.scalar(select(PrintQueueItem.status).where(PrintQueueItem.id == item_id))
    assert result == original_status


async def test_copy_checks_archive_rights_even_for_visible_queue_item(
    async_client,
    db_session,
    printer_factory,
    archive_factory,
):
    admin_jwt = await _admin_token(async_client, "queue-copy")
    jwt, owner_id = await _make_user(
        async_client,
        admin_jwt,
        username="queue-copy-user",
        permissions=[Permission.QUEUE_CREATE.value, Permission.QUEUE_READ_OWN.value],
    )
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    original = PrintQueueItem(printer_id=printer.id, archive_id=archive.id, status="pending", created_by_id=owner_id)
    db_session.add(original)
    await db_session.commit()

    response = await async_client.post(
        f"/api/v1/queue/{original.id}/duplicate", headers={"Authorization": f"Bearer {jwt}"}
    )
    assert response.status_code == 404
    assert len((await db_session.scalars(select(PrintQueueItem.id))).all()) == 1


async def test_copy_printing_model_job_reopens_its_original_candidates(
    async_client,
    db_session,
    printer_factory,
    archive_factory,
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    models = ("P2S", "X2D")
    files = [
        LibraryFile(filename=f"{model}.3mf", file_path=f"fixtures/{model}.3mf", file_type="3mf", file_size=20)
        for model in models
    ]
    db_session.add_all(files)
    await db_session.flush()
    candidates = [file.id for file in files]
    original = PrintQueueItem(
        printer_id=printer.id,
        target_model="X2D",
        status="printing",
        archive_id=archive.id,
        library_file_id=candidates[1],
        plate_id=2,
        ams_mapping="[2]",
        nozzle_mapping="[1]",
    )
    db_session.add(original)
    await db_session.flush()
    db_session.add_all(
        [
            PrintQueueVariant(
                queue_item_id=original.id,
                library_file_id=file_id,
                target_model=model,
                position=position,
                ams_mapping=f"[{position}]",
                print_time_seconds=600,
            )
            for position, (file_id, model) in enumerate(zip(candidates, models, strict=True))
        ]
    )
    await db_session.commit()
    response = await async_client.post(f"/api/v1/queue/{original.id}/duplicate")
    assert response.status_code == 201
    await db_session.rollback()
    copy_id = response.json()["id"]
    copy = await db_session.get(PrintQueueItem, copy_id)
    assert copy is not None
    assert (copy.printer_id, copy.archive_id, copy.library_file_id, copy.target_model) == (None, None, None, "P2S")
    assert (copy.ams_mapping, copy.nozzle_mapping, copy.plate_id) == (None, None, None)
    variants = (
        await db_session.scalars(
            select(PrintQueueVariant)
            .where(PrintQueueVariant.queue_item_id == copy_id)
            .order_by(PrintQueueVariant.position)
        )
    ).all()
    assert [(row.library_file_id, row.target_model, row.ams_mapping) for row in variants] == [
        (candidates[0], "P2S", "[0]"),
        (candidates[1], "X2D", "[1]"),
    ]


async def test_completed_and_transient_source_jobs_are_not_duplicated(async_client, db_session):
    items = [
        PrintQueueItem(status="completed"),
        PrintQueueItem(status="pending", cleanup_library_after_dispatch=True),
    ]
    db_session.add_all(items)
    await db_session.commit()
    for item in items:
        assert (await async_client.post(f"/api/v1/queue/{item.id}/duplicate")).status_code == 409
    assert len((await db_session.scalars(select(PrintQueueItem.id))).all()) == 2
