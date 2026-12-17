"""Start on a printer that reports no trays does not answer for its mapping (#4022).

Follow-up to #3966. Start asks its filament questions about the mapping the
job would print with, which it can only tell from the trays the printer
reports. Switched off, or not heard from since a restart, the printer reports
none: a question then would be about a stored mapping nobody could check, and
"Print Anyway" would keep that mapping, which dispatch trusts unchecked. Start
releases such a job without asking, and dispatch checks its mapping once the
trays are known.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.filament_deficit import FilamentDeficit
from backend.app.services.print_scheduler import scheduler

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

ROUTE = "backend.app.api.routes.print_queue"
SCHED = "backend.app.services.print_scheduler"
SHORT_ON_A1 = [
    FilamentDeficit(slot_id=1, ams_id=0, tray_id=0, filament_type="PLA", required_grams=505.0, remaining_grams=196.0)
]


async def _staged(db_session, printer_id: int, archive_id: int, **fields) -> PrintQueueItem:
    item = PrintQueueItem(
        printer_id=printer_id,
        archive_id=archive_id,
        status="pending",
        position=1,
        manual_start=True,
        filament_short=True,
        ams_mapping=json.dumps([0]),
        **fields,
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


@pytest.fixture
async def staged(db_session, printer_factory, archive_factory):
    printer = await printer_factory(name="P1S-1", model="P1S")
    archive = await archive_factory(printer.id)
    return printer, await _staged(db_session, printer.id, archive.id)


def _no_trays():
    return patch(f"{SCHED}.printer_manager.get_status", MagicMock(return_value=None))


def _trays():
    return [
        patch(f"{SCHED}.printer_manager.get_status", MagicMock(return_value=object())),
        patch.object(scheduler, "_build_loaded_filaments", MagicMock(return_value=[{"x": 1}])),
    ]


class TestStartWithoutTrays:
    @pytest.mark.parametrize("skip", [False, True], ids=["start", "print-anyway"])
    async def test_the_job_is_released_without_a_question_or_a_skip(self, async_client, db_session, staged, skip):
        _printer, item = staged
        deficit = AsyncMock(return_value=SHORT_ON_A1)

        with _no_trays(), patch(f"{ROUTE}.compute_deficit_for_queue_item", deficit):
            query = "?skip_filament_check=true" if skip else ""
            response = await async_client.post(f"/api/v1/queue/{item.id}/start{query}")

        assert response.status_code == 200, response.text
        await db_session.refresh(item)
        assert (item.manual_start, item.filament_short, item.skip_filament_check) == (False, False, False)
        assert json.loads(item.ams_mapping) == [0]
        deficit.assert_not_awaited()

    async def test_dispatch_then_checks_the_mapping_against_the_trays(self, async_client, db_session, staged):
        """The issue's scenario: A1 now holds PETG, the job's PLA is in A2."""
        printer, item = staged
        with _no_trays(), patch(f"{ROUTE}.compute_deficit_for_queue_item", AsyncMock(return_value=SHORT_ON_A1)):
            response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")
        assert response.status_code == 200, response.text
        await db_session.refresh(item)

        conflict = AsyncMock(return_value="tray A1 holds PETG, slot 1 needs PLA")
        with (
            patch.object(scheduler, "_mapping_uses_blocked_tray", AsyncMock(return_value=False)),
            patch.object(scheduler, "_stored_mapping_conflict", conflict),
            patch.object(scheduler, "_compute_ams_mapping_for_printer", AsyncMock(return_value=[1])),
        ):
            await scheduler._settle_ams_mapping(db_session, printer.id, item)

        assert conflict.await_count == 1
        assert json.loads(item.ams_mapping) == [1]


class TestStartWithTrays:
    async def test_the_question_is_asked_as_before(self, async_client, db_session, staged):
        _printer, item = staged
        p1, p2 = _trays()
        with (
            p1,
            p2,
            patch.object(scheduler, "mapping_for_start", AsyncMock(return_value=[0])),
            patch.object(scheduler, "missing_filament_for_start", AsyncMock(return_value=[])),
            patch(f"{ROUTE}.compute_deficit_for_queue_item", AsyncMock(return_value=SHORT_ON_A1)),
        ):
            response = await async_client.post(f"/api/v1/queue/{item.id}/start")

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "insufficient_filament"

    async def test_print_anyway_is_kept(self, async_client, db_session, staged):
        _printer, item = staged
        p1, p2 = _trays()
        with p1, p2, patch.object(scheduler, "mapping_for_start", AsyncMock(return_value=[0])):
            response = await async_client.post(f"/api/v1/queue/{item.id}/start?skip_filament_check=true")

        assert response.status_code == 200, response.text
        await db_session.refresh(item)
        assert item.skip_filament_check is True


class TestUnjudged:
    async def test_a_job_already_released_with_print_anyway_keeps_its_mapping(self, db_session, staged):
        _printer, item = staged
        item.skip_filament_check = True
        with _no_trays():
            assert scheduler.start_mapping_unjudged(item) is False

    async def test_a_model_job_without_a_printer_is_not_judged_here(self, db_session, staged):
        _printer, item = staged
        item.printer_id = None
        with _no_trays():
            assert scheduler.start_mapping_unjudged(item) is False

    async def test_a_printer_that_reports_status_but_no_trays(self, db_session, staged):
        _printer, item = staged
        with (
            patch(f"{SCHED}.printer_manager.get_status", MagicMock(return_value=object())),
            patch.object(scheduler, "_build_loaded_filaments", MagicMock(return_value=[])),
        ):
            assert scheduler.start_mapping_unjudged(item) is True
