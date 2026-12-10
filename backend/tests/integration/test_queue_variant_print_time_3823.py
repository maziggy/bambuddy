"""Print time of a queued job with alternatives (#3823).

A job queued with alternatives has no file of its own until a printer picks one
of its versions, so the queue had no time to show for it. Each alternative
stores the time of its own plate; the response now carries it per alternative
and shows the longest as the job's time until a printer takes one. A file on
the row does not mean that: the scheduler writes each version it checks onto
the row, and a job that does not start keeps it.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select


@pytest.fixture
async def timed_file_factory(db_session):
    _counter = [0]

    async def _create(model: str, print_time: int | None):
        from backend.app.models.library import LibraryFile

        _counter[0] += 1
        metadata: dict = {"sliced_for_model": model}
        if print_time is not None:
            metadata["print_time_seconds"] = print_time
        f = LibraryFile(
            filename=f"job_{_counter[0]}.gcode.3mf",
            file_path=f"/test/job_{_counter[0]}.gcode.3mf",
            file_size=100,
            file_type="gcode.3mf",
            file_metadata=metadata,
        )
        db_session.add(f)
        await db_session.commit()
        await db_session.refresh(f)
        return f

    return _create


async def _queue_variants(client: AsyncClient, *file_ids: int):
    return await client.post("/api/v1/queue/", json={"variants": [{"library_file_id": fid} for fid in file_ids]})


async def _queued(client: AsyncClient, item_id: int) -> dict:
    r = await client.get("/api/v1/queue/")
    assert r.status_code == 200
    return next(i for i in r.json() if i["id"] == item_id)


class TestAlternativesPrintTime:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_each_alternative_carries_its_own_time(self, async_client, timed_file_factory, printer_factory):
        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", 32700)
        x1c = await timed_file_factory("X1C", 10800)

        r = await _queue_variants(async_client, h2d.id, x1c.id)
        assert r.status_code == 200

        item = await _queued(async_client, r.json()["id"])
        assert [(v["target_model"], v["print_time_seconds"]) for v in item["variants"]] == [
            ("H2D", 32700),
            ("X1C", 10800),
        ]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_job_shows_the_longest_until_a_printer_picks_one(
        self, async_client, timed_file_factory, printer_factory
    ):
        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        # The shorter one first, so the longest is not simply the first.
        x1c = await timed_file_factory("X1C", 10800)
        h2d = await timed_file_factory("H2D", 32700)

        r = await _queue_variants(async_client, x1c.id, h2d.id)
        assert (await _queued(async_client, r.json()["id"]))["print_time_seconds"] == 32700

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_checked_version_s_file_without_a_printer_still_shows_the_longest(
        self, async_client, db_session, timed_file_factory, printer_factory
    ):
        """The scheduler writes each version it checks against a printer onto
        the row, and a job that does not start keeps that file: no pick."""
        from backend.app.models.print_queue import PrintQueueItem

        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", 32700)
        x1c = await timed_file_factory("X1C", 10800)
        item_id = (await _queue_variants(async_client, h2d.id, x1c.id)).json()["id"]

        # What a pass leaves when the X1C version was checked last and no
        # printer took the job.
        item = (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
        item.library_file_id = x1c.id
        item.target_model = "X1C"
        await db_session.commit()

        assert (await _queued(async_client, item_id))["print_time_seconds"] == 32700

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_the_taken_file_s_time_takes_over(
        self, async_client, db_session, timed_file_factory, printer_factory
    ):
        from backend.app.models.print_queue import PrintQueueItem

        await printer_factory(model="H2D")
        x1c_printer = await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", 32700)
        x1c = await timed_file_factory("X1C", 10800)
        item_id = (await _queue_variants(async_client, h2d.id, x1c.id)).json()["id"]

        # What the scheduler writes when an X1C takes the X1C version.
        item = (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
        item.library_file_id = x1c.id
        item.target_model = "X1C"
        item.printer_id = x1c_printer.id
        await db_session.commit()

        assert (await _queued(async_client, item_id))["print_time_seconds"] == 10800

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_alternative_without_a_time_does_not_hide_the_others(
        self, async_client, timed_file_factory, printer_factory
    ):
        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", None)
        x1c = await timed_file_factory("X1C", 10800)

        item = await _queued(async_client, (await _queue_variants(async_client, h2d.id, x1c.id)).json()["id"])
        assert item["print_time_seconds"] == 10800
        assert [v["print_time_seconds"] for v in item["variants"]] == [None, 10800]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_no_time_when_no_alternative_has_one(self, async_client, timed_file_factory, printer_factory):
        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", None)
        x1c = await timed_file_factory("X1C", None)

        item = await _queued(async_client, (await _queue_variants(async_client, h2d.id, x1c.id)).json()["id"])
        assert item["print_time_seconds"] is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_version_in_the_trash_counts_for_no_time(
        self, async_client, db_session, timed_file_factory, printer_factory
    ):
        """It never prints, so the job is not "up to" its time."""
        from datetime import datetime

        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", 32700)
        x1c = await timed_file_factory("X1C", 10800)
        item_id = (await _queue_variants(async_client, h2d.id, x1c.id)).json()["id"]
        h2d.deleted_at = datetime(2026, 1, 1)
        await db_session.commit()

        item = await _queued(async_client, item_id)
        assert item["print_time_seconds"] == 10800
        assert [v["file_available"] for v in item["variants"]] == [False, True]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_every_version_in_the_trash_leaves_no_time(
        self, async_client, db_session, timed_file_factory, printer_factory
    ):
        from datetime import datetime

        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", 32700)
        x1c = await timed_file_factory("X1C", 10800)
        item_id = (await _queue_variants(async_client, h2d.id, x1c.id)).json()["id"]
        h2d.deleted_at = x1c.deleted_at = datetime(2026, 1, 1)
        await db_session.commit()

        item = await _queued(async_client, item_id)
        assert item["print_time_seconds"] is None
        assert [v["file_available"] for v in item["variants"]] == [False, False]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_version_of_0_seconds_has_no_time(
        self, async_client, db_session, timed_file_factory, printer_factory
    ):
        from backend.app.models.print_queue import PrintQueueVariant

        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        h2d = await timed_file_factory("H2D", 32700)
        x1c = await timed_file_factory("X1C", 10800)
        item_id = (await _queue_variants(async_client, h2d.id, x1c.id)).json()["id"]
        # A time the slicer reported as 0 (or less) says nothing.
        versions = {
            v.library_file_id: v
            for v in (
                await db_session.execute(select(PrintQueueVariant).where(PrintQueueVariant.queue_item_id == item_id))
            ).scalars()
        }
        versions[h2d.id].print_time_seconds = -1
        await db_session.commit()
        assert (await _queued(async_client, item_id))["print_time_seconds"] == 10800

        versions[x1c.id].print_time_seconds = 0
        await db_session.commit()
        assert (await _queued(async_client, item_id))["print_time_seconds"] is None


class TestOrderTotals:
    """An order adds up the time its queue rows show (#3823): a job with
    alternatives no printer has taken counts its longest version, not the
    shortest one stored on the row."""

    async def _order_of_three(self, async_client, timed_file_factory, printer_factory):
        await printer_factory(model="H2D")
        await printer_factory(model="X1C")
        x1c = await timed_file_factory("X1C", 2 * 3600)
        h2d = await timed_file_factory("H2D", 5 * 3600)
        r = await async_client.post(
            "/api/v1/queue/",
            json={"variants": [{"library_file_id": x1c.id}, {"library_file_id": h2d.id}], "quantity": 3},
        )
        assert r.status_code == 200
        batch_id = r.json()["batch_id"]
        assert batch_id is not None
        return batch_id, x1c, h2d

    async def _order(self, async_client, batch_id):
        r = await async_client.get(f"/api/v1/queue/batches/{batch_id}")
        assert r.status_code == 200
        return r.json()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_order_of_waiting_jobs_adds_up_their_longest_versions(
        self, async_client, timed_file_factory, printer_factory
    ):
        batch_id, _, _ = await self._order_of_three(async_client, timed_file_factory, printer_factory)

        order = await self._order(async_client, batch_id)
        rows = [i for i in (await async_client.get("/api/v1/queue/")).json() if i["batch_id"] == batch_id]
        assert [i["print_time_seconds"] for i in rows] == [5 * 3600] * 3
        # The same as the rows: 15 h, not the 6 h of the stored shortest.
        assert order["print_time_seconds"] == sum(i["print_time_seconds"] for i in rows) == 15 * 3600
        assert sum(p["print_time_seconds"] for p in order["plates"]) == 15 * 3600

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_taken_job_counts_the_version_it_runs(
        self, async_client, db_session, timed_file_factory, printer_factory
    ):
        from backend.app.models.print_queue import PrintQueueItem

        batch_id, x1c, _ = await self._order_of_three(async_client, timed_file_factory, printer_factory)
        x1c_printer = (await async_client.get("/api/v1/printers/")).json()
        x1c_printer_id = next(p["id"] for p in x1c_printer if p["model"] == "X1C")

        # What the scheduler writes when an X1C takes the X1C version of one job.
        item = (
            (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.batch_id == batch_id)))
            .scalars()
            .first()
        )
        item.library_file_id = x1c.id
        item.target_model = "X1C"
        item.printer_id = x1c_printer_id
        item.print_time_seconds = 2 * 3600
        await db_session.commit()

        assert (await self._order(async_client, batch_id))["print_time_seconds"] == (2 + 5 + 5) * 3600

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_version_in_the_trash_does_not_count_toward_the_order(
        self, async_client, db_session, timed_file_factory, printer_factory
    ):
        from datetime import datetime

        batch_id, _, h2d = await self._order_of_three(async_client, timed_file_factory, printer_factory)
        h2d.deleted_at = datetime(2026, 1, 1)
        await db_session.commit()

        assert (await self._order(async_client, batch_id))["print_time_seconds"] == 3 * 2 * 3600
