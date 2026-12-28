"""A file sliced for another printer model is refused on every entry point, not just two.

`POST /print-queue/` and `PATCH /print-queue/{id}` have checked the slice
declaration for a while. The webhook and a bulk move wrote `printer_id` straight
into the row, and the scheduler then dispatched it: an A1 slice on a P1S drives
the toolhead into the frame (#629).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.core.auth import generate_api_key
from backend.app.models.api_key import APIKey
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.queue_model_compat import sliced_model_conflict, source_sliced_for_model

pytestmark = pytest.mark.integration


async def _queue_item(db_session, printer_id: int, archive_id: int, **extra) -> int:
    item = PrintQueueItem(printer_id=printer_id, archive_id=archive_id, status="pending", position=1, **extra)
    db_session.add(item)
    await db_session.commit()
    return item.id


async def _queue_key(db_session) -> str:
    key, hashed, prefix = generate_api_key()
    db_session.add(APIKey(name="Slice guard", key_hash=hashed, key_prefix=prefix, can_queue=True))
    await db_session.commit()
    return key


@pytest.mark.asyncio
async def test_a_webhook_refuses_a_file_sliced_for_another_model(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    p1s = await printer_factory(name="P1S", model="P1S")
    archive = await archive_factory(p1s.id, sliced_for_model="A1", with_run=False)
    key = await _queue_key(db_session)

    response = await async_client.post(
        "/api/v1/webhook/queue/add",
        json={"archive_id": archive.id, "printer_id": p1s.id},
        headers={"X-API-Key": key},
    )

    assert response.status_code == 400, response.text
    assert "A1" in response.json()["detail"] and "P1S" in response.json()["detail"]
    assert list(await db_session.scalars(select(PrintQueueItem))) == []


@pytest.mark.asyncio
async def test_a_webhook_accepts_a_file_sliced_for_the_same_model(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    p1s = await printer_factory(name="P1S", model="P1S")
    archive = await archive_factory(p1s.id, sliced_for_model="X1C", with_run=False)
    key = await _queue_key(db_session)

    response = await async_client.post(
        "/api/v1/webhook/queue/add",
        json={"archive_id": archive.id, "printer_id": p1s.id},
        headers={"X-API-Key": key},
    )

    # X1C and P1S are the proven CoreXY single-nozzle family.
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_a_webhook_keeps_accepting_a_file_without_a_slice_declaration(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    p1s = await printer_factory(name="P1S", model="P1S")
    archive = await archive_factory(p1s.id, sliced_for_model=None, with_run=False)
    key = await _queue_key(db_session)

    response = await async_client.post(
        "/api/v1/webhook/queue/add",
        json={"archive_id": archive.id, "printer_id": p1s.id},
        headers={"X-API-Key": key},
    )

    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_a_bulk_move_skips_a_row_sliced_for_another_model_and_reports_it(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    p1s = await printer_factory(name="P1S", model="P1S")
    a1 = await printer_factory(name="A1", model="A1")
    # The bulk move below names the A1, so the X1C slice is the blocked one and
    # the A1 slice is the one that has to survive the move.
    x1c_archive = await archive_factory(p1s.id, sliced_for_model="X1C", with_run=False)
    fits = await archive_factory(p1s.id, sliced_for_model="A1", with_run=False)
    # Read the ids out before the session expires: after ``expire_all()`` any
    # attribute access on these rows would have to hit the database from a
    # non-greenlet context.
    p1s_id, a1_id = p1s.id, a1.id
    blocked = await _queue_item(db_session, p1s_id, x1c_archive.id)
    compatible = await _queue_item(db_session, p1s_id, fits.id)

    response = await async_client.patch(
        "/api/v1/queue/bulk", json={"item_ids": [blocked, compatible], "printer_id": a1_id}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["updated_count"], body["skipped_count"], body["incompatible_count"]) == (1, 1, 1)
    assert "another printer model" in body["message"]
    db_session.expire_all()
    assert (await db_session.get(PrintQueueItem, blocked)).printer_id == p1s_id
    assert (await db_session.get(PrintQueueItem, compatible)).printer_id == a1_id


@pytest.mark.asyncio
async def test_a_bulk_move_reports_no_mismatch_when_every_row_fits(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    p1s = await printer_factory(name="P1S", model="P1S")
    x1c = await printer_factory(name="X1C", model="X1C")
    archive = await archive_factory(p1s.id, sliced_for_model="P1S", with_run=False)
    p1s_id, x1c_id = p1s.id, x1c.id
    item_id = await _queue_item(db_session, p1s_id, archive.id)

    response = await async_client.patch("/api/v1/queue/bulk", json={"item_ids": [item_id], "printer_id": x1c_id})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["updated_count"], body["incompatible_count"]) == (1, 0)
    db_session.expire_all()
    assert (await db_session.get(PrintQueueItem, item_id)).printer_id == x1c_id


def test_a_missing_declaration_or_printer_never_refuses():
    """Only a proven contradiction refuses; unknown is not a conflict."""
    assert sliced_model_conflict(None, None, "P1S") is None
    assert sliced_model_conflict(None, None, None) is None


def test_the_refusal_names_both_models():
    class _Archive:
        sliced_for_model = "A1"

    reason = sliced_model_conflict(_Archive(), None, "P1S")

    assert reason is not None
    assert "A1" in reason and "P1S" in reason


def test_a_library_file_declaration_is_read_from_its_metadata():
    class _File:
        file_metadata = {"sliced_for_model": "A1"}

    assert source_sliced_for_model(None, _File()) == "A1"
    assert sliced_model_conflict(None, _File(), "A1") is None
    assert sliced_model_conflict(None, _File(), "P1S") is not None


def test_a_reused_dispatch_archive_never_hides_the_library_declaration():
    """A library job reuses an identical archive, and that copy may say nothing."""

    class _Archive:
        sliced_for_model = None

    class _File:
        file_metadata = {"sliced_for_model": "A1"}

    assert source_sliced_for_model(_Archive(), _File()) == "A1"
    assert sliced_model_conflict(_Archive(), _File(), "P1S") is not None
    assert sliced_model_conflict(_Archive(), _File(), "A1") is None


def test_the_archive_declaration_wins_over_the_library_metadata():
    class _Archive:
        sliced_for_model = "P1S"

    class _File:
        file_metadata = {"sliced_for_model": "A1"}

    assert source_sliced_for_model(_Archive(), _File()) == "P1S"
