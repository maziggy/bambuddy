"""The To do list and its actions follow what the queue does (#3968).

A job scheduled for later waits for the clock, so it puts nothing on its
printer's list yet. Plate is clear and Refill let the next job start, so they
run the scheduler's next pass at once instead of after its interval.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import scheduler
from backend.tests.integration.test_queue_todo_3615 import (  # noqa: F401 - fixtures
    _quiet_scheduler_state,
    make_item,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

URL = "/api/v1/queue/todo"


def _naive(hours: float) -> datetime:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(tzinfo=None)


class TestScheduledLater:
    async def test_a_job_scheduled_for_later_lists_nothing_yet(self, async_client, printer_factory, make_item):
        printer = await printer_factory(name="A")
        await make_item(printer.id, manual_start=True, scheduled_time=_naive(20))

        with patch(
            "backend.app.api.routes.print_queue.printer_manager.is_awaiting_plate_clear", MagicMock(return_value=True)
        ):
            body = (await async_client.get(URL)).json()

        assert body == {"count": 0, "groups": []}

    async def test_a_job_whose_time_has_come_is_listed(self, async_client, printer_factory, make_item):
        printer = await printer_factory(name="A")
        item = await make_item(printer.id, manual_start=True, scheduled_time=_naive(-1))

        body = (await async_client.get(URL)).json()

        assert [job["id"] for job in body["groups"][0]["entries"][0]["jobs"]] == [item.id]


class TestActionsWakeTheScheduler:
    async def test_plate_is_clear(self, async_client, printer_factory):
        printer = await printer_factory()
        wake = MagicMock()

        with (
            patch("backend.app.api.routes.printers.printer_manager.is_awaiting_plate_clear", return_value=True),
            patch("backend.app.api.routes.printers.printer_manager.set_awaiting_plate_clear"),
            patch.object(scheduler, "wake", wake),
        ):
            response = await async_client.post(f"/api/v1/printers/{printer.id}/clear-plate")

        assert response.status_code == 200, response.text
        wake.assert_called_once_with()

    async def test_refill(self, async_client, printer_factory):
        printer = await printer_factory(plate_capacity=5, plates_remaining=0)
        wake = MagicMock()

        with (
            patch("backend.app.api.routes.printers.ws_manager.send_printer_plates_changed", AsyncMock()),
            patch.object(scheduler, "wake", wake),
        ):
            response = await async_client.post(f"/api/v1/printers/{printer.id}/refill-plates")

        assert response.status_code == 200, response.text
        wake.assert_called_once_with()

    async def test_a_refused_refill_does_not(self, async_client, printer_factory):
        printer = await printer_factory()
        wake = MagicMock()

        with patch.object(scheduler, "wake", wake):
            response = await async_client.post(f"/api/v1/printers/{printer.id}/refill-plates")

        assert response.status_code == 400
        wake.assert_not_called()


async def test_wake_ends_the_sleep():
    scheduler._wake.clear()
    scheduler.wake()
    assert scheduler._wake.is_set()
    scheduler._wake.clear()


class TestTrashedFile:
    async def test_a_job_whose_file_is_in_the_trash_asks_for_the_restore(
        self, async_client, db_session, printer_factory, make_item
    ):
        from backend.app.models.library import LibraryFile

        printer = await printer_factory(name="A")
        lib = LibraryFile(filename="benchy.3mf", file_path="/library/benchy.3mf", file_size=1, file_type="3mf")
        lib.deleted_at = datetime.now(timezone.utc)
        db_session.add(lib)
        await db_session.commit()
        item = await make_item(printer.id, manual_start=True, archive_id=None, library_file_id=lib.id)

        with patch(
            "backend.app.api.routes.print_queue.printer_manager.is_awaiting_plate_clear", MagicMock(return_value=True)
        ):
            body = (await async_client.get(URL)).json()

        assert body["count"] == 1
        (entry,) = body["groups"][0]["entries"]
        assert (entry["kind"], entry["detail"], [j["id"] for j in entry["jobs"]]) == (
            "restore_file",
            "benchy.3mf",
            [item.id],
        )
