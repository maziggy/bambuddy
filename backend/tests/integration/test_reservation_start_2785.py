"""Starting a job by hand overrides a printer reservation, after a confirm (#2785).

POST /queue/{id}/start answers 409 ``code=reserved`` with the reason while the
job respects reservations and one is in the way; ``override_reservation=true``
starts it and turns the job's "Respect reservations" off.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer_reservation import ALL_DAYS_MASK, PrinterReservation
from backend.app.services.print_scheduler import scheduler
from backend.app.services.printer_reservations import RESERVATION_HOLD_PREFIX

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture(autouse=True)
def no_filament_checks():
    with (
        patch("backend.app.api.routes.print_queue.compute_deficit_for_queue_item", AsyncMock(return_value=[])),
        patch.object(scheduler, "missing_filament_for_start", AsyncMock(return_value=None)),
    ):
        yield


async def _job(db_session, **fields) -> PrintQueueItem:
    item = PrintQueueItem(**{"status": "pending", "position": 1, "manual_start": True, **fields})
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


async def _reserve(db_session, printer_id: int) -> None:
    db_session.add(
        PrinterReservation(label="Project X", printer_ids=[printer_id], days_mask=ALL_DAYS_MASK, all_day=True)
    )
    await db_session.commit()


async def test_start_on_a_reserved_printer_asks_first(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory(name="H2D")
    archive = await archive_factory(printer.id)
    await _reserve(db_session, printer.id)
    item = await _job(db_session, printer_id=printer.id, archive_id=archive.id)

    resp = await async_client.post(f"/api/v1/queue/{item.id}/start")
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "reserved"
    assert "H2D (Project X)" in detail["reason"]

    resp = await async_client.post(f"/api/v1/queue/{item.id}/start?override_reservation=true")
    assert resp.status_code == 200, resp.text
    await db_session.refresh(item)
    assert item.manual_start is False
    assert item.respect_reservations is False


async def test_a_job_that_ignores_reservations_starts_straight_away(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    await _reserve(db_session, printer.id)
    item = await _job(db_session, printer_id=printer.id, archive_id=archive.id, respect_reservations=False)

    resp = await async_client.post(f"/api/v1/queue/{item.id}/start")
    assert resp.status_code == 200, resp.text


async def test_a_free_printer_starts_straight_away(async_client, db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    item = await _job(db_session, printer_id=printer.id, archive_id=archive.id)

    resp = await async_client.post(f"/api/v1/queue/{item.id}/start")
    assert resp.status_code == 200, resp.text
    # Nothing was in the way, so nothing was overridden.
    await db_session.refresh(item)
    assert item.respect_reservations is True


async def test_starting_a_model_job_does_not_drop_reservations(
    async_client, db_session, printer_factory, archive_factory
):
    # No printer yet and no hold: Start releases it, and the scheduler must
    # still keep it off a reserved printer of the model.
    printer = await printer_factory(model="X1C")
    archive = await archive_factory(printer.id)
    await _reserve(db_session, printer.id)
    item = await _job(db_session, printer_id=None, target_model="X1C", archive_id=archive.id)

    resp = await async_client.post(f"/api/v1/queue/{item.id}/start")
    assert resp.status_code == 200, resp.text
    await db_session.refresh(item)
    assert item.manual_start is False
    assert item.respect_reservations is True


async def test_a_model_job_held_by_a_reservation_asks_with_the_hold_reason(
    async_client, db_session, printer_factory, archive_factory
):
    printer = await printer_factory(model="X1C")
    archive = await archive_factory(printer.id)
    reason = f"{RESERVATION_HOLD_PREFIX}X1C (Project X) until Tue 05:00 — start it by hand to override"
    item = await _job(db_session, printer_id=None, target_model="X1C", archive_id=archive.id, waiting_reason=reason)

    resp = await async_client.post(f"/api/v1/queue/{item.id}/start")
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {"code": "reserved", "reason": reason}
