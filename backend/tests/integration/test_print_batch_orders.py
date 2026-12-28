"""Integration tests for batch orders — per-plate targets and staged dispatch (#342).

The behaviour these lock down that the pre-#342 batch could not express: a
failed or cancelled run does not satisfy a target, so the order keeps saying it
owes a print until one actually completes.
"""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.openapi.utils import get_openapi
from httpx import AsyncClient

from backend.app.main import app


@pytest.fixture
async def printer_factory(db_session):
    _counter = [0]

    async def _create_printer(**kwargs):
        from backend.app.models.printer import Printer

        _counter[0] += 1
        counter = _counter[0]
        defaults = {
            "name": f"Batch Printer {counter}",
            "ip_address": f"192.168.9.{100 + counter}",
            "serial_number": f"BATCHSERIAL{counter:04d}",
            "access_code": "12345678",
            "model": "X1C",
        }
        defaults.update(kwargs)
        printer = Printer(**defaults)
        db_session.add(printer)
        await db_session.commit()
        await db_session.refresh(printer)
        return printer

    return _create_printer


@pytest.fixture
async def archive_factory(db_session):
    _counter = [0]

    async def _create_archive(**kwargs):
        from backend.app.models.archive import PrintArchive

        _counter[0] += 1
        counter = _counter[0]
        defaults = {
            "filename": f"batch_order_{counter}.3mf",
            "print_name": f"Batch Order {counter}",
            "file_path": f"/tmp/batch_order_{counter}.3mf",
            "file_size": 2048,
            "content_hash": f"batchhash{counter:08d}",
            "status": "completed",
        }
        defaults.update(kwargs)
        archive = PrintArchive(**defaults)
        db_session.add(archive)
        await db_session.commit()
        await db_session.refresh(archive)
        return archive

    return _create_archive


async def _create_order(async_client: AsyncClient, archive_id: int, plates: list[dict], **extra):
    payload = {"name": "Test Order", "archive_id": archive_id, "plates": plates}
    payload.update(extra)
    response = await async_client.post("/api/v1/queue/batches", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


async def _queue_item(async_client: AsyncClient, printer_id: int, archive_id: int, batch_id: int, **extra):
    payload = {"printer_id": printer_id, "archive_id": archive_id, "batch_id": batch_id}
    payload.update(extra)
    response = await async_client.post("/api/v1/queue/", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


async def _set_status(db_session, item_id: int, status: str):
    from backend.app.models.print_queue import PrintQueueItem

    item = await db_session.get(PrintQueueItem, item_id)
    item.status = status
    await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchCancellation:
    @pytest.mark.parametrize("status", ["cancelled", "active", None])
    async def test_batch_patch_rejects_status_before_applying_edits(
        self, async_client, printer_factory, archive_factory, status
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        path = f"/api/v1/queue/batches/{order['id']}"

        rejected = await async_client.patch(
            path, json={"status": status, "name": "Not saved", "plates": [{"plate_id": 1, "quantity_target": 6}]}
        )
        assert rejected.status_code == 400, rejected.text
        assert "DELETE" in rejected.json()["detail"]
        unchanged = (await async_client.get(path)).json()
        assert unchanged["status"] == "active"
        assert unchanged["name"] == order["name"]
        assert unchanged["target_count"] == 2
        assert unchanged["pending_count"] == 1

    async def test_batch_status_is_read_only_in_openapi(self, async_client):
        # /openapi.json is disabled in production (#607) — derive the schema
        # the same way the endpoint would (FastAPI's get_openapi).
        schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
        schemas = schema["components"]["schemas"]
        assert "status" not in schemas["PrintBatchUpdate"]["properties"]
        assert "status" in schemas["PrintBatchResponse"]["properties"]

    async def test_cancel_batch_keeps_started_jobs_and_retry_is_idempotent(
        self, async_client, db_session, printer_factory, archive_factory, monkeypatch
    ):
        from backend.app.services.print_scheduler import scheduler

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 3}])
        pending = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        started = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, started["id"], "printing")
        notified = Mock()
        monkeypatch.setattr(scheduler, "notify_dispatch_cancelled", notified)
        path = f"/api/v1/queue/batches/{order['id']}"

        cancelled = await async_client.delete(path)
        assert cancelled.status_code == 200, cancelled.text
        assert "1 pending items cancelled" in cancelled.json()["message"]
        retry = await async_client.delete(path)
        assert retry.status_code == 200, retry.text
        assert "0 pending items cancelled" in retry.json()["message"]
        notified.assert_called_once_with(pending["id"])

        reopen = await async_client.patch(path, json={"status": "active"})
        assert reopen.status_code == 400, reopen.text
        result = (await async_client.get(path)).json()
        assert result["status"] == "cancelled"
        assert result["pending_count"] == 0
        assert result["printing_count"] == 1
        assert result["cancelled_count"] == 1

    async def test_concurrent_add_cannot_leave_a_pending_job_in_cancelled_batch(
        self, async_client, printer_factory, archive_factory, monkeypatch
    ):
        from backend.app.api.routes import print_queue

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 1}])
        in_scope = print_queue.ensure_batch_in_scope
        checked_scope, resume_add = asyncio.Event(), asyncio.Event()

        async def pause_first_request(db, batch_id, printer_scope):
            await in_scope(db, batch_id, printer_scope)
            if not checked_scope.is_set():
                checked_scope.set()
                await resume_add.wait()

        monkeypatch.setattr(print_queue, "ensure_batch_in_scope", pause_first_request)
        path = f"/api/v1/queue/batches/{order['id']}"
        payload = {"printer_id": printer.id, "archive_id": archive.id, "batch_id": order["id"], "plate_id": 1}
        async with asyncio.TaskGroup() as tasks:
            add_request = tasks.create_task(async_client.post("/api/v1/queue/", json=payload))
            try:
                await asyncio.wait_for(checked_scope.wait(), timeout=5)
                cancelled = await asyncio.wait_for(async_client.delete(path), timeout=5)
            finally:
                resume_add.set()

        assert cancelled.status_code == 200, cancelled.text
        added = add_request.result()
        assert added.status_code == 400, added.text
        result = (await async_client.get(path)).json()
        assert result["status"] == "cancelled"
        assert result["pending_count"] == 0

    @pytest.mark.parametrize("shortest_first", [False, True])
    async def test_legacy_cancelled_batch_is_excluded_from_scheduling(
        self, async_client, db_session, printer_factory, archive_factory, monkeypatch, shortest_first
    ):
        from backend.app.models.print_batch import PrintBatch
        from backend.app.services.drying_ownership import claim_queue_item
        from backend.app.services.print_scheduler import scheduler

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 1}])
        pending = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        ordinary = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id, "plate_id": 1}
        )
        assert ordinary.status_code == 200, ordinary.text
        ordinary_id = ordinary.json()["id"]
        batch = await db_session.get(PrintBatch, order["id"])
        batch.status = "cancelled"
        await db_session.commit()
        monkeypatch.setattr(scheduler, "_get_bool_setting", AsyncMock(return_value=shortest_first))

        items, _ = await scheduler._pending_queue_items(db_session)
        assert [item.id for item in items] == [ordinary_id]
        assert not await claim_queue_item(db_session, pending["id"], printer.id)
        assert await claim_queue_item(db_session, ordinary_id, printer.id)


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchOrderTargets:
    async def test_order_reports_per_plate_targets(self, async_client, archive_factory):
        """The reporter's own example: plate 1 once, plate 2 twice, plate 3 three times."""
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [
                {"plate_id": 1, "plate_name": "Base", "quantity_target": 1, "sort_order": 0},
                {"plate_id": 2, "quantity_target": 2, "sort_order": 1},
                {"plate_id": 3, "quantity_target": 3, "sort_order": 2},
            ],
        )

        assert order["has_targets"] is True
        assert order["target_count"] == 6
        assert order["remaining_count"] == 6
        assert [p["plate_id"] for p in order["plates"]] == [1, 2, 3]
        assert [p["quantity_target"] for p in order["plates"]] == [1, 2, 3]
        assert order["plates"][0]["plate_name"] == "Base"
        # Nothing dispatched yet, so nothing has been consumed.
        assert all(p["dispatched"] == 0 for p in order["plates"])

    async def test_zero_target_plate_is_allowed(self, async_client, archive_factory):
        """ "Plate 3 not required" keeps its row so it can be raised later."""
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 2}, {"plate_id": 2, "quantity_target": 0}],
        )
        assert order["target_count"] == 2
        plate_two = next(p for p in order["plates"] if p["plate_id"] == 2)
        assert plate_two["quantity_target"] == 0
        assert plate_two["remaining"] == 0

    async def test_order_requesting_nothing_is_rejected(self, async_client, archive_factory):
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/batches",
            json={
                "name": "Empty",
                "archive_id": archive.id,
                "plates": [{"plate_id": 1, "quantity_target": 0}],
            },
        )
        assert response.status_code == 400
        assert "at least one print" in response.json()["detail"]

    async def test_duplicate_plate_is_rejected(self, async_client, archive_factory):
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/batches",
            json={
                "name": "Dupes",
                "archive_id": archive.id,
                "plates": [{"plate_id": 1, "quantity_target": 1}, {"plate_id": 1, "quantity_target": 2}],
            },
        )
        assert response.status_code == 400
        assert "Duplicate plate" in response.json()["detail"]

    async def test_duplicate_whole_file_plate_is_rejected(self, async_client, archive_factory):
        """NULL plate_id slips past the DB unique constraint, so the route must catch it."""
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/batches",
            json={
                "name": "Dupes",
                "archive_id": archive.id,
                "plates": [{"quantity_target": 1}, {"quantity_target": 2}],
            },
        )
        assert response.status_code == 400
        assert "whole file" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchOrderProgress:
    async def test_whole_job_target_counts_a_resolved_variant_plate(
        self, async_client, printer_factory, archive_factory
    ):
        """A logical-job target is independent of a chosen slice's plate id."""
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": None, "quantity_target": 2}])
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=3)

        result = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()

        assert result["target_count"] == 2
        assert result["pending_count"] == 1
        assert result["remaining_count"] == 1
        assert [(plate["plate_id"], plate["dispatched"]) for plate in result["plates"]] == [(None, 1)]

    async def test_failed_run_leaves_the_work_owed(self, async_client, printer_factory, archive_factory, db_session):
        """The whole point of storing targets: a burned print is still owed."""
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])

        first = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        second = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        await _set_status(db_session, first["id"], "completed")
        await _set_status(db_session, second["id"], "failed")

        response = await async_client.get(f"/api/v1/queue/batches/{order['id']}")
        result = response.json()
        assert result["completed_count"] == 1
        assert result["failed_count"] == 1
        # One completed, one burned — the order still owes a print.
        assert result["remaining_count"] == 1
        assert result["status"] == "active"

    async def test_cancelled_run_also_leaves_the_work_owed(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 1}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, item["id"], "cancelled")

        result = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()
        assert result["cancelled_count"] == 1
        assert result["remaining_count"] == 1

    async def test_pending_and_printing_consume_the_target(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """In-flight work must not be re-dispatched — that would double-print."""
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        first = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, first["id"], "printing")

        result = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()
        assert result["printing_count"] == 1
        assert result["pending_count"] == 1
        assert result["remaining_count"] == 0

    async def test_legacy_batch_without_targets_owes_nothing(self, async_client, printer_factory, archive_factory):
        """Batches created before #342 keep working and report has_targets=false."""
        printer = await printer_factory()
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id, "quantity": 3}
        )
        batch_id = response.json()["batch_id"]

        result = (await async_client.get(f"/api/v1/queue/batches/{batch_id}")).json()
        assert result["has_targets"] is False
        assert result["pending_count"] == 3
        assert result["remaining_count"] == 0
        assert result["target_count"] == 3


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchOrderCompletion:
    async def test_status_flips_to_completed_when_targets_met(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 1}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, item["id"], "completed")

        # Reading the order re-evaluates it; the PATCH path and the print
        # completion hook do the same.
        patched = await async_client.patch(f"/api/v1/queue/batches/{order['id']}", json={})
        assert patched.status_code == 200
        assert patched.json()["status"] == "completed"
        assert patched.json()["completed_at"] is not None

    async def test_raising_a_target_reopens_a_completed_order(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 1}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, item["id"], "completed")
        assert (await async_client.patch(f"/api/v1/queue/batches/{order['id']}", json={})).json()[
            "status"
        ] == "completed"

        reopened = await async_client.patch(
            f"/api/v1/queue/batches/{order['id']}",
            json={"plates": [{"plate_id": 1, "quantity_target": 3}]},
        )
        assert reopened.status_code == 200
        assert reopened.json()["status"] == "active"
        assert reopened.json()["completed_at"] is None
        assert reopened.json()["remaining_count"] == 2

    async def test_legacy_batch_with_everything_cancelled_reads_as_cancelled(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """Cancelling every item of a grouping finishes it, but produces nothing.

        "Completed" would be a lie — its derived target is zero — and leaving it
        active would strand it on the Batches tab forever. Cancelled is what it
        is, and is what the batch-level Cancel action would have set.
        """
        printer = await printer_factory()
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id, "quantity": 2}
        )
        batch_id = response.json()["batch_id"]

        from sqlalchemy import select

        from backend.app.models.print_queue import PrintQueueItem

        items = (
            (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.batch_id == batch_id)))
            .scalars()
            .all()
        )
        for item in items:
            item.status = "cancelled"
        await db_session.commit()

        patched = await async_client.patch(f"/api/v1/queue/batches/{batch_id}", json={})
        assert patched.status_code == 200
        assert patched.json()["status"] == "cancelled"
        assert patched.json()["completed_at"] is None

    async def test_an_order_with_every_run_cancelled_still_owes_them(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """The grouping rule must not leak into orders.

        An order states its intent independently of its runs, so cancelling
        them all leaves it owing the work and offering to re-queue.
        """
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        first = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        second = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, first["id"], "cancelled")
        await _set_status(db_session, second["id"], "cancelled")

        patched = (await async_client.patch(f"/api/v1/queue/batches/{order['id']}", json={})).json()
        assert patched["status"] == "active"
        assert patched["remaining_count"] == 2

    async def test_cancelled_order_is_never_resurrected(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 1}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await async_client.delete(f"/api/v1/queue/batches/{order['id']}")
        await _set_status(db_session, item["id"], "completed")

        result = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()
        assert result["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchBacklog:
    """The Batches tab must not open on months of stale rows.

    `completed` only became a reachable status with #342, so every batch
    created since the feature shipped is still `active` however long ago its
    last run finished.
    """

    async def test_startup_backfill_closes_finished_batches(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        from backend.app.services.print_batch import backfill_batch_statuses

        printer = await printer_factory()
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id, "quantity": 2}
        )
        batch_id = response.json()["batch_id"]

        from sqlalchemy import select

        from backend.app.models.print_queue import PrintQueueItem

        items = (
            (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.batch_id == batch_id)))
            .scalars()
            .all()
        )
        for item in items:
            item.status = "completed"
        await db_session.commit()

        assert (await async_client.get(f"/api/v1/queue/batches/{batch_id}")).json()["status"] == "active"

        changed = await backfill_batch_statuses(db_session)
        assert changed >= 1
        assert (await async_client.get(f"/api/v1/queue/batches/{batch_id}")).json()["status"] == "completed"

    async def test_backfill_leaves_in_flight_batches_alone(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        from backend.app.services.print_batch import backfill_batch_statuses

        printer = await printer_factory()
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id, "quantity": 2}
        )
        batch_id = response.json()["batch_id"]

        await backfill_batch_statuses(db_session)
        assert (await async_client.get(f"/api/v1/queue/batches/{batch_id}")).json()["status"] == "active"

    async def test_backfill_is_idempotent(self, async_client, printer_factory, archive_factory, db_session):
        from backend.app.services.print_batch import backfill_batch_statuses

        printer = await printer_factory()
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id, "quantity": 1}
        )
        item_id = response.json()["id"]
        await _set_status(db_session, item_id, "completed")
        order = await _create_order(async_client, archive.id, [{"plate_id": 9, "quantity_target": 1}])

        first = await backfill_batch_statuses(db_session)
        second = await backfill_batch_statuses(db_session)
        assert second == 0, "a second pass must have nothing left to change"
        assert first >= 0
        # The untouched order owes work and stays active across both passes.
        assert (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()["status"] == "active"

    async def test_empty_shell_batches_are_not_listed(self, async_client, db_session):
        """A grouping whose items went with their archive has nothing to show."""
        from backend.app.models.print_batch import PrintBatch

        shell = PrintBatch(name="Orphaned grouping", quantity=1, status="active")
        db_session.add(shell)
        await db_session.commit()
        await db_session.refresh(shell)

        listed = (await async_client.get("/api/v1/queue/batches")).json()
        assert all(b["id"] != shell.id for b in listed)
        # Still addressable directly — only the list hides it.
        assert (await async_client.get(f"/api/v1/queue/batches/{shell.id}")).status_code == 200

    async def test_a_new_order_is_listed_before_its_first_dispatch(self, async_client, archive_factory):
        """Targets are enough to be worth showing — that is what it owes."""
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 3}])

        listed = (await async_client.get("/api/v1/queue/batches")).json()
        assert any(b["id"] == order["id"] for b in listed)


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchOrderDispatch:
    async def test_concurrent_dispatches_do_not_exceed_the_target(self, async_client, printer_factory, archive_factory):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 3}])
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        first, second = await asyncio.gather(
            async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={}),
            async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={}),
        )

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        current = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()
        assert current["pending_count"] == 3
        assert current["remaining_count"] == 0

    @pytest.mark.parametrize("test_engine", ["file"], indirect=True)
    async def test_ordered_batch_append_and_dispatch_allocate_distinct_steps(
        self, async_client, printer_factory, archive_factory, monkeypatch
    ):
        from backend.app.services import print_batch

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 2}, {"plate_id": 2, "quantity_target": 1}],
            run_in_order=True,
        )
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        next_position = print_batch.next_batch_position
        dispatch_has_position, append_finished = asyncio.Event(), asyncio.Event()

        async def hold_dispatch_after_position_read(db, batch_id):
            position = await next_position(db, batch_id)
            dispatch_has_position.set()
            try:
                await asyncio.wait_for(append_finished.wait(), timeout=2)
            except TimeoutError:
                pass  # The batch reservation keeps the append waiting.
            return position

        monkeypatch.setattr(print_batch, "next_batch_position", hold_dispatch_after_position_read)

        async def append_other_plate():
            await asyncio.wait_for(dispatch_has_position.wait(), timeout=5)
            try:
                return await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=2)
            finally:
                append_finished.set()

        dispatch, appended = await asyncio.wait_for(
            asyncio.gather(
                async_client.post(
                    f"/api/v1/queue/batches/{order['id']}/dispatch",
                    json={"plate_id": 1, "only_plate": True},
                ),
                append_other_plate(),
            ),
            timeout=10,
        )
        assert dispatch.status_code == 200, dispatch.text
        assert appended["batch_position"] == 3
        queues = (await async_client.get("/api/v1/queue/")).json()
        positions = [job["batch_position"] for job in queues if job["batch_id"] == order["id"]]
        assert sorted(positions) == [1, 2, 3]

    async def test_whole_job_target_clones_a_resolved_variant_plate(
        self, async_client, printer_factory, archive_factory
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": None, "quantity_target": 2}])
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=3)

        response = await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})

        assert response.status_code == 200, response.text
        assert response.json()["pending_count"] == 2
        assert response.json()["remaining_count"] == 0

    async def test_dispatch_clones_the_print_configuration(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 2, "quantity_target": 3}])
        source = await _queue_item(
            async_client,
            printer.id,
            archive.id,
            order["id"],
            plate_id=2,
            label="AUF-631",
            timelapse=True,
            use_ams=False,
            bed_levelling=False,
            ams_mapping=[3, -1],
        )

        response = await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})
        assert response.status_code == 200
        assert response.json()["remaining_count"] == 0
        assert response.json()["pending_count"] == 3

        from sqlalchemy import select

        from backend.app.models.print_queue import PrintQueueItem

        rows = (
            (
                await db_session.execute(
                    select(PrintQueueItem).where(PrintQueueItem.batch_id == order["id"]).order_by(PrintQueueItem.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 3
        clones = [r for r in rows if r.id != source["id"]]
        for clone in clones:
            assert clone.label == "AUF-631"
            assert clone.plate_id == 2
            assert clone.printer_id == printer.id
            assert clone.timelapse is True
            assert clone.use_ams is False
            assert clone.bed_levelling is False
            assert clone.ams_mapping == "[3, -1]"
            assert clone.status == "pending"
            # Lifecycle state is not copied.
            assert clone.started_at is None
            assert clone.completed_at is None
            assert clone.dispatch_attempts == 0
            # Never replayed onto a clone: it would delete the source file out
            # from under the rest of the order.
            assert clone.cleanup_library_after_dispatch is False

    async def test_clones_preserve_assignment_and_append_to_global_queue(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """Batch clones retain their printer and append after all pending jobs."""
        printer_a = await printer_factory()
        printer_b = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 3}, {"plate_id": 2, "quantity_target": 2}],
        )
        # Pending jobs on printer B must stay ahead of newly appended clones.
        for _ in range(5):
            await async_client.post("/api/v1/queue/", json={"printer_id": printer_b.id, "archive_id": archive.id})
        await _queue_item(async_client, printer_a.id, archive.id, order["id"], plate_id=1)
        await _queue_item(async_client, printer_b.id, archive.id, order["id"], plate_id=2)

        response = await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})
        assert response.status_code == 200

        from sqlalchemy import select

        from backend.app.models.print_queue import PrintQueueItem

        for printer in (printer_a, printer_b):
            rows = (
                (
                    await db_session.execute(
                        select(PrintQueueItem)
                        .where(PrintQueueItem.printer_id == printer.id)
                        .where(PrintQueueItem.status == "pending")
                    )
                )
                .scalars()
                .all()
            )
            positions = sorted(r.position for r in rows)
            assert len(positions) == len(set(positions)), f"duplicate positions on printer {printer.id}"
            assert len(rows) == (3 if printer.id == printer_a.id else 7)
        all_rows = (
            (
                await db_session.execute(
                    select(PrintQueueItem).where(PrintQueueItem.status == "pending").order_by(PrintQueueItem.position)
                )
            )
            .scalars()
            .all()
        )
        assert [row.position for row in all_rows] == list(range(1, 11))
        assert all(row.printer_id == printer_b.id for row in all_rows[:5])

    async def test_clone_differs_from_its_source_only_in_lifecycle_state(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """Guard for future columns.

        A clone must carry every *setting* of the item it copies and reset
        every piece of *lifecycle* state. Adding a new setting column to
        PrintQueueItem without listing it in CLONED_SETTING_COLUMNS would make
        the second run of a plate behave differently from the first — silently,
        and on real hardware. This fails when that happens.
        """
        from sqlalchemy import inspect, select

        from backend.app.models.print_queue import PrintQueueItem

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        source_id = (
            await _queue_item(
                async_client,
                printer.id,
                archive.id,
                order["id"],
                plate_id=1,
                timelapse=True,
                use_ams=False,
                bed_levelling=False,
                flow_cali=True,
                vibration_cali=False,
                layer_inspect=True,
                gcode_injection=True,
                auto_off_after=True,
                require_previous_success=True,
            )
        )["id"]

        # Dirty the source with scheduler state that must not be inherited.
        source = await db_session.get(PrintQueueItem, source_id)
        source.dispatch_attempts = 3
        source.been_jumped = True
        source.gate_acknowledged = True
        source.filament_short = True
        source.waiting_reason = "no idle printer"
        source.error_message = "previous failure"
        source.scheduled_time = datetime(2026, 1, 1, 12, 0, 0)
        await db_session.commit()

        assert (await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})).status_code == 200

        clone = (
            (
                await db_session.execute(
                    select(PrintQueueItem)
                    .where(PrintQueueItem.batch_id == order["id"])
                    .where(PrintQueueItem.id != source_id)
                )
            )
            .scalars()
            .one()
        )

        # Every column that is neither identity, ordering, nor deliberately reset
        # must match the source exactly.
        reset_on_clone = {
            "status",
            "waiting_reason",
            "been_jumped",
            "dispatch_attempts",
            "dispatching_at",
            "gate_acknowledged",
            "filament_short",
            "error_message",
            "started_at",
            "completed_at",
            "scheduled_time",
            "cleanup_library_after_dispatch",
        }
        identity = {"id", "created_at", "position"}

        await db_session.refresh(source)
        for column in (c.key for c in inspect(PrintQueueItem).mapper.column_attrs):
            if column in identity or column in reset_on_clone:
                continue
            assert getattr(clone, column) == getattr(source, column), (
                f"{column} was not carried onto the clone — a new setting column probably needs adding to "
                "CLONED_SETTING_COLUMNS"
            )

        assert clone.status == "pending"
        assert clone.dispatch_attempts == 0
        assert clone.been_jumped is False
        assert clone.gate_acknowledged is False
        assert clone.filament_short is False
        assert clone.waiting_reason is None
        assert clone.error_message is None
        assert clone.started_at is None and clone.completed_at is None
        # "Queue the rest now" must not replay a moment chosen for a different print.
        assert clone.scheduled_time is None
        # Would delete the source file out from under the rest of the order.
        assert clone.cleanup_library_after_dispatch is False

    async def test_dispatch_respects_limit(self, async_client, printer_factory, archive_factory):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 10}])
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        result = (await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={"limit": 4})).json()
        assert result["pending_count"] == 5  # the original plus four
        assert result["remaining_count"] == 5

    async def test_dispatch_can_target_a_single_plate(self, async_client, printer_factory, archive_factory):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 2}, {"plate_id": 2, "quantity_target": 2}],
        )
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=2)

        result = (
            await async_client.post(
                f"/api/v1/queue/batches/{order['id']}/dispatch",
                json={"plate_id": 2, "only_plate": True},
            )
        ).json()
        plate_one = next(p for p in result["plates"] if p["plate_id"] == 1)
        plate_two = next(p for p in result["plates"] if p["plate_id"] == 2)
        assert plate_one["remaining"] == 1
        assert plate_two["remaining"] == 0

    async def test_dispatch_without_a_reference_item_is_rejected(self, async_client, archive_factory):
        """Nothing to clone means no configuration to copy — say so, don't guess."""
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 4, "quantity_target": 2}])

        response = await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})
        assert response.status_code == 400
        assert "no queued or finished run" in response.json()["detail"]

    async def test_one_stranded_plate_does_not_block_dispatchable_plates(
        self, async_client, printer_factory, archive_factory
    ):
        """Old stranded data stays honest without blocking healthy plates (#135)."""
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 2}, {"plate_id": 2, "quantity_target": 2}],
        )
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        response = await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})
        assert response.status_code == 200, response.text
        result = response.json()
        plate_one = next(p for p in result["plates"] if p["plate_id"] == 1)
        plate_two = next(p for p in result["plates"] if p["plate_id"] == 2)
        assert plate_one["remaining"] == 0
        assert plate_two["remaining"] == 2
        assert result["remaining_count"] == 2
        assert result["dispatchable_count"] == 0
        assert plate_one["can_dispatch"] is False
        assert plate_two["can_dispatch"] is False

    async def test_cancelled_source_keeps_a_plate_dispatchable(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """A cancelled run still carries all settings required for a requeue."""
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, item["id"], "cancelled")

        result = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()
        assert result["remaining_count"] == 2
        assert result["dispatchable_count"] == 2
        assert result["plates"][0]["can_dispatch"] is True

    async def test_explicit_stranded_plate_error_uses_its_display_name(
        self, async_client, printer_factory, archive_factory
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [
                {"plate_id": 1, "quantity_target": 1},
                {"plate_id": 2, "plate_name": "Side rail.stl", "quantity_target": 1},
            ],
        )
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        response = await async_client.post(
            f"/api/v1/queue/batches/{order['id']}/dispatch",
            json={"plate_id": 2, "only_plate": True},
        )
        assert response.status_code == 400
        assert "Side rail.stl" in response.json()["detail"]

    async def test_dispatch_on_legacy_batch_is_a_noop(self, async_client, printer_factory, archive_factory):
        printer = await printer_factory()
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id, "quantity": 2}
        )
        batch_id = response.json()["batch_id"]

        result = (await async_client.post(f"/api/v1/queue/batches/{batch_id}/dispatch", json={})).json()
        assert result["pending_count"] == 2

    async def test_cannot_dispatch_a_cancelled_order(self, async_client, printer_factory, archive_factory):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 3}])
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await async_client.delete(f"/api/v1/queue/batches/{order['id']}")

        response = await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})
        assert response.status_code == 400
        assert "cancelled" in response.json()["detail"]

    async def test_redispatch_after_failure_replaces_the_burned_run(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """End to end: 2 wanted, 1 completes, 1 fails, dispatch queues the replacement."""
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        first = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        second = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, first["id"], "completed")
        await _set_status(db_session, second["id"], "failed")

        result = (await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})).json()
        assert result["pending_count"] == 1
        assert result["remaining_count"] == 0
        assert result["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchOrderHeader:
    async def test_header_fields_round_trip(self, async_client, archive_factory):
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 1}],
            due_date="2026-09-01T12:00:00",
            notes="Rush job",
        )
        assert order["notes"] == "Rush job"
        assert order["due_date"].startswith("2026-09-01T12:00:00")

        patched = (
            await async_client.patch(
                f"/api/v1/queue/batches/{order['id']}", json={"name": "Renamed", "notes": "Updated"}
            )
        ).json()
        assert patched["name"] == "Renamed"
        assert patched["notes"] == "Updated"

    async def test_patch_clears_supplied_nullable_header_fields(self, async_client, archive_factory, db_session):
        from backend.app.models.project import Project

        project = Project(name="Batch project")
        db_session.add(project)
        await db_session.commit()
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 1}],
            project_id=project.id,
            due_date="2026-09-01T12:00:00",
            notes="Rush job",
        )
        path = f"/api/v1/queue/batches/{order['id']}"

        without_header = await async_client.patch(path, json={"name": "Renamed"})
        assert without_header.status_code == 200, without_header.text
        for field in ("project_id", "due_date", "notes"):
            assert without_header.json()[field] == order[field]

        cleared = await async_client.patch(path, json={"project_id": None, "due_date": None, "notes": None})
        assert cleared.status_code == 200, cleared.text
        restored = await async_client.get(path)
        assert restored.status_code == 200, restored.text
        for response in (cleared, restored):
            value = response.json()
            assert [value[field] for field in ("project_id", "due_date", "notes")] == [None, None, None]
            assert value["name"] == "Renamed"
            assert value["target_count"] == 1

    async def test_unknown_project_is_rejected(self, async_client, archive_factory):
        archive = await archive_factory()
        response = await async_client.post(
            "/api/v1/queue/batches",
            json={
                "name": "Order",
                "archive_id": archive.id,
                "project_id": 999999,
                "plates": [{"plate_id": 1, "quantity_target": 1}],
            },
        )
        assert response.status_code == 404

    async def test_patch_replaces_the_target_set(self, async_client, archive_factory):
        """A plate omitted from the payload has its target row removed."""
        archive = await archive_factory()
        order = await _create_order(
            async_client,
            archive.id,
            [{"plate_id": 1, "quantity_target": 1}, {"plate_id": 2, "quantity_target": 1}],
        )
        patched = (
            await async_client.patch(
                f"/api/v1/queue/batches/{order['id']}",
                json={"plates": [{"plate_id": 1, "quantity_target": 5}]},
            )
        ).json()
        assert [p["plate_id"] for p in patched["plates"]] == [1]
        assert patched["target_count"] == 5


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchOrderCost:
    async def test_cost_rolls_up_from_logged_runs(self, async_client, printer_factory, archive_factory, db_session):
        """Cost is attributed through queue_item_id, not guessed from the archive."""
        from backend.app.models.print_log import PrintLogEntry

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 4}])
        first = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        second = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, first["id"], "completed")
        await _set_status(db_session, second["id"], "completed")

        db_session.add(
            PrintLogEntry(
                archive_id=archive.id,
                queue_item_id=first["id"],
                status="completed",
                cost=2.0,
                energy_cost=0.5,
                filament_used_grams=40.0,
            )
        )
        db_session.add(
            PrintLogEntry(
                archive_id=archive.id,
                queue_item_id=second["id"],
                status="completed",
                cost=3.0,
                energy_cost=0.5,
                filament_used_grams=60.0,
            )
        )
        # A run of the same archive that has nothing to do with this order.
        db_session.add(PrintLogEntry(archive_id=archive.id, queue_item_id=None, status="completed", cost=99.0))
        await db_session.commit()

        result = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()
        assert result["actual_cost"] == pytest.approx(6.0)
        assert result["filament_used_grams"] == pytest.approx(100.0)
        # Two completed at 3.00 each, two still owed.
        assert result["estimated_remaining_cost"] == pytest.approx(6.0)

    async def test_cost_is_unknown_not_zero_before_the_first_run(self, async_client, printer_factory, archive_factory):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        result = (await async_client.get(f"/api/v1/queue/batches/{order['id']}")).json()
        assert result["actual_cost"] is None
        assert result["estimated_remaining_cost"] is None


@pytest.mark.asyncio
@pytest.mark.integration
class TestBatchOrderSourcePreservation:
    """Deleting queue history must not destroy an open batch's last template (#135)."""

    async def test_last_noncompleted_source_is_cancelled_instead_of_deleted(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        from backend.app.models.print_queue import PrintQueueItem

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 3}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        response = await async_client.delete(f"/api/v1/queue/{item['id']}")
        assert response.status_code == 200
        result = response.json()
        assert result["deleted"] is False
        assert result["batch_id"] == order["id"]
        assert result["batch_name"] == "Test Order"
        assert result["retention_reason"] == "last_batch_plate_source"

        db_session.expire_all()
        survivor = await db_session.get(PrintQueueItem, item["id"])
        assert survivor is not None
        assert survivor.status == "cancelled"

    async def test_preserved_source_can_requeue_all_remaining_runs(
        self, async_client, printer_factory, archive_factory
    ):
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await async_client.delete(f"/api/v1/queue/{item['id']}")

        result = (await async_client.post(f"/api/v1/queue/batches/{order['id']}/dispatch", json={})).json()
        assert result["pending_count"] == 2
        assert result["remaining_count"] == 0

    async def test_source_with_a_sibling_is_really_deleted(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        from backend.app.models.print_queue import PrintQueueItem

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 3}])
        first = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)

        response = await async_client.delete(f"/api/v1/queue/{first['id']}")
        assert response.json()["deleted"] is True
        db_session.expire_all()
        assert await db_session.get(PrintQueueItem, first["id"]) is None

    async def test_history_cleanup_sequence_keeps_the_final_source(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """The frontend bulk cleanup is a sequence of the same DELETE requests."""
        from backend.app.models.print_queue import PrintQueueItem

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 4}])
        first = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        second = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, first["id"], "failed")
        await _set_status(db_session, second["id"], "cancelled")

        responses = [
            (await async_client.delete(f"/api/v1/queue/{first['id']}")).json(),
            (await async_client.delete(f"/api/v1/queue/{second['id']}")).json(),
        ]
        assert [response["deleted"] for response in responses] == [True, False]
        db_session.expire_all()
        assert await db_session.get(PrintQueueItem, first["id"]) is None
        assert await db_session.get(PrintQueueItem, second["id"]) is not None

    async def test_completed_last_source_of_active_batch_is_retained_unchanged(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        """Preserve production truth and the only reusable template at once."""
        from backend.app.models.print_queue import PrintQueueItem

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 3}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, item["id"], "completed")

        response = await async_client.delete(f"/api/v1/queue/{item['id']}")
        assert response.json()["deleted"] is False
        db_session.expire_all()
        survivor = await db_session.get(PrintQueueItem, item["id"])
        assert survivor is not None
        assert survivor.status == "completed"

    async def test_whole_job_source_stays_protected_after_plate_resolution(
        self, async_client, printer_factory, archive_factory
    ):
        """A whole-file target may resolve to a physical plate before deletion (#671)."""
        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": None, "quantity_target": 2}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=3)

        response = await async_client.delete(f"/api/v1/queue/{item['id']}")
        assert response.json()["deleted"] is False

    async def test_fulfilled_batch_does_not_protect_its_last_source(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        from backend.app.models.print_batch import PrintBatch
        from backend.app.models.print_queue import PrintQueueItem

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 1}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await _set_status(db_session, item["id"], "completed")
        batch = await db_session.get(PrintBatch, order["id"])
        batch.status = "completed"
        await db_session.commit()

        response = await async_client.delete(f"/api/v1/queue/{item['id']}")
        assert response.json()["deleted"] is True
        db_session.expire_all()
        assert await db_session.get(PrintQueueItem, item["id"]) is None

    async def test_cancelled_batch_does_not_protect_its_leftover_source(
        self, async_client, printer_factory, archive_factory, db_session
    ):
        from backend.app.models.print_queue import PrintQueueItem

        printer = await printer_factory()
        archive = await archive_factory()
        order = await _create_order(async_client, archive.id, [{"plate_id": 1, "quantity_target": 2}])
        item = await _queue_item(async_client, printer.id, archive.id, order["id"], plate_id=1)
        await async_client.delete(f"/api/v1/queue/batches/{order['id']}")

        response = await async_client.delete(f"/api/v1/queue/{item['id']}")
        assert response.json()["deleted"] is True
        db_session.expire_all()
        assert await db_session.get(PrintQueueItem, item["id"]) is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_ordered_batch_holds_later_printers_until_explicit_skip(
    async_client, db_session, printer_factory, archive_factory
):
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services.drying_ownership import claim_queue_item

    first_printer, second_printer = await printer_factory(), await printer_factory()
    first_file, second_file = await archive_factory(), await archive_factory()

    async def enqueue(printer, archive):
        response = await async_client.post(
            "/api/v1/queue/",
            json={"printer_id": printer.id, "archive_id": archive.id, "scheduled_time": "2026-01-03T10:00:00Z"},
        )
        assert response.status_code == 200, response.text
        return response.json()["id"]

    first_id = await enqueue(first_printer, first_file)
    later_id = await enqueue(second_printer, second_file)
    unrelated = await enqueue(second_printer, second_file)
    grouped = await async_client.post(
        "/api/v1/queue/batches",
        json={"name": "Ordered kit", "item_ids": [later_id, first_id], "run_in_order": True},
    )
    assert grouped.status_code == 200, grouped.text
    batch = grouped.json()
    assert batch["sequence_head"]["id"] == first_id
    assert batch["sequence_head"]["position"] == 1

    # A failed or cancelled predecessor stays in the sequence; an unrelated
    # job on the later printer remains independently eligible.
    assert not await claim_queue_item(db_session, later_id, second_printer.id)
    assert await claim_queue_item(db_session, unrelated, second_printer.id)
    first = await db_session.get(PrintQueueItem, first_id)
    first.status = "failed"
    await db_session.commit()
    assert not await claim_queue_item(db_session, later_id, second_printer.id)
    path = f"/api/v1/queue/batches/{batch['id']}/steps"
    response = await async_client.post(f"{path}/{later_id}/skip")
    assert response.status_code == 409

    response = await async_client.post(f"{path}/{first_id}/retry")
    assert response.status_code == 200, response.text
    assert response.json()["sequence_head"]["status"] == "pending"
    await db_session.refresh(first)
    assert first.batch_position == 1 and first.dispatching_at is None
    first.status = "cancelled"
    await db_session.commit()
    response = await async_client.post(f"{path}/{first_id}/skip")
    assert response.status_code == 200, response.text
    assert response.json()["sequence_head"]["id"] == later_id
    await db_session.refresh(first)
    assert first.status == "cancelled" and first.batch_step_skipped
    assert await claim_queue_item(db_session, later_id, second_printer.id)
    later = await db_session.get(PrintQueueItem, later_id)
    later.dispatching_at = None
    later.status = "failed"
    await db_session.commit()
    response = await async_client.post(f"{path}/{later_id}/skip")
    assert response.status_code == 200, response.text
    assert response.json()["sequence_head"] is None
    assert response.json()["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_ordered_batch_success_releases_next_step(async_client, db_session, printer_factory, archive_factory):
    from backend.app.services.drying_ownership import claim_queue_item

    printer = await printer_factory()
    archive = await archive_factory()
    order = await _create_order(async_client, archive.id, [{"plate_id": None, "quantity_target": 2}], run_in_order=True)
    first = await _queue_item(async_client, printer.id, archive.id, order["id"])
    later = await _queue_item(async_client, printer.id, archive.id, order["id"])
    assert (first["batch_position"], later["batch_position"]) == (1, 2)
    assert await claim_queue_item(db_session, first["id"])
    assert not await claim_queue_item(db_session, later["id"])
    await _set_status(db_session, first["id"], "completed")
    assert await claim_queue_item(db_session, later["id"])


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("target", ["fixed", "model", "variants"])
async def test_ordered_batch_retry_releases_only_scheduler_assignments(
    async_client, db_session, printer_factory, archive_factory, target
):
    from backend.app.models.library import LibraryFile
    from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant

    printer = await printer_factory()
    archive = await archive_factory()
    batch = await _create_order(async_client, archive.id, [{"plate_id": None, "quantity_target": 1}], run_in_order=True)
    queued = await _queue_item(async_client, printer.id, archive.id, batch["id"])
    item = await db_session.get(PrintQueueItem, queued["id"])
    item.status = "failed"
    item.ams_mapping = "[2]"
    item.nozzle_mapping = "[0]"
    if target == "model":
        item.target_model = "X1C"
        item.target_location = "Workshop"
    elif target == "variants":
        source = LibraryFile(filename="variant.3mf", file_path="library/variant.3mf", file_type="3mf", file_size=1)
        db_session.add(source)
        await db_session.flush()
        item.archive_id = None
        item.library_file_id = source.id
        variant = PrintQueueVariant(queue_item_id=item.id, library_file_id=source.id, target_model="X1C")
        db_session.add(variant)
    await db_session.commit()

    retry = await async_client.post(f"/api/v1/queue/batches/{batch['id']}/steps/{item.id}/retry")
    assert retry.status_code == 200, retry.text
    await db_session.refresh(item)
    assert item.status == "pending" and item.batch_position == 1
    if target == "fixed":
        assert (item.printer_id, item.ams_mapping, item.nozzle_mapping) == (printer.id, "[2]", "[0]")
    else:
        assert (item.printer_id, item.ams_mapping, item.nozzle_mapping) == (None, None, None)
        if target == "model":
            assert (item.target_model, item.target_location) == ("X1C", "Workshop")
        else:
            await db_session.refresh(variant)
            assert variant.target_model == "X1C" and item.library_file_id == source.id


@pytest.mark.asyncio
@pytest.mark.integration
async def test_printer_resume_leaves_explicitly_skipped_ordered_step_skipped(
    async_client, db_session, printer_factory, archive_factory
):
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services.drying_ownership import claim_queue_item

    printer = await printer_factory()
    archive = await archive_factory()
    batch = await _create_order(async_client, archive.id, [{"plate_id": None, "quantity_target": 2}], run_in_order=True)
    first = await _queue_item(async_client, printer.id, archive.id, batch["id"])
    later = await _queue_item(async_client, printer.id, archive.id, batch["id"])
    step = await db_session.get(PrintQueueItem, first["id"])
    step.status = "skipped"
    step.error_message = "Previous print failed or was aborted"
    ordinary = PrintQueueItem(
        printer_id=printer.id, archive_id=archive.id, status="skipped", error_message=step.error_message
    )
    db_session.add(ordinary)
    await db_session.commit()

    skip = await async_client.post(f"/api/v1/queue/batches/{batch['id']}/steps/{step.id}/skip")
    assert skip.status_code == 200, skip.text
    assert skip.json()["sequence_head"]["id"] == later["id"]
    resume = await async_client.post(f"/api/v1/queue/printer/{printer.id}/resume")
    assert resume.status_code == 200, resume.text
    assert resume.json()["restored"] == 1
    await db_session.refresh(step)
    await db_session.refresh(ordinary)
    assert step.status == "skipped" and step.batch_step_skipped
    assert ordinary.status == "pending"
    assert await claim_queue_item(db_session, later["id"], printer.id)


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("purge_stats", [False, True], ids=["soft", "hard"])
@pytest.mark.parametrize("entry_point", ["delete", "auto_purge"])
async def test_archive_removal_preserves_unfinished_ordered_batch_steps(
    async_client, db_session, printer_factory, archive_factory, purge_stats, entry_point, tmp_path, monkeypatch
):
    from datetime import timedelta, timezone

    from backend.app.core.config import settings
    from backend.app.models.archive import PrintArchive
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services.archive_purge import archive_purge_service
    from backend.app.services.drying_ownership import claim_queue_item

    first_printer, next_printer = await printer_factory(), await printer_factory()
    old = datetime.now(timezone.utc) - timedelta(days=400)
    monkeypatch.setattr(settings, "archive_dir", tmp_path)
    source = tmp_path / "predecessor" / "source.3mf"
    source.parent.mkdir()
    source.write_bytes(b"archive fixture")
    first_archive = await archive_factory(created_at=old, file_path=str(source))
    next_archive = await archive_factory()
    batch = await _create_order(
        async_client, first_archive.id, [{"plate_id": None, "quantity_target": 2}], run_in_order=True
    )
    first = await _queue_item(async_client, first_printer.id, first_archive.id, batch["id"])
    later = await _queue_item(async_client, next_printer.id, next_archive.id, batch["id"])
    await _set_status(db_session, first["id"], "failed")
    url = f"/api/v1/archives/{first_archive.id}"
    params = {"purge_stats": str(purge_stats).lower()}
    archive_id, next_printer_id = first_archive.id, next_printer.id

    if entry_point == "delete":
        response = await async_client.delete(url, params=params)
        assert response.status_code == 409, response.text
        assert "ordered batch" in response.json()["detail"]
    else:
        unneeded = await archive_factory(created_at=old)
        unneeded_id = unneeded.id
        await archive_purge_service.set_settings(db_session, enabled=True, days=365, purge_stats=purge_stats)
        assert await archive_purge_service._maybe_run_auto_purge(db_session) == 1
        db_session.expire_all()
        removed = await db_session.get(PrintArchive, unneeded_id)
        if purge_stats:
            assert removed is None
        else:
            assert removed is not None and removed.deleted_at is not None

    db_session.expire_all()
    retained = await db_session.get(PrintArchive, archive_id)
    predecessor = await db_session.get(PrintQueueItem, first["id"])
    assert retained is not None and retained.deleted_at is None
    assert source.read_bytes() == b"archive fixture"
    assert predecessor is not None and predecessor.status == "failed"
    assert not await claim_queue_item(db_session, later["id"], next_printer_id)

    skipped = await async_client.post(f"/api/v1/queue/batches/{batch['id']}/steps/{first['id']}/skip")
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["sequence_head"]["id"] == later["id"]
    deleted = await async_client.delete(url, params=params)
    assert deleted.status_code == 200, deleted.text
    assert not source.exists()
    assert await claim_queue_item(db_session, later["id"], next_printer_id)
