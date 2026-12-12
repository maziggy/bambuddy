"""Maintenance logged after the fact (#3923): a reset at a past time, with the
printer's counters at that time estimated from the print log."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _aware(naive_utc: datetime) -> str:
    return naive_utc.replace(tzinfo=timezone.utc).isoformat()


async def _item(async_client: AsyncClient, printer_id: int, interval_type: str = "hours") -> dict:
    overview = (await async_client.get(f"/api/v1/maintenance/printers/{printer_id}")).json()
    item = next(i for i in overview["maintenance_items"] if i["interval_type"] == "hours")
    if interval_type != "hours":
        await async_client.patch(
            f"/api/v1/maintenance/items/{item['id']}",
            json={"custom_interval_type": interval_type, "custom_interval_hours": 10},
        )
    return item


async def _add_run(
    db_session, printer_id: int, started_at: datetime, hours: float, grams: float = 0.0, status: str = "completed"
):
    from backend.app.models.print_log import PrintLogEntry

    db_session.add(
        PrintLogEntry(
            printer_id=printer_id,
            status=status,
            started_at=started_at,
            completed_at=started_at + timedelta(hours=hours),
            duration_seconds=int(hours * 3600),
            filament_used_grams=grams,
        )
    )
    await db_session.commit()


@pytest.fixture
async def busy_printer(printer_factory, db_session):
    """A printer at 100 h, 40 prints and 2000 g, with three runs in the last 10 days
    (2 h/50 g, 3 h/80 g failed, 4 h/120 g) and a skipped job that never printed."""
    printer = await printer_factory(
        name="Backdate Printer", runtime_seconds=100 * 3600, print_count=40, filament_grams_total=2000.0
    )
    now = _utcnow()
    await _add_run(db_session, printer.id, now - timedelta(days=9), 2, 50)
    await _add_run(db_session, printer.id, now - timedelta(days=5), 3, 80, status="failed")
    await _add_run(db_session, printer.id, now - timedelta(days=1), 4, 120)
    await _add_run(db_session, printer.id, now - timedelta(days=1), 1, 0, status="skipped")
    return printer


class TestCountersAt:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_subtracts_counted_runs_after_the_moment(self, async_client: AsyncClient, busy_printer):
        at = _aware(_utcnow() - timedelta(days=6))
        response = await async_client.get(
            f"/api/v1/maintenance/printers/{busy_printer.id}/counters-at", params={"at": at}
        )
        assert response.status_code == 200
        data = response.json()
        # The failed and completed runs after it count, the skipped job does not.
        assert data["hours"] == pytest.approx(93)
        assert data["prints"] == 38
        assert data["grams"] == pytest.approx(1800)
        assert (data["current_hours"], data["current_prints"], data["current_grams"]) == (100, 40, 2000)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_counts_only_the_part_of_a_straddling_run(
        self, async_client: AsyncClient, printer_factory, db_session
    ):
        printer = await printer_factory(
            name="Straddle Printer", runtime_seconds=50 * 3600, print_count=5, filament_grams_total=500.0
        )
        start = _utcnow() - timedelta(days=2)
        await _add_run(db_session, printer.id, start, 4, 100)
        data = (
            await async_client.get(
                f"/api/v1/maintenance/printers/{printer.id}/counters-at",
                params={"at": _aware(start + timedelta(hours=1))},
            )
        ).json()
        assert data["hours"] == pytest.approx(47)
        assert data["prints"] == 4
        assert data["grams"] == pytest.approx(425)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_never_below_zero(self, async_client: AsyncClient, printer_factory, db_session):
        printer = await printer_factory(name="Fresh Counter", runtime_seconds=3600)
        await _add_run(db_session, printer.id, _utcnow() - timedelta(days=3), 5, 300)
        data = (
            await async_client.get(
                f"/api/v1/maintenance/printers/{printer.id}/counters-at",
                params={"at": _aware(_utcnow() - timedelta(days=4))},
            )
        ).json()
        assert (data["hours"], data["prints"], data["grams"]) == (0, 0, 0)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_needs_a_time_zone(self, async_client: AsyncClient, busy_printer):
        response = await async_client.get(
            f"/api/v1/maintenance/printers/{busy_printer.id}/counters-at",
            params={"at": (_utcnow() - timedelta(days=1)).isoformat()},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_unknown_printer(self, async_client: AsyncClient):
        response = await async_client.get(
            "/api/v1/maintenance/printers/99999/counters-at", params={"at": _aware(_utcnow())}
        )
        assert response.status_code == 404


class TestBackdatedPerform:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_plain_reset_is_unchanged(self, async_client: AsyncClient, busy_printer):
        item = await _item(async_client, busy_printer.id)
        data = (await async_client.post(f"/api/v1/maintenance/items/{item['id']}/perform", json={})).json()
        assert data["hours_since_maintenance"] == pytest.approx(0)
        assert data["is_due"] is False
        log = (await async_client.get(f"/api/v1/maintenance/printers/{busy_printer.id}/log")).json()
        assert log["items"][0]["recorded_at"] is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_past_date_estimates_all_three_counters(self, async_client: AsyncClient, busy_printer):
        item = await _item(async_client, busy_printer.id)
        when = _utcnow() - timedelta(days=6)
        response = await async_client.post(
            f"/api/v1/maintenance/items/{item['id']}/perform",
            json={"performed_at": _aware(when), "notes": "Forgot to log it"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["hours_since_maintenance"] == pytest.approx(7)

        # Stored whatever the task counts, so switching it to prints or grams
        # counts from the same reset.
        for interval_type, since in (("prints", 2), ("grams", 200)):
            await async_client.patch(
                f"/api/v1/maintenance/items/{item['id']}", json={"custom_interval_type": interval_type}
            )
            overview = (await async_client.get(f"/api/v1/maintenance/printers/{busy_printer.id}")).json()
            status = next(i for i in overview["maintenance_items"] if i["id"] == item["id"])
            assert status["count_since_maintenance"] == pytest.approx(since)

        log = (await async_client.get(f"/api/v1/maintenance/printers/{busy_printer.id}/log")).json()
        entry = log["items"][0]
        assert entry["hours_at_maintenance"] == pytest.approx(93)
        assert entry["notes"] == "Forgot to log it"
        performed = datetime.fromisoformat(entry["performed_at"].rstrip("Z"))
        assert abs((performed - when).total_seconds()) < 1
        recorded = datetime.fromisoformat(entry["recorded_at"].rstrip("Z"))
        assert abs((recorded - _utcnow()).total_seconds()) < 60

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_given_values_win_over_the_estimate(self, async_client: AsyncClient, busy_printer):
        item = await _item(async_client, busy_printer.id, "prints")
        data = (
            await async_client.post(
                f"/api/v1/maintenance/items/{item['id']}/perform",
                json={"performed_at": _aware(_utcnow() - timedelta(days=6)), "prints_at_maintenance": 35},
            )
        ).json()
        assert data["count_since_maintenance"] == pytest.approx(5)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_time_within_the_clock_skew_is_now(self, async_client: AsyncClient, busy_printer):
        item = await _item(async_client, busy_printer.id)
        response = await async_client.post(
            f"/api/v1/maintenance/items/{item['id']}/perform",
            json={"performed_at": _aware(_utcnow() + timedelta(minutes=2))},
        )
        assert response.status_code == 200
        log = (await async_client.get(f"/api/v1/maintenance/printers/{busy_printer.id}/log")).json()
        assert log["items"][0]["recorded_at"] is None
        assert log["items"][0]["hours_at_maintenance"] == pytest.approx(100)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_backdated_status_can_already_be_due(self, async_client: AsyncClient, busy_printer):
        item = await _item(async_client, busy_printer.id)
        await async_client.patch(f"/api/v1/maintenance/items/{item['id']}", json={"custom_interval_hours": 5})
        data = (
            await async_client.post(
                f"/api/v1/maintenance/items/{item['id']}/perform",
                json={"performed_at": _aware(_utcnow() - timedelta(days=6))},
            )
        ).json()
        assert data["is_due"] is True

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_older_entry_logs_without_moving_the_counter_or_messaging(
        self, async_client: AsyncClient, busy_printer
    ):
        item = await _item(async_client, busy_printer.id)
        url = f"/api/v1/maintenance/items/{item['id']}/perform"
        with patch(
            "backend.app.services.mqtt_relay.mqtt_relay.on_maintenance_reset", new_callable=AsyncMock
        ) as reset_message:
            await async_client.post(url, json={"performed_at": _aware(_utcnow() - timedelta(days=2))})
            assert reset_message.await_count == 1
            data = (await async_client.post(url, json={"performed_at": _aware(_utcnow() - timedelta(days=8))})).json()
            assert reset_message.await_count == 1

        # Still counted from the newer reset (2 days ago: only the 4 h run since).
        assert data["hours_since_maintenance"] == pytest.approx(4)
        history = (await async_client.get(f"/api/v1/maintenance/items/{item['id']}/history")).json()
        assert len(history) == 2

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_future_date_is_refused(self, async_client: AsyncClient, busy_printer):
        item = await _item(async_client, busy_printer.id)
        response = await async_client.post(
            f"/api/v1/maintenance/items/{item['id']}/perform",
            json={"performed_at": _aware(_utcnow() + timedelta(hours=1))},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_time_without_a_zone_is_refused(self, async_client: AsyncClient, busy_printer):
        item = await _item(async_client, busy_printer.id)
        response = await async_client.post(
            f"/api/v1/maintenance/items/{item['id']}/perform",
            json={"performed_at": (_utcnow() - timedelta(days=1)).isoformat()},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        "field,value", [("hours_at_maintenance", 150), ("prints_at_maintenance", 41), ("grams_at_maintenance", 2500)]
    )
    async def test_values_above_current_are_refused(self, async_client: AsyncClient, busy_printer, field, value):
        item = await _item(async_client, busy_printer.id)
        response = await async_client.post(f"/api/v1/maintenance/items/{item['id']}/perform", json={field: value})
        assert response.status_code == 422


class TestBackdatedExport:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_csv_shows_when_it_was_recorded(self, async_client: AsyncClient, busy_printer):
        import csv
        import io

        item = await _item(async_client, busy_printer.id)
        await async_client.post(
            f"/api/v1/maintenance/items/{item['id']}/perform",
            json={"performed_at": _aware(_utcnow() - timedelta(days=3))},
        )
        response = await async_client.get(f"/api/v1/maintenance/printers/{busy_printer.id}/log/export")
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        assert rows[0][-1] == "Recorded at (UTC)"
        assert rows[1][-1].endswith("Z")
        assert rows[1][-1] > rows[1][0]
