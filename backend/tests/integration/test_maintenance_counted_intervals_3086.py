"""Maintenance intervals counted in prints or grams of filament (#3086).

A purge chute fills with every print, whatever its length: hours and days
are the wrong clock for it. A task can now be due after a number of prints, or
after so many grams of filament. The printer counts both up as each print ends,
like print hours, and a task counts from its value at the last reset, or when
it was set up on the printer. Deleting print log rows takes nothing back.
"""

from datetime import timedelta

import pytest
from httpx import AsyncClient

from backend.app.api.routes.maintenance import maintenance_alert_values
from backend.app.schemas.maintenance import MaintenanceStatus
from backend.app.services.print_log import write_log_entry
from backend.app.utils.local_time import utcnow_naive


async def _task(async_client: AsyncClient, printer_id: int, interval_type: str, interval: float) -> int:
    created = await async_client.post(
        "/api/v1/maintenance/types",
        json={
            "name": f"Empty purge chute ({interval_type})",
            "default_interval_hours": interval,
            "interval_type": interval_type,
        },
    )
    assert created.status_code == 200, created.text
    type_id = created.json()["id"]
    assigned = await async_client.post(f"/api/v1/maintenance/printers/{printer_id}/assign/{type_id}")
    assert assigned.status_code == 200, assigned.text
    return assigned.json()["id"]


async def _run(db_session, printer_id, status="completed", grams=10.0, at=None):
    """A print that ended on ``printer_id``, written as a print's end writes it."""
    at = at or utcnow_naive()
    await write_log_entry(
        db_session,
        status=status,
        printer_id=printer_id,
        started_at=at - timedelta(minutes=30),
        completed_at=at,
        filament_used_grams=grams,
    )
    await db_session.commit()


async def _status(async_client: AsyncClient, printer_id: int, item_id: int) -> dict:
    overview = (await async_client.get(f"/api/v1/maintenance/printers/{printer_id}")).json()
    return next(i for i in overview["maintenance_items"] if i["id"] == item_id)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_every_print_that_ran_counts_since_the_task_was_set_up(async_client, printer_factory, db_session):
    printer = await printer_factory(name="Chute A")
    other = await printer_factory(name="Chute B")
    # Before the task existed: not its own.
    await _run(db_session, printer.id)
    item_id = await _task(async_client, printer.id, "prints", 3)

    await _run(db_session, printer.id, "completed")
    await _run(db_session, printer.id, "failed")
    await _run(db_session, printer.id, "skipped")
    await _run(db_session, other.id, "completed")

    item = await _status(async_client, printer.id, item_id)
    assert item["interval_type"] == "prints"
    assert item["count_since_maintenance"] == 2
    assert item["count_until_due"] == 1
    assert (item["is_due"], item["is_warning"]) == (False, False)

    await _run(db_session, printer.id, "cancelled")
    item = await _status(async_client, printer.id, item_id)
    assert item["count_until_due"] == 0
    assert item["is_due"] is True


@pytest.mark.asyncio
@pytest.mark.integration
async def test_grams_add_up_the_filament_printed(async_client, printer_factory, db_session):
    printer = await printer_factory(name="Chute G")
    item_id = await _task(async_client, printer.id, "grams", 1000)

    await _run(db_session, printer.id, "completed", grams=450.5)
    await _run(db_session, printer.id, "failed", grams=460.0)

    item = await _status(async_client, printer.id, item_id)
    assert item["count_since_maintenance"] == pytest.approx(910.5)
    assert item["count_until_due"] == pytest.approx(89.5)
    assert (item["is_due"], item["is_warning"]) == (False, True)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_marking_it_done_starts_the_count_again(async_client, printer_factory, db_session):
    printer = await printer_factory(name="Chute R")
    item_id = await _task(async_client, printer.id, "prints", 2)
    await _run(db_session, printer.id)
    await _run(db_session, printer.id)
    assert (await _status(async_client, printer.id, item_id))["is_due"] is True

    done = (await async_client.post(f"/api/v1/maintenance/items/{item_id}/perform", json={})).json()
    assert (done["count_since_maintenance"], done["count_until_due"]) == (0, 2)

    await _run(db_session, printer.id)
    item = await _status(async_client, printer.id, item_id)
    assert (item["count_since_maintenance"], item["count_until_due"], item["is_due"]) == (1, 1, False)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_printer_can_count_a_system_task_in_prints(async_client, printer_factory, db_session):
    printer = await printer_factory(name="Chute O")
    overview = (await async_client.get(f"/api/v1/maintenance/printers/{printer.id}")).json()
    item = overview["maintenance_items"][0]
    patched = await async_client.patch(
        f"/api/v1/maintenance/items/{item['id']}", json={"custom_interval_type": "prints", "custom_interval_hours": 5}
    )
    assert patched.status_code == 200
    await _run(db_session, printer.id)

    status = await _status(async_client, printer.id, item["id"])
    assert (status["interval_type"], status["count_since_maintenance"], status["count_until_due"]) == ("prints", 1, 4)
    # Hours and days stay as they are for the other types.
    assert status["days_until_due"] is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_an_unknown_interval_type_is_refused(async_client, printer_factory):
    response = await async_client.post(
        "/api/v1/maintenance/types",
        json={"name": "Weekly", "default_interval_hours": 1, "interval_type": "weeks"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.integration
async def test_hours_and_days_tasks_have_no_count(async_client, printer_factory):
    printer = await printer_factory(name="Chute H")
    overview = (await async_client.get(f"/api/v1/maintenance/printers/{printer.id}")).json()
    assert all(i["count_since_maintenance"] is None for i in overview["maintenance_items"])


def _status_of(interval_type: str, count: float | None) -> MaintenanceStatus:
    return MaintenanceStatus(
        id=1,
        printer_id=1,
        printer_name="P",
        printer_model="X1C",
        maintenance_type_id=1,
        maintenance_type_name="Chute",
        maintenance_type_icon=None,
        maintenance_type_wiki_url=None,
        enabled=True,
        interval_hours=50,
        interval_type=interval_type,
        current_hours=10,
        hours_since_maintenance=10,
        hours_until_due=0,
        days_since_maintenance=None,
        days_until_due=None,
        count_since_maintenance=count,
        count_until_due=None,
        is_due=True,
        is_warning=False,
        last_performed_at=None,
    )


def test_the_mqtt_alert_reports_the_count_in_its_own_unit():
    assert maintenance_alert_values(_status_of("prints", 52)) == (52, 50, "prints")
    assert maintenance_alert_values(_status_of("grams", 1200.5)) == (1200.5, 50, "g")
    assert maintenance_alert_values(_status_of("hours", None)) == (10, 50, "hours")


def test_the_maintenance_check_runs_after_every_print_that_ran():
    from backend.app.main import MAINTENANCE_CHECK_STATUSES

    assert {"completed", "failed", "stopped", "aborted", "cancelled"} <= MAINTENANCE_CHECK_STATUSES
    assert "skipped" not in MAINTENANCE_CHECK_STATUSES


@pytest.mark.asyncio
@pytest.mark.integration
async def test_clearing_the_print_log_takes_no_print_back(async_client, printer_factory, db_session):
    """The reason the printer counts: tidying statistics must not make a due task look done."""
    printer = await printer_factory(name="Chute D")
    item_id = await _task(async_client, printer.id, "prints", 2)
    await _run(db_session, printer.id, grams=40)
    await _run(db_session, printer.id, grams=40)

    cleared = await async_client.delete("/api/v1/print-log/")
    assert cleared.status_code in (200, 204), cleared.text

    item = await _status(async_client, printer.id, item_id)
    assert (item["count_since_maintenance"], item["is_due"]) == (2, True)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_stop_logged_offline_and_its_real_end_count_once(
    async_client, printer_factory, archive_factory, db_session
):
    """A stop logged while the printer was offline, then the print's real end: one print,
    with the grams of the real end; and a completion reported again adds nothing."""
    from backend.app.models.printer import Printer

    printer = await printer_factory(name="Chute S")
    started = utcnow_naive() - timedelta(minutes=30)
    archive = await archive_factory(printer.id, with_run=False, started_at=started)
    await write_log_entry(
        db_session,
        status="cancelled",
        archive_id=archive.id,
        printer_id=printer.id,
        started_at=started,
        ended_offline=True,
    )
    await db_session.commit()
    for _ in range(2):
        await write_log_entry(
            db_session,
            status="completed",
            archive_id=archive.id,
            printer_id=printer.id,
            started_at=started,
            completed_at=utcnow_naive(),
            filament_used_grams=120.0,
            replaces_offline_stop=True,
        )
        await db_session.commit()

    await db_session.refresh(printer)
    row = await db_session.get(Printer, printer.id)
    assert (row.print_count, row.filament_grams_total) == (1, 120.0)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_skipped_job_and_a_running_print_are_not_counted(printer_factory, db_session):
    from backend.app.models.print_log import RUN_OPEN
    from backend.app.models.printer import Printer

    printer = await printer_factory(name="Chute K")
    await write_log_entry(db_session, status="skipped", printer_id=printer.id, completed_at=utcnow_naive())
    await write_log_entry(db_session, status=RUN_OPEN, printer_id=printer.id, started_at=utcnow_naive())
    await db_session.commit()

    row = await db_session.get(Printer, printer.id)
    await db_session.refresh(row)
    assert (row.print_count, row.filament_grams_total) == (0, 0.0)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_system_task_set_up_after_prints_counts_from_then(async_client, printer_factory, db_session):
    """The printer had printed before its default tasks were set up: they start at 0."""
    printer = await printer_factory(name="Chute E")
    await _run(db_session, printer.id)
    await _run(db_session, printer.id)

    overview = (await async_client.get(f"/api/v1/maintenance/printers/{printer.id}")).json()
    item = overview["maintenance_items"][0]
    await async_client.patch(
        f"/api/v1/maintenance/items/{item['id']}", json={"custom_interval_type": "prints", "custom_interval_hours": 5}
    )

    assert (await _status(async_client, printer.id, item["id"]))["count_since_maintenance"] == 0


@pytest.mark.asyncio
@pytest.mark.integration
async def test_marking_a_filament_task_done_starts_its_grams_again(async_client, printer_factory, db_session):
    printer = await printer_factory(name="Chute F")
    item_id = await _task(async_client, printer.id, "grams", 500)
    await _run(db_session, printer.id, grams=300)

    await async_client.post(f"/api/v1/maintenance/items/{item_id}/perform", json={})
    await _run(db_session, printer.id, grams=25)

    item = await _status(async_client, printer.id, item_id)
    assert (item["count_since_maintenance"], item["count_until_due"]) == (25, 475)
