"""Usage that cost nothing is priced at nothing, not at the default rate (#4011).

A usage cost of 0 -- a spool priced 0 per kg, or a cheap spool whose few grams
round to 0.00 -- counted as "no price", and the archive's grams were charged at
the default rate instead: a cheaper spool could make a print dearer. Only a
missing price falls back to the default rate.
"""

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.archive import PrintArchive
from backend.app.models.print_log import PrintLogEntry
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_usage_history import SpoolUsageHistory

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

START = datetime(2026, 12, 15, 10, 0, 0)


async def _spool(db, cost_per_kg):
    spool = Spool(material="PLA", label_weight=1000, core_weight=250, weight_used=0, cost_per_kg=cost_per_kg)
    db.add(spool)
    await db.commit()
    await db.refresh(spool)
    return spool


async def _print(db, archive_factory, printer_factory, *, grams, cost, usage):
    """An archive priced ``cost`` with one run, and a usage row per
    ``(spool, grams, cost)``."""
    db.add(Settings(key="default_filament_cost", value="25"))
    printer = await printer_factory()
    archive = await archive_factory(
        printer.id,
        status="completed",
        cost=cost,
        filament_used_grams=grams,
        filament_type="PLA",
        started_at=START,
        completed_at=START + timedelta(hours=1),
    )
    rows = []
    for spool, used, row_cost in usage:
        row = SpoolUsageHistory(
            spool_id=spool.id,
            printer_id=printer.id,
            archive_id=archive.id,
            weight_used=used,
            percent_used=1,
            status="completed",
            cost=row_cost,
            created_at=START + timedelta(hours=1, seconds=5),
        )
        db.add(row)
        rows.append(row)
    await db.commit()
    return archive, rows


async def _recalculate(client: AsyncClient):
    response = await client.post("/api/v1/archives/recalculate-costs")
    assert response.status_code == 200, response.text
    return response.json()


async def _fresh(db, model, row_id):
    return (
        await db.execute(select(model).where(model.id == row_id).execution_options(populate_existing=True))
    ).scalar_one()


async def _run_costs(db, archive_id):
    query = select(PrintLogEntry.cost).where(PrintLogEntry.archive_id == archive_id).order_by(PrintLogEntry.id)
    return list((await db.execute(query.execution_options(populate_existing=True))).scalars().all())


async def test_cheap_spools_whose_cost_rounds_to_zero_price_the_print_at_zero(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    """The reported archive, in small: spools at 0.01/kg, each row 0.00, the
    archive at the default rate's 1.02."""
    spools = [await _spool(db_session, 0.01) for _ in range(3)]
    archive, _rows = await _print(
        db_session,
        archive_factory,
        printer_factory,
        grams=13.5,
        cost=1.02,
        usage=[(spool, 4.5, 0.0) for spool in spools],
    )

    await _recalculate(async_client)

    assert (await _fresh(db_session, PrintArchive, archive.id)).cost == 0.0
    assert await _run_costs(db_session, archive.id) == [0.0]


async def test_a_free_spool_recorded_without_a_price_is_repriced_at_zero(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    """A spool priced 0 per kg had its usage recorded with no cost at all."""
    spool = await _spool(db_session, 0.0)
    archive, (row,) = await _print(
        db_session, archive_factory, printer_factory, grams=40.0, cost=1.0, usage=[(spool, 40.0, None)]
    )

    await _recalculate(async_client)

    assert (await _fresh(db_session, SpoolUsageHistory, row.id)).cost == 0.0
    assert (await _fresh(db_session, PrintArchive, archive.id)).cost == 0.0
    assert await _run_costs(db_session, archive.id) == [0.0]


async def test_only_the_unpriced_spools_grams_take_the_default_rate(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    free = await _spool(db_session, 0.0)
    unpriced = await _spool(db_session, None)
    archive, (free_row, unpriced_row) = await _print(
        db_session,
        archive_factory,
        printer_factory,
        grams=20.0,
        cost=0.5,
        usage=[(free, 10.0, None), (unpriced, 10.0, 0.25)],
    )

    await _recalculate(async_client)

    assert (await _fresh(db_session, SpoolUsageHistory, free_row.id)).cost == 0.0
    assert (await _fresh(db_session, SpoolUsageHistory, unpriced_row.id)).cost == 0.25
    # 10 g free + 10 g at 25/kg
    assert (await _fresh(db_session, PrintArchive, archive.id)).cost == 0.25


async def test_editing_the_grams_of_a_free_print_keeps_it_free(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    spool = await _spool(db_session, 0.0)
    archive, _rows = await _print(
        db_session, archive_factory, printer_factory, grams=40.0, cost=0.0, usage=[(spool, 40.0, 0.0)]
    )

    response = await async_client.patch(f"/api/v1/archives/{archive.id}", json={"filament_used_grams": 50})

    assert response.status_code == 200, response.text
    assert response.json()["cost"] == 0.0


async def test_every_run_of_a_free_print_printed_twice_is_repriced_at_zero(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    """Each run logged the archive's default-rate figure: its rows' total of 0
    read as no price. A row's move from None to 0.00 is no difference, so the
    runs need their rows' sum."""
    spool = await _spool(db_session, 0.0)
    archive, _rows = await _print(
        db_session, archive_factory, printer_factory, grams=40.0, cost=1.0, usage=[(spool, 40.0, None)]
    )
    later = START + timedelta(days=1)
    db_session.add(
        PrintLogEntry(
            archive_id=archive.id,
            printer_id=archive.printer_id,
            status="completed",
            started_at=later,
            completed_at=later + timedelta(hours=1),
            filament_used_grams=40.0,
            cost=1.0,
        )
    )
    db_session.add(
        SpoolUsageHistory(
            spool_id=spool.id,
            printer_id=archive.printer_id,
            archive_id=archive.id,
            weight_used=40.0,
            percent_used=4,
            status="completed",
            cost=None,
            created_at=later + timedelta(hours=1, seconds=5),
        )
    )
    await db_session.commit()

    await _recalculate(async_client)

    assert (await _fresh(db_session, PrintArchive, archive.id)).cost == 0.0
    assert await _run_costs(db_session, archive.id) == [0.0, 0.0]


async def test_a_run_priced_at_start_keeps_that_price(
    async_client: AsyncClient, db_session, printer_factory, archive_factory
):
    """Its planned figure covers grams no spool tracked too."""
    spool = await _spool(db_session, 0.0)
    archive, _rows = await _print(
        db_session, archive_factory, printer_factory, grams=40.0, cost=1.0, usage=[(spool, 20.0, None)]
    )
    later = START + timedelta(days=1)
    db_session.add(
        PrintLogEntry(
            archive_id=archive.id,
            printer_id=archive.printer_id,
            status="completed",
            started_at=later,
            completed_at=later + timedelta(hours=1),
            filament_used_grams=40.0,
            cost=0.5,
            planned_cost=0.5,
            planned_grams=40.0,
        )
    )
    db_session.add(
        SpoolUsageHistory(
            spool_id=spool.id,
            printer_id=archive.printer_id,
            archive_id=archive.id,
            weight_used=20.0,
            percent_used=2,
            status="completed",
            cost=None,
            created_at=later + timedelta(hours=1, seconds=5),
        )
    )
    await db_session.commit()

    await _recalculate(async_client)

    assert (await _run_costs(db_session, archive.id))[1] == 0.5


async def test_queueing_a_free_print_without_a_mapping_estimates_nothing(db_session, printer_factory, archive_factory):
    """A model-based or multi-printer job has no spools to price it: it takes
    the archive's cost, and 0.00 is one."""
    from backend.app.services.print_cost_estimate import estimate_queue_source_cost

    db_session.add(Settings(key="default_filament_cost", value="25"))
    printer = await printer_factory()
    archive = await archive_factory(printer.id, status="completed", cost=0.0, filament_used_grams=40.0)
    await db_session.commit()

    assert await estimate_queue_source_cost(db_session, archive=archive) == 0.0
