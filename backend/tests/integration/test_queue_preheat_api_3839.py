"""The queue preheat stage over the API (#3839).

Start now ends a job's preheat; the printer status, the kiosk Cam Wall feed
and the queue items carry the stage and the note the card, the queue row and
the tiles read.
"""

import json

import pytest
from httpx import AsyncClient

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import scheduler
from backend.app.services.printer_manager import printer_manager

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

STAGE = {
    "queue_item_id": 1,
    "created_by_id": None,
    "job_name": "window-vent plate 14",
    "stage": "soak",
    "bed_target": 90,
    "chamber_target": 45,
    "chamber_measured": True,
    "started_at": "2026-12-02T12:11:41+00:00",
    "wait_ends_at": "2026-12-02T12:26:41+00:00",
    "soak_seconds": 300,
    "soak_ends_at": "2026-12-02T12:21:41+00:00",
    "timed_out": False,
    "bed_reached": None,
    "chamber_reached": None,
}


@pytest.fixture
def heating():
    """Printer stages set by a test, cleared afterwards."""
    set_for: list[int] = []

    def put(printer_id: int, info: dict):
        printer_manager._queue_preheat[printer_id] = info
        set_for.append(printer_id)

    yield put
    for pid in set_for:
        printer_manager._queue_preheat.pop(pid, None)
    scheduler._preheating.clear()
    scheduler._skip_preheat.clear()


async def _queued(db_session, printer_id: int, **kw) -> PrintQueueItem:
    item = PrintQueueItem(printer_id=printer_id, status="pending", position=1, **kw)
    db_session.add(item)
    await db_session.commit()
    return item


class TestStartNow:
    async def test_ends_a_heating_jobs_wait(self, async_client: AsyncClient, printer_factory, db_session, heating):
        printer = await printer_factory()
        item = await _queued(db_session, printer.id)
        scheduler._preheating.add(item.id)

        response = await async_client.post(f"/api/v1/queue/{item.id}/start-now")

        assert response.status_code == 200, response.text
        assert item.id in scheduler._skip_preheat

    async def test_a_job_that_is_not_heating_is_refused(self, async_client: AsyncClient, printer_factory, db_session):
        printer = await printer_factory()
        item = await _queued(db_session, printer.id)

        response = await async_client.post(f"/api/v1/queue/{item.id}/start-now")

        assert response.status_code == 409
        assert item.id not in scheduler._skip_preheat

    async def test_an_unknown_job_is_not_found(self, async_client: AsyncClient):
        assert (await async_client.post("/api/v1/queue/987654/start-now")).status_code == 404


class TestStageInTheFeeds:
    async def test_the_printer_status_carries_the_stage(self, async_client: AsyncClient, printer_factory, heating):
        printer = await printer_factory()
        heating(printer.id, dict(STAGE))

        body = (await async_client.get(f"/api/v1/printers/{printer.id}/status")).json()

        assert body["queue_preheat"] == STAGE

    async def test_a_connected_printer_carries_it_too(self, async_client: AsyncClient, printer_factory, heating):
        from unittest.mock import patch

        from backend.app.services.bambu_mqtt import PrinterState

        printer = await printer_factory()
        heating(printer.id, dict(STAGE))
        state = PrinterState()
        state.connected = True
        state.state = "FINISH"

        with patch("backend.app.api.routes.printers.printer_manager.get_status", return_value=state):
            body = (await async_client.get(f"/api/v1/printers/{printer.id}/status")).json()

        assert body["connected"] is True
        assert body["queue_preheat"] == STAGE

    async def test_no_stage_without_a_heating_job(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory()

        body = (await async_client.get(f"/api/v1/printers/{printer.id}/status")).json()

        assert body["queue_preheat"] is None

    async def test_the_kiosk_wall_gets_the_stage_without_the_job(
        self, async_client: AsyncClient, printer_factory, heating
    ):
        printer = await printer_factory()
        heating(printer.id, dict(STAGE))

        rows = (await async_client.get("/api/v1/camwall/printers")).json()

        row = next(r for r in rows if r["id"] == printer.id)
        assert row["queue_preheat"] == {
            "stage": "soak",
            "soak_seconds": 300,
            "soak_ends_at": "2026-12-02T12:21:41+00:00",
        }


class TestNoteOnTheJob:
    async def test_a_queue_item_carries_its_preheat_note(self, async_client: AsyncClient, printer_factory, db_session):
        printer = await printer_factory()
        note = {"kind": "max_wait", "waited_seconds": 900, "bed": 90.0, "bed_target": 90, "chamber": 41.0}
        item = await _queued(db_session, printer.id, preheat_note=json.dumps({**note, "chamber_target": 45}))
        unreadable = await _queued(db_session, printer.id, preheat_note="not json")

        items = {i["id"]: i for i in (await async_client.get("/api/v1/queue/")).json()}

        assert items[item.id]["preheat_note"] == {**note, "chamber_target": 45}
        assert items[unreadable.id]["preheat_note"] is None
