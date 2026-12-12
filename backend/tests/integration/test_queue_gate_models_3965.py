"""The queue tells the page which models' failed printers hold a model job (#3965)."""

from __future__ import annotations

import pytest

from backend.app.services.print_scheduler import scheduler
from backend.tests.integration.test_queue_todo_3615 import make_item  # noqa: F401 - fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture(autouse=True)
def _clean():
    scheduler._gate_models = {}
    yield
    scheduler._gate_models = {}


async def _row(async_client, item_id):
    rows = (await async_client.get("/api/v1/queue/")).json()
    return next(r for r in rows if r["id"] == item_id)


async def test_a_waiting_model_job_carries_the_models(async_client, printer_factory, make_item):
    await printer_factory(model="X1C")
    item = await make_item(None, target_model="P1S")
    scheduler._gate_models = {item.id: ["X1C"]}

    assert (await _row(async_client, item.id))["gate_failed_models"] == ["X1C"]


async def test_a_job_on_a_printer_carries_none(async_client, printer_factory, make_item):
    printer = await printer_factory(model="X1C")
    item = await make_item(printer.id)
    scheduler._gate_models = {item.id: ["X1C"]}

    assert (await _row(async_client, item.id))["gate_failed_models"] == []


async def test_a_job_that_is_no_longer_pending_carries_none(async_client, printer_factory, make_item):
    await printer_factory(model="X1C")
    item = await make_item(None, target_model="X1C", status="printing")
    scheduler._gate_models = {item.id: ["X1C"]}

    assert (await _row(async_client, item.id))["gate_failed_models"] == []
