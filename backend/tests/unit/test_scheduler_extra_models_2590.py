"""The scheduler offers a job to each model it may run on (#2590).

An X1C-sliced job with P1S as a more model goes to whichever printer of the
two models is free. The same file is tried per model, each against the
cross-model gate, so a stored model outside the family is never sent.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import PrintScheduler, _candidates_for, _could_take_printer
from backend.tests.unit.test_scheduler_cross_model_variants import _finder_for, _get_item, _run_check_queue


def _item(extra=None, sliced_for="X1C"):
    return SimpleNamespace(
        variants=[],
        target_model="X1C",
        extra_models=extra or [],
        archive=None,
        archive_id=None,
        library_file_id=7,
        library_file=SimpleNamespace(file_metadata={"sliced_for_model": sliced_for}),
        required_filament_types=None,
        required_plate_type=None,
        filament_overrides=None,
        plate_id=None,
    )


def test_each_more_model_is_a_candidate_after_the_target():
    candidates = _candidates_for(_item(["P1S", "P1P"]))

    assert [c.target_model for c in candidates] == ["X1C", "P1S", "P1P"]
    assert all(c.variant is None and c.sliced_for == "X1C" for c in candidates)


def test_a_stored_model_outside_the_family_is_not_offered():
    """A row written past the queue routes; with a file that does not say its
    model, the cross-model gate alone would let the H2D through."""
    candidates = _candidates_for(_item(["H2D", "P1S"], sliced_for=None))

    assert [c.target_model for c in candidates] == ["X1C", "P1S"]


def test_a_more_model_printer_counts_as_wanted_by_the_job():
    """The SJF starvation guard sees the job competing for a P1S too."""
    item = PrintQueueItem(printer_id=None, target_model="X1C", extra_target_models=json.dumps(["P1S"]))
    item.variants = []

    assert _could_take_printer(item, 5, "P1S")
    assert not _could_take_printer(item, 5, "P1P")


def test_an_unreadable_list_reads_as_none():
    assert PrintQueueItem(extra_target_models="not json").extra_models == []
    assert PrintQueueItem(extra_target_models='{"a": 1}').extra_models == []


@pytest.fixture
async def farm_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        for pid, model in ((1, "X1C"), (2, "P1S")):
            db.add(
                Printer(
                    id=pid,
                    name=f"{model}-1",
                    serial_number=f"{model}0001",
                    ip_address=f"10.0.0.{pid}",
                    access_code="x",
                    model=model,
                    is_active=True,
                )
            )
        await db.commit()
    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


async def _add_job(ctx, extra):
    async with ctx.session_maker() as db:
        lib = LibraryFile(
            filename="job.gcode.3mf",
            file_path="/library/job.gcode.3mf",
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": "X1C"},
        )
        db.add(lib)
        await db.flush()
        item = PrintQueueItem(
            status="pending",
            position=1,
            target_model="X1C",
            extra_target_models=json.dumps(extra) if extra else None,
            library_file_id=lib.id,
        )
        db.add(item)
        await db.commit()
        return item.id


@pytest.mark.asyncio
async def test_a_free_printer_of_a_more_model_takes_the_job(farm_db):
    item_id = await _add_job(farm_db, ["P1S"])

    await _run_check_queue(farm_db, PrintScheduler(), _finder_for({"P1S": 2}))

    item = await _get_item(farm_db, item_id)
    assert item.printer_id == 2
    assert item.waiting_reason is None


@pytest.mark.asyncio
async def test_without_more_models_the_job_waits_for_its_own_model(farm_db):
    item_id = await _add_job(farm_db, None)

    await _run_check_queue(farm_db, PrintScheduler(), _finder_for({"P1S": 2}))

    item = await _get_item(farm_db, item_id)
    assert item.printer_id is None
    assert item.waiting_reason == "No idle X1C printer"


@pytest.mark.asyncio
async def test_the_waiting_job_names_every_model(farm_db):
    item_id = await _add_job(farm_db, ["P1S"])
    waiting = AsyncMock()

    await _run_check_queue(farm_db, PrintScheduler(), _finder_for({}), waiting_notification=waiting)

    item = await _get_item(farm_db, item_id)
    assert item.printer_id is None
    assert item.waiting_reason == "X1C: No idle X1C printer; P1S: No idle P1S printer"
    assert waiting.await_args.kwargs["target_model"] == "X1C or P1S"


@pytest.mark.asyncio
async def test_new_models_while_a_pass_waits_count_as_an_edit(farm_db):
    """A pass that waited (a printer powering on) must not send the job to a
    model the user has since taken off it."""
    from sqlalchemy import update

    from backend.app.services.print_scheduler import _edited_since_loaded

    item_id = await _add_job(farm_db, ["P1S"])
    async with farm_db.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
        assert not await _edited_since_loaded(db, item)
        async with farm_db.session_maker() as edit_db:
            await edit_db.execute(
                update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(extra_target_models=None)
            )
            await edit_db.commit()
        assert await _edited_since_loaded(db, item)
