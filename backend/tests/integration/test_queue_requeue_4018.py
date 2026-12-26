"""Re-queue a job from History with the settings it was queued with (#4018).

Re-queue is POST /queue/duplicate on a finished job: the copy keeps the
filament overrides, target and options, and a run of an order that still owes
its plate counts as that run rather than as an extra job.
"""

from __future__ import annotations

import pytest

from backend.app.models.print_batch import PrintBatch
from backend.tests.integration.test_queue_duplicate_3441 import _duplicate, _item, _load

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

HISTORY = ["completed", "failed", "cancelled", "skipped"]


async def _order(async_client, archive_id: int, quantity: int) -> int:
    response = await async_client.post(
        "/api/v1/queue/batches",
        json={"name": "Order", "archive_id": archive_id, "plates": [{"plate_id": 1, "quantity_target": quantity}]},
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["id"]


@pytest.mark.parametrize("status", HISTORY)
async def test_a_requeued_job_keeps_its_settings(async_client, db_session, printer_factory, archive_factory, status):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    overrides = '[{"slot_id": 1, "type": "PLA", "color": "#C0392B"}]'
    original = await _item(
        db_session,
        printer_id=printer.id,
        archive_id=archive.id,
        plate_id=2,
        filament_overrides=overrides,
        require_previous_success=True,
        manual_start=True,
        timelapse=True,
        status=status,
        error_message="Upload refused",
    )

    body = await _duplicate(async_client, [original.id])

    (copy_id,) = body["created_ids"]
    copy = await _load(copy_id)
    assert (copy.status, copy.printer_id, copy.archive_id, copy.plate_id) == ("pending", printer.id, archive.id, 2)
    assert copy.filament_overrides == overrides
    assert (copy.require_previous_success, copy.manual_start, copy.timelapse) == (True, True, True)
    assert copy.error_message is None


async def test_a_requeued_any_model_job_waits_for_any_printer(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory(model="X1C")
    archive = await archive_factory(printer.id)
    original = await _item(
        db_session, printer_id=printer.id, target_model="X1C", archive_id=archive.id, status="failed"
    )

    (copy_id,) = (await _duplicate(async_client, [original.id]))["created_ids"]

    assert ((await _load(copy_id)).printer_id, (await _load(copy_id)).target_model) == (None, "X1C")


async def test_a_requeued_failed_run_is_one_of_the_orders_runs(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    order = await _order(async_client, archive.id, quantity=2)
    await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, plate_id=1, batch_id=order, status="completed"
    )
    first = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, plate_id=1, batch_id=order, status="failed"
    )
    second = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, plate_id=1, batch_id=order, status="cancelled"
    )

    # The order owes one run: the first copy is it, the second is an extra job.
    created = (await _duplicate(async_client, [first.id, second.id]))["created_ids"]

    assert [(await _load(i)).batch_id for i in created] == [order, None]


async def test_a_requeued_run_of_a_finished_order_is_an_extra_job(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    order = await _order(async_client, archive.id, quantity=1)
    done = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, plate_id=1, batch_id=order, status="completed"
    )

    (copy_id,) = (await _duplicate(async_client, [done.id]))["created_ids"]

    assert (await _load(copy_id)).batch_id is None


async def test_a_requeued_run_of_a_cancelled_order_is_an_extra_job(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    order = await _order(async_client, archive.id, quantity=3)
    failed = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, plate_id=1, batch_id=order, status="failed"
    )
    batch = await db_session.get(PrintBatch, order)
    batch.status = "cancelled"
    await db_session.commit()

    (copy_id,) = (await _duplicate(async_client, [failed.id]))["created_ids"]

    assert (await _load(copy_id)).batch_id is None


async def test_a_pending_run_copy_stays_an_extra_job(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    order = await _order(async_client, archive.id, quantity=5)
    queued = await _item(db_session, printer_id=printer.id, archive_id=archive.id, plate_id=1, batch_id=order)
    failed = await _item(
        db_session, printer_id=printer.id, archive_id=archive.id, plate_id=1, batch_id=order, status="failed"
    )

    created = (await _duplicate(async_client, [queued.id, failed.id]))["created_ids"]

    # Duplicate of a queued run is not one of the order's runs (#3441), even
    # when the order owes more; the re-queued failed run is.
    assert [(await _load(i)).batch_id for i in created] == [None, order]
