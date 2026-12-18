"""One queue job for several printer models of a G-code family (#2590).

A farm with X1C and P1S printers slices once for the X1C and wants the job on
whichever printer of either model frees up first. The job keeps its target
model and gets a list of more models, which the queue routes accept only from
the target's G-code family, and the printer queue lists the job for each.
"""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.print_queue import PrintQueueItem


async def _queue(async_client: AsyncClient, archive_id: int, **body):
    return await async_client.post("/api/v1/queue/", json={"archive_id": archive_id, **body})


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_job_may_also_go_to_a_family_model(async_client: AsyncClient, printer_factory, archive_factory):
    first = await printer_factory(model="X1C")
    await printer_factory(model="P1S")
    archive = await archive_factory(first.id, sliced_for_model="X1C")

    response = await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["p1s"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["target_model"] == "X1C"
    # Stored in the printers' spelling, as the target model is
    assert body["extra_target_models"] == ["P1S"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_model_outside_the_family_is_refused(async_client: AsyncClient, printer_factory, archive_factory):
    first = await printer_factory(model="X1C")
    await printer_factory(model="H2D")
    archive = await archive_factory(first.id, sliced_for_model="X1C")

    response = await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["H2D"])

    assert response.status_code == 400
    assert "H2D" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_unknown_slice_metadata_does_not_widen_the_family(
    async_client: AsyncClient, printer_factory, archive_factory
):
    """A file that does not say its model passes the target check for anything;
    the more models are then held to the target model's family."""
    first = await printer_factory(model="X1C")
    await printer_factory(model="H2D")
    archive = await archive_factory(first.id)  # no sliced_for_model

    response = await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["H2D"])

    assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_model_without_printers_is_refused(async_client: AsyncClient, printer_factory, archive_factory):
    first = await printer_factory(model="X1C")
    archive = await archive_factory(first.id, sliced_for_model="X1C")

    response = await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["P1S"])

    assert response.status_code == 400
    assert "No active printers for model: P1S" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_more_models_need_a_target_model(async_client: AsyncClient, printer_factory, archive_factory):
    first = await printer_factory(model="P1S")
    archive = await archive_factory(first.id, sliced_for_model="X1C")

    response = await _queue(async_client, archive.id, extra_target_models=["P1S"])

    assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_target_model_itself_is_not_stored_twice(async_client: AsyncClient, printer_factory, archive_factory):
    first = await printer_factory(model="X1C")
    archive = await archive_factory(first.id, sliced_for_model="X1C")

    response = await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["X1C", "x1c"])

    assert response.status_code == 200, response.text
    assert response.json()["extra_target_models"] == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_printer_of_the_extra_model_lists_the_job(async_client: AsyncClient, printer_factory, archive_factory):
    first = await printer_factory(model="X1C")
    p1s = await printer_factory(model="P1S")
    p1p = await printer_factory(model="P1P")
    archive = await archive_factory(first.id, sliced_for_model="X1C")
    item_id = (await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["P1S"])).json()["id"]

    on_p1s = await async_client.get(f"/api/v1/queue/?printer_id={p1s.id}")
    on_p1p = await async_client.get(f"/api/v1/queue/?printer_id={p1p.id}")

    assert item_id in [i["id"] for i in on_p1s.json()]
    assert item_id not in [i["id"] for i in on_p1p.json()]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_editing_sets_and_clears_the_more_models(
    async_client: AsyncClient, printer_factory, archive_factory, db_session
):
    first = await printer_factory(model="X1C")
    await printer_factory(model="P1S")
    await printer_factory(model="P1P")
    archive = await archive_factory(first.id, sliced_for_model="X1C")
    item_id = (await _queue(async_client, archive.id, target_model="X1C")).json()["id"]

    set_response = await async_client.patch(
        f"/api/v1/queue/{item_id}", json={"target_model": "X1C", "extra_target_models": ["P1S", "P1P"]}
    )
    assert set_response.status_code == 200, set_response.text
    assert set_response.json()["extra_target_models"] == ["P1S", "P1P"]

    refused = await async_client.patch(f"/api/v1/queue/{item_id}", json={"extra_target_models": ["H2D"]})
    assert refused.status_code == 400

    cleared = await async_client.patch(f"/api/v1/queue/{item_id}", json={"extra_target_models": []})
    assert cleared.status_code == 200
    assert cleared.json()["extra_target_models"] == []
    row = (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
    await db_session.refresh(row)
    assert row.extra_target_models is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_new_target_drops_the_old_more_models(
    async_client: AsyncClient, printer_factory, archive_factory, db_session
):
    """The more models were picked for the old target's family."""
    first = await printer_factory(model="X1C")
    await printer_factory(model="P1S")
    archive = await archive_factory(first.id, sliced_for_model="X1C")
    item_id = (await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["P1S"])).json()["id"]

    response = await async_client.patch(f"/api/v1/queue/{item_id}", json={"target_model": "P1S"})

    assert response.status_code == 200, response.text
    assert response.json()["target_model"] == "P1S"
    assert response.json()["extra_target_models"] == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_moving_the_job_to_a_printer_drops_the_more_models(
    async_client: AsyncClient, printer_factory, archive_factory
):
    printer = first = await printer_factory(model="X1C")
    first = await printer_factory(model="P1S")
    archive = await archive_factory(first.id, sliced_for_model="X1C")
    item_id = (await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["P1S"])).json()["id"]

    response = await async_client.patch(
        f"/api/v1/queue/{item_id}", json={"printer_id": printer.id, "target_model": None}
    )

    assert response.status_code == 200, response.text
    assert response.json()["extra_target_models"] == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_copy_keeps_the_more_models(async_client: AsyncClient, printer_factory, archive_factory, db_session):
    first = await printer_factory(model="X1C")
    await printer_factory(model="P1S")
    archive = await archive_factory(first.id, sliced_for_model="X1C")
    item_id = (await _queue(async_client, archive.id, target_model="X1C", extra_target_models=["P1S"])).json()["id"]

    response = await async_client.post("/api/v1/queue/duplicate", json={"item_ids": [item_id]})

    assert response.status_code == 200, response.text
    copies = (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id != item_id))).scalars().all()
    assert [json.loads(c.extra_target_models) for c in copies] == [["P1S"]]
