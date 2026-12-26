"""The To do list names a model job held by the previous-success gate (#4021).

"Only if the previous print succeeded" holds an "Any <model>" job while the
last print failed on every free printer of the model. Only a Resume lets it
start, so the list says so, next to the printers that failed.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import scheduler
from backend.app.services.queue_todo import KIND_LAST_PRINT_FAILED, TodoJob, build_todo
from backend.tests.integration.test_queue_todo_3615 import (  # noqa: F401 - fixtures
    URL,
    _only_entries,
    _quiet_scheduler_state,
    make_item,
)

pytestmark = [pytest.mark.integration]


@pytest.fixture(autouse=True)
def _no_gate_models():
    scheduler._gate_models = {}
    yield
    scheduler._gate_models = {}


async def _failed(db_session, printer_id: int) -> None:
    db_session.add(
        PrintQueueItem(printer_id=printer_id, status="failed", position=0, completed_at=datetime.now(timezone.utc))
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_a_gate_held_model_job_gets_an_entry_with_the_failed_printers(
    async_client, db_session, printer_factory, make_item
):
    failed = await printer_factory(name="X1C-1", model="X1C")
    await printer_factory(name="X1C-2", model="X1C")
    await _failed(db_session, failed.id)
    item = await make_item(None, name="Benchy", target_model="X1C", require_previous_success=True)
    scheduler._gate_models = {item.id: ["X1C"]}

    body = (await async_client.get(URL)).json()

    assert body["count"] == 1
    (group,) = body["groups"]
    assert (group["printer_id"], group["target_model"]) == (None, "X1C")
    (entry,) = group["entries"]
    assert entry["kind"] == "last_print_failed"
    assert entry["model"] == "X1C"
    assert entry["printers"] == [{"id": failed.id, "name": "X1C-1"}]
    assert entry["jobs"] == [{"id": item.id, "name": "Benchy", "can_start": False}]


@pytest.mark.asyncio
async def test_after_resume_the_entry_is_gone(async_client, db_session, printer_factory, make_item):
    failed = await printer_factory(name="X1C-1", model="X1C")
    await _failed(db_session, failed.id)
    item = await make_item(None, target_model="X1C", require_previous_success=True)
    scheduler._gate_models = {item.id: ["X1C"]}

    response = await async_client.post("/api/v1/queue/model/X1C/resume")
    assert response.status_code == 200, response.text

    assert (await async_client.get(URL)).json()["count"] == 0


@pytest.mark.asyncio
async def test_a_job_without_the_setting_gets_none(async_client, db_session, printer_factory, make_item):
    failed = await printer_factory(name="X1C-1", model="X1C")
    await _failed(db_session, failed.id)
    item = await make_item(None, target_model="X1C", require_previous_success=False)
    scheduler._gate_models = {item.id: ["X1C"]}

    assert not [e for e in _only_entries((await async_client.get(URL)).json()) if e["kind"] == "last_print_failed"]


def test_a_failed_printer_the_caller_cannot_see_gives_no_entry():
    job = TodoJob(1, "Benchy", frozenset({1}), None, "x1c", "X1C", False, gate_failed={"X1C": (2,)})

    assert build_todo([job], {1: "X1C-1"}, {}, [], {}, [])["count"] == 0


def test_it_comes_after_the_printer_state_entries():
    job = TodoJob(1, "Benchy", frozenset({1}), None, "x1c", "X1C", True, gate_failed={"X1C": (1,)})

    (group,) = build_todo([job], {1: "X1C-1"}, {}, [], {}, [])["groups"]

    assert [e["kind"] for e in group["entries"]] == [KIND_LAST_PRINT_FAILED, "start_staged"]
