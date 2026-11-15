"""Cross-model queue items — one job, several sliced files (#671).

The reporter has an H2S and an H2C and does not care which one runs the job.
He slices it twice; both slices become variants of a single queue item, and the
scheduler takes the first whose model has an idle printer.

The design constraint that shapes everything here: the many-to-many must never
escape the selection loop. Once a candidate wins, its file and settings are
folded onto the queue row, so the upload, archive creation, print history and
reprint paths keep seeing an ordinary single-file item. These tests assert both
halves — that the right candidate is picked, and that the row afterwards looks
like it was queued for that file all along.
"""

from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services.library_trash import delete_dependent_variants
from backend.app.services.print_scheduler import (
    FilamentScopeHold,
    PrintScheduler,
    _candidate_model_label,
    _candidates_for,
    _collapse_waiting_reasons,
    _sjf_print_time,
    _sjf_print_time_sql,
)

# ---------------------------------------------------------------------------
# Candidate ordering — pure
# ---------------------------------------------------------------------------


def _fake_variant(*, vid, position, model, attempts=0, trashed=False, file_missing=False):
    return SimpleNamespace(
        id=vid,
        position=position,
        target_model=model,
        attempt_count=attempts,
        library_file=None
        if file_missing
        else SimpleNamespace(
            file_metadata={"sliced_for_model": model},
            deleted_at="2026-01-01" if trashed else None,
        ),
        required_filament_types=None,
        filament_overrides=None,
        plate_id=None,
        required_plate_type=None,
    )


def _fake_item(variants):
    return SimpleNamespace(
        variants=variants,
        target_model=None,
        archive=None,
        archive_id=None,
        library_file=None,
        library_file_id=None,
        required_filament_types=None,
        filament_overrides=None,
        plate_id=None,
        required_plate_type=None,
    )


def test_no_variants_yields_the_items_own_columns():
    """The pre-#671 path must be provably unchanged: one candidate, built from
    the item itself."""
    item = SimpleNamespace(
        variants=[],
        target_model="H2D",
        extra_models=[],
        archive=None,
        archive_id=None,
        library_file_id=7,
        library_file=SimpleNamespace(file_metadata={"sliced_for_model": "H2D"}),
        required_filament_types='["PLA"]',
        filament_overrides=None,
        plate_id=None,
        required_plate_type="smooth_pei",
    )
    candidates = _candidates_for(item)
    assert len(candidates) == 1
    assert candidates[0].target_model == "H2D"
    assert candidates[0].sliced_for == "H2D"
    assert candidates[0].required_filament_types == '["PLA"]'
    assert candidates[0].required_plate_type == "smooth_pei"
    assert candidates[0].variant is None


def test_variants_come_back_in_user_priority_order():
    item = _fake_item(
        [
            _fake_variant(vid=2, position=1, model="H2C"),
            _fake_variant(vid=1, position=0, model="H2S"),
        ]
    )
    assert [c.target_model for c in _candidates_for(item)] == ["H2S", "H2C"]


def test_least_attempted_candidate_is_tried_first():
    """A printer that accepts the file and never starts must not eat the item's
    whole retry budget — the alternative gets the next lap."""
    item = _fake_item(
        [
            _fake_variant(vid=1, position=0, model="H2S", attempts=1),
            _fake_variant(vid=2, position=1, model="H2C", attempts=0),
        ]
    )
    assert [c.target_model for c in _candidates_for(item)] == ["H2C", "H2S"]


def test_trashed_candidate_is_skipped():
    """Library deletes are soft: the row survives with deleted_at set, which no
    foreign key can express. Dispatching a file the user put in the bin would be
    a genuine surprise."""
    item = _fake_item(
        [
            _fake_variant(vid=1, position=0, model="H2S", trashed=True),
            _fake_variant(vid=2, position=1, model="H2C"),
        ]
    )
    assert [c.target_model for c in _candidates_for(item)] == ["H2C"]


def test_orphaned_candidate_is_skipped():
    """SQLite runs with PRAGMA foreign_keys off, so a hard delete can leave a
    candidate row pointing at nothing."""
    item = _fake_item(
        [
            _fake_variant(vid=1, position=0, model="H2S", file_missing=True),
            _fake_variant(vid=2, position=1, model="H2C"),
        ]
    )
    assert [c.target_model for c in _candidates_for(item)] == ["H2C"]


def test_item_with_no_usable_candidates_yields_none():
    item = _fake_item([_fake_variant(vid=1, position=0, model="H2S", trashed=True)])
    assert _candidates_for(item) == []


def test_equal_attempts_fall_back_to_priority():
    """Once every candidate has failed equally often they cycle in the user's
    order, so the item still reaches its DISPATCH_MAX_ATTEMPTS ceiling."""
    item = _fake_item(
        [
            _fake_variant(vid=1, position=0, model="H2S", attempts=2),
            _fake_variant(vid=2, position=1, model="H2C", attempts=2),
        ]
    )
    assert [c.target_model for c in _candidates_for(item)] == ["H2S", "H2C"]


# ---------------------------------------------------------------------------
# Waiting reasons — pure
# ---------------------------------------------------------------------------


def test_single_candidate_reason_is_unprefixed():
    """One candidate means the card already shows the model; prefixing it would
    just be noise."""
    assert _collapse_waiting_reasons([("H2D", "Busy: H2D-1 (Printing)")]) == "Busy: H2D-1 (Printing)"


def test_identical_reasons_collapse_to_one_clause():
    collapsed = _collapse_waiting_reasons([("H2S", "Busy: shared-1 (Printing)"), ("H2C", "Busy: shared-1 (Printing)")])
    assert collapsed == "Busy: shared-1 (Printing)"


def test_all_busy_stays_busy_only_so_no_notification_fires():
    """Two models busy on differently-named printers still has to read as
    busy-only. Labelling the clauses would make every pass over a cross-model
    item look like it needs the user, when it just needs a printer to finish."""
    scheduler = PrintScheduler()
    collapsed = _collapse_waiting_reasons([("H2S", "Busy: H2S-1 (Printing)"), ("H2C", "Busy: H2C-1 (Printing)")])
    assert collapsed == "Busy: H2S-1 (Printing) | Busy: H2C-1 (Printing)"
    assert scheduler._is_busy_only(collapsed)


def test_differing_reasons_are_labelled_by_model():
    collapsed = _collapse_waiting_reasons([("H2S", "No PETG loaded"), ("H2C", "Busy: H2C-1 (Printing)")])
    assert collapsed == "H2S: No PETG loaded; H2C: Busy: H2C-1 (Printing)"
    assert not PrintScheduler._is_busy_only(collapsed), "a real blocker must still notify"


def test_empty_reasons_are_dropped():
    assert _collapse_waiting_reasons([("H2S", "")]) is None
    assert _collapse_waiting_reasons([]) is None


def test_model_label_names_every_candidate():
    item = _fake_item(
        [
            _fake_variant(vid=1, position=0, model="H2S"),
            _fake_variant(vid=2, position=1, model="H2C"),
        ]
    )
    assert _candidate_model_label(_candidates_for(item)) == "H2S or H2C"


# ---------------------------------------------------------------------------
# Scheduler behaviour
# ---------------------------------------------------------------------------


@pytest.fixture
async def queue_db():
    """In-memory DB with one H2S and one H2C."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async with session_maker() as db:
        db.add_all(
            [
                Printer(
                    id=1,
                    name="H2S-1",
                    serial_number="H2S0001",
                    ip_address="10.0.0.1",
                    access_code="x",
                    model="H2S",
                    is_active=True,
                ),
                Printer(
                    id=2,
                    name="H2C-1",
                    serial_number="H2C0001",
                    ip_address="10.0.0.2",
                    access_code="x",
                    model="H2C",
                    is_active=True,
                ),
            ]
        )
        await db.commit()

    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


async def _add_variant_item(ctx, specs):
    """Seed one pending queue item with a variant per (model, overrides) spec."""
    async with ctx.session_maker() as db:
        # As queueing does: Shortest Job First orders the job by its shortest
        # version until a printer takes one.
        estimates = [spec["print_time_seconds"] for spec in specs if spec.get("print_time_seconds")]
        item = PrintQueueItem(
            status="pending",
            position=1,
            target_model=specs[0]["model"],
            print_time_seconds=min(estimates) if estimates else None,
        )
        db.add(item)
        await db.flush()

        for position, spec in enumerate(specs):
            lib = LibraryFile(
                filename=f"job_{spec['model']}.gcode.3mf",
                file_path=f"/library/job_{spec['model']}.gcode.3mf",
                file_size=10,
                file_type="gcode.3mf",
                file_metadata={"sliced_for_model": spec.get("sliced_for", spec["model"])},
                # A version whose file is in the trash never prints.
                deleted_at=datetime(2026, 1, 1) if spec.get("trashed") else None,
            )
            db.add(lib)
            await db.flush()
            db.add(
                PrintQueueVariant(
                    queue_item_id=item.id,
                    position=position,
                    library_file_id=lib.id,
                    target_model=spec["model"],
                    plate_id=spec.get("plate_id"),
                    ams_mapping=spec.get("ams_mapping"),
                    nozzle_mapping=spec.get("nozzle_mapping"),
                    print_time_seconds=spec.get("print_time_seconds"),
                    attempt_count=spec.get("attempts", 0),
                    clears_plate=spec.get("clears_plate", False),
                )
            )
        await db.commit()
        return item.id


async def _run_check_queue(ctx, scheduler, finder, waiting_notification=None, mapping_result=None):
    patches = [
        patch("backend.app.services.print_scheduler.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch(
            "backend.app.services.notification_service.notification_service.on_queue_job_waiting",
            waiting_notification or AsyncMock(),
        ),
        patch(
            "backend.app.services.notification_service.notification_service.on_queue_job_assigned",
            AsyncMock(),
        ),
        patch.object(scheduler, "_find_idle_printer_for_model", finder),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
        # Selection is what's under test — keep AMS recomputation and the
        # filament-deficit probe out of the way, and never actually dispatch.
        # None is the mapping-resolved answer; a bare AsyncMock returns a truthy
        # sentinel, which the unmappable guard (#2771) reads as "this job can
        # never print" and fails the item on.
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=mapping_result)),
        patch.object(scheduler, "_block_on_filament_deficit", AsyncMock(return_value=False)),
        patch.object(scheduler, "_launch_uploads", MagicMock()),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return await scheduler.check_queue()


async def _sjf_key(ctx, item_id):
    """The time the queue query orders this job by under Shortest Job First."""
    async with ctx.session_maker() as db:
        return (await db.execute(select(_sjf_print_time_sql()).where(PrintQueueItem.id == item_id))).scalar_one()


async def _get_item(ctx, item_id):
    async with ctx.session_maker() as db:
        return (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()


def _finder_for(available: dict[str, int]):
    """Matcher that offers a printer only for the listed models."""

    async def _find(db, model, exclude_ids, *args, **kwargs):
        # A printer taken earlier in the pass is excluded, as by the real matcher.
        if model in available and available[model] not in exclude_ids:
            return available[model], None
        return None, f"No idle {model} printer"

    return AsyncMock(side_effect=_find)


@pytest.mark.asyncio
async def test_first_matching_variant_wins_and_is_folded_onto_the_row(queue_db):
    """The H2C is free, the H2S is not — the item runs the H2C slice, and every
    downstream consumer sees a plain single-file item pointing at it."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "plate_id": 1, "ams_mapping": "[1]", "print_time_seconds": 900},
            {
                "model": "H2C",
                "plate_id": 3,
                "ams_mapping": "[4, 5]",
                "nozzle_mapping": "[0, 1]",
                "print_time_seconds": 1200,
            },
        ],
    )
    scheduler = PrintScheduler()

    await _run_check_queue(queue_db, scheduler, _finder_for({"H2C": 2}))

    item = await _get_item(queue_db, item_id)
    assert item.printer_id == 2, "assigned to the H2C"
    assert item.target_model == "H2C"
    assert item.plate_id == 3
    # A variant's mapping was not made for H2C-1; it is matched on the printer (#3239).
    assert item.ams_mapping is None
    assert item.nozzle_mapping == "[0, 1]"
    assert item.print_time_seconds == 1200, "the estimate now describes what will actually run"
    assert await _sjf_key(queue_db, item_id) == 1200, "taken: it orders by what runs"
    assert item.waiting_reason is None
    assert item.archive_id is None

    async with queue_db.session_maker() as db:
        chosen = (
            await db.execute(select(PrintQueueVariant).where(PrintQueueVariant.target_model == "H2C"))
        ).scalar_one()
        assert item.library_file_id == chosen.library_file_id


@pytest.mark.asyncio
async def test_a_checked_but_waiting_job_keeps_its_shortest_time(queue_db):
    """Checking a version against a printer folds its file onto the row, and a
    job that does not start keeps it. Its time must not follow: Shortest Job
    First would order it by whichever version was checked last, not the
    shortest, and the queue page, which orders it by the shortest, would
    disagree with the scheduler."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    scheduler = PrintScheduler()

    async def _find(db, model, exclude_ids, *args, **kwargs):
        # Each printer of the model has its filament checked, which is what
        # folds the version's file onto the row; none has enough.
        await kwargs["is_short"]({"H2S": 1, "H2C": 2}[model])
        return None, f"Not enough filament on {model}"

    with patch.object(scheduler, "_filament_short_on", AsyncMock(return_value=True)):
        await _run_check_queue(queue_db, scheduler, AsyncMock(side_effect=_find))

    item = await _get_item(queue_db, item_id)
    assert item.printer_id is None
    async with queue_db.session_maker() as db:
        checked_last = (
            await db.execute(select(PrintQueueVariant).where(PrintQueueVariant.target_model == "H2C"))
        ).scalar_one()
    assert item.library_file_id == checked_last.library_file_id, "the H2C version was checked last"
    assert item.print_time_seconds == 900, "still ordered by its shortest version"


@pytest.mark.asyncio
async def test_a_job_given_back_by_its_printer_orders_by_its_shortest_time_again(queue_db):
    """A printer that takes the job and then gives it back (upload refused,
    plate changer empty) returns it to the pool, where any version may run."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    async with queue_db.session_maker() as db:
        item = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
        item.printer_id = 2
        item.print_time_seconds = 1200
        await db.commit()
        assert await PrintScheduler._release_model_assignment(db, item, 2)

    item = await _get_item(queue_db, item_id)
    assert item.printer_id is None
    assert await _sjf_key(queue_db, item_id) == 900


async def _taken_then_given_back(queue_db, scheduler, *extra_patches, mapping_result=None):
    """The H2C (1200) is the only free printer, so the pass takes the H2C
    version; the patches make the pass give the job back. The finder offers it
    without checking filament, so nothing else folds a version onto the row."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    with ExitStack() as stack:
        for p in extra_patches:
            stack.enter_context(p)
        await _run_check_queue(queue_db, scheduler, _finder_for({"H2C": 2}), mapping_result=mapping_result)
    return await _get_item(queue_db, item_id)


@pytest.mark.asyncio
async def test_a_job_its_creator_s_filament_rules_give_back_orders_by_its_shortest_time(queue_db):
    """The dispatch's own mapping finds the creator may not print it on the H2C
    (#3522): the job goes back to the pool, where any version may run."""
    scheduler = PrintScheduler()
    item = await _taken_then_given_back(
        queue_db,
        scheduler,
        mapping_result=FilamentScopeHold("Not allowed: PLA"),
    )
    assert item.printer_id is None
    assert item.waiting_reason == "Not allowed: PLA"
    assert item.target_model == "H2C", "the H2C version was taken"
    assert item.print_time_seconds == 1200, "the row keeps the taken version's time"
    assert await _sjf_key(queue_db, item.id) == 900, "the job orders by its shortest version"


@pytest.mark.asyncio
async def test_a_job_given_back_to_wait_for_filament_orders_by_its_shortest_time(queue_db):
    """Loaded filament first (#3587): the H2C lacks a filament once it is
    assigned, so the job is given back and waits for it."""
    async with queue_db.session_maker() as db:
        db.add(Settings(key="queue_loaded_filament_first", value="true"))
        await db.commit()
    scheduler = PrintScheduler()
    item = await _taken_then_given_back(
        queue_db,
        scheduler,
        patch.object(scheduler, "_filament_wait_wanted", AsyncMock(return_value="PLA Red")),
    )
    assert item.printer_id is None
    assert "PLA Red" in (item.waiting_reason or "")
    assert item.target_model == "H2C", "the H2C version was taken"
    assert item.print_time_seconds == 1200, "the row keeps the taken version's time"
    assert await _sjf_key(queue_db, item.id) == 900, "the job orders by its shortest version"


@pytest.mark.asyncio
async def test_a_job_held_for_unmatched_filament_orders_by_its_shortest_time(queue_db):
    """A slot the H2C has no tray for (#2799): the model-based job is held and
    released to the pool rather than pinned to the printer that cannot run it."""
    scheduler = PrintScheduler()
    unmatched = [{"slot_id": 1, "type": "PLA", "color": "#FF0000"}]
    item = await _taken_then_given_back(
        queue_db,
        scheduler,
        patch.object(scheduler, "_unmatched_requirements", AsyncMock(return_value=unmatched)),
    )
    assert item.printer_id is None
    assert item.manual_start is True, "held by the unmatched-filament gate"
    assert item.target_model == "H2C", "the H2C version was taken"
    assert item.print_time_seconds == 1200, "the row keeps the taken version's time"
    assert await _sjf_key(queue_db, item.id) == 900, "the job orders by its shortest version"


@pytest.mark.asyncio
async def test_a_plain_job_given_back_keeps_its_time(queue_db):
    async with queue_db.session_maker() as db:
        item = PrintQueueItem(status="pending", position=1, target_model="H2C", printer_id=2, print_time_seconds=1200)
        db.add(item)
        await db.commit()
        assert await PrintScheduler._release_model_assignment(db, item, 2)
        item_id = item.id

    item = await _get_item(queue_db, item_id)
    assert item.printer_id is None
    assert item.print_time_seconds == 1200


@pytest.mark.asyncio
async def test_priority_order_decides_when_both_are_free(queue_db):
    """Both printers idle in the same pass: the user's first choice runs, so the
    outcome is reproducible rather than whichever match came back first."""
    item_id = await _add_variant_item(queue_db, [{"model": "H2S"}, {"model": "H2C"}])
    scheduler = PrintScheduler()

    await _run_check_queue(queue_db, scheduler, _finder_for({"H2S": 1, "H2C": 2}))

    item = await _get_item(queue_db, item_id)
    assert item.printer_id == 1
    assert item.target_model == "H2S"


@pytest.mark.asyncio
async def test_cross_model_gate_is_applied_per_candidate(queue_db):
    """A variant whose file disagrees with its own model is skipped, and the
    other one still runs — the gate must not condemn the whole item."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "sliced_for": "X1C"},
            {"model": "H2C"},
        ],
    )
    scheduler = PrintScheduler()
    finder = _finder_for({"H2S": 1, "H2C": 2})

    await _run_check_queue(queue_db, scheduler, finder)

    assert [c.args[1] for c in finder.await_args_list] == ["H2C"], "the mismatched variant never reaches the matcher"
    item = await _get_item(queue_db, item_id)
    assert item.printer_id == 2
    assert item.target_model == "H2C"


@pytest.mark.asyncio
async def test_no_match_reports_every_model_it_tried(queue_db):
    """Nothing is free: the user must be able to tell which machines were
    considered, not just that "a printer" was unavailable."""
    item_id = await _add_variant_item(queue_db, [{"model": "H2S"}, {"model": "H2C"}])
    scheduler = PrintScheduler()
    waiting = AsyncMock()

    await _run_check_queue(queue_db, scheduler, _finder_for({}), waiting)

    item = await _get_item(queue_db, item_id)
    assert item.printer_id is None
    assert item.status == "pending"
    assert "H2S: No idle H2S printer" in item.waiting_reason
    assert "H2C: No idle H2C printer" in item.waiting_reason
    assert waiting.await_args.kwargs["target_model"] == "H2S or H2C"
    # The item holds no file of its own yet — the alert still has to name the job.
    assert waiting.await_args.kwargs["job_name"] == "job_H2S"


@pytest.mark.asyncio
async def test_item_with_no_files_left_is_held_with_an_actionable_reason(queue_db):
    """Deleting a library file takes its variant with it. An item stripped of
    every candidate used to sail into dispatch and die there on "No archive_id
    or library_file_id"; hold it where the user can see why."""
    async with queue_db.session_maker() as db:
        db.add(PrintQueueItem(status="pending", position=1, target_model="H2S"))
        await db.commit()
    scheduler = PrintScheduler()
    finder = _finder_for({"H2S": 1})

    await _run_check_queue(queue_db, scheduler, finder)

    finder.assert_not_awaited()
    async with queue_db.session_maker() as db:
        item = (await db.execute(select(PrintQueueItem))).scalar_one()
    assert item.status == "pending"
    assert item.printer_id is None
    assert "has been deleted" in item.waiting_reason


@pytest.mark.asyncio
async def test_plain_model_based_item_is_untouched(queue_db):
    """Regression guard: an item with no variants takes exactly the path it took
    before variants existed."""
    async with queue_db.session_maker() as db:
        lib = LibraryFile(
            filename="job.gcode.3mf",
            file_path="/library/job.gcode.3mf",
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": "H2S"},
        )
        db.add(lib)
        await db.flush()
        db.add(
            PrintQueueItem(
                status="pending",
                position=1,
                target_model="H2S",
                library_file_id=lib.id,
                plate_id=2,
            )
        )
        await db.commit()
    scheduler = PrintScheduler()

    await _run_check_queue(queue_db, scheduler, _finder_for({"H2S": 1}))

    async with queue_db.session_maker() as db:
        item = (await db.execute(select(PrintQueueItem))).scalar_one()
    assert item.printer_id == 1
    assert item.target_model == "H2S"
    assert item.plate_id == 2, "nothing overwrote the item's own settings"


@pytest.mark.asyncio
async def test_failed_candidate_steps_aside_for_the_alternative(queue_db):
    """The H2S burned an attempt on the last lap. Both are free now — the H2C
    goes first, which is the entire point of queueing an alternative."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "attempts": 1},
            {"model": "H2C", "attempts": 0},
        ],
    )
    scheduler = PrintScheduler()

    await _run_check_queue(queue_db, scheduler, _finder_for({"H2S": 1, "H2C": 2}))

    item = await _get_item(queue_db, item_id)
    assert item.printer_id == 2
    assert item.target_model == "H2C"


@pytest.mark.asyncio
async def test_printer_checks_read_the_candidates_own_file(queue_db):
    """The low-filament (#3137) and matcher (#3280) checks a printer must pass
    read the file off the row, so each must see the variant being tried."""
    await _add_variant_item(queue_db, [{"model": "H2S"}, {"model": "H2C"}])
    scheduler = PrintScheduler()
    seen: dict[str, list] = {"short": [], "unmatched": []}

    async def short(db, item, pid, **kwargs):
        seen["short"].append(item.library_file_id)
        return False

    async def unmatched(db, item, pid):
        seen["unmatched"].append(item.library_file_id)
        return []

    async def finder(db, model, exclude_ids, *args, is_short=None, unmatched_on=None, **kwargs):
        # One check per variant, so neither can lean on the other having put
        # the variant's file on the row already.
        if model == "H2S":
            await unmatched_on(1)
            return None, "busy"
        await is_short(2)
        return 2, None

    with (
        patch.object(scheduler, "_filament_short_on", AsyncMock(side_effect=short)),
        patch.object(scheduler, "_unmatched_on", AsyncMock(side_effect=unmatched)),
    ):
        await _run_check_queue(queue_db, scheduler, AsyncMock(side_effect=finder))

    async with queue_db.session_maker() as db:
        files = [
            v.library_file_id
            for v in (await db.execute(select(PrintQueueVariant).order_by(PrintQueueVariant.position))).scalars()
        ]
    assert seen["unmatched"] == files[:1]
    assert seen["short"] == files[1:]


@pytest.mark.asyncio
async def test_tried_flagged_candidate_does_not_leak_clears_plate_to_the_winner(queue_db):
    """A flagged A1-style candidate is only tried (its checks resolve it onto the row)
    and the unflagged alternative wins: the dispatched item must read clears_plate False (#3576)."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "clears_plate": True},
            {"model": "H2C", "clears_plate": False},
        ],
    )
    scheduler = PrintScheduler()
    seen_during_try: list[bool] = []

    async def unmatched(db, item, pid):
        seen_during_try.append(item.clears_plate)
        return []

    async def finder(db, model, exclude_ids, *args, unmatched_on=None, **kwargs):
        if model == "H2S":
            await unmatched_on(1)  # resolves the flagged candidate onto the row, then it is passed over
            return None, "busy"
        return 2, None

    with patch.object(scheduler, "_unmatched_on", AsyncMock(side_effect=unmatched)):
        await _run_check_queue(queue_db, scheduler, AsyncMock(side_effect=finder))

    assert seen_during_try == [True], "the flagged candidate really was folded onto the row while tried"
    item = await _get_item(queue_db, item_id)
    assert item.printer_id == 2
    assert item.target_model == "H2C"
    assert item.clears_plate is False


# ---------------------------------------------------------------------------
# Shortest Job First orders a waiting job by its shortest remaining version
# ---------------------------------------------------------------------------


async def _enable_sjf(ctx):
    async with ctx.session_maker() as db:
        db.add(Settings(key="queue_shortest_first", value="true"))
        await db.commit()


async def _add_plain_h2c_item(ctx, *, position, seconds, **fields):
    async with ctx.session_maker() as db:
        lib = LibraryFile(
            filename=f"plain_{position}.gcode.3mf",
            file_path=f"/library/plain_{position}.gcode.3mf",
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": "H2C"},
        )
        db.add(lib)
        await db.flush()
        item = PrintQueueItem(
            status="pending",
            position=position,
            target_model="H2C",
            library_file_id=lib.id,
            print_time_seconds=seconds,
            **fields,
        )
        db.add(item)
        await db.commit()
        return item.id


async def _set_row_time(ctx, item_id, seconds):
    async with ctx.session_maker() as db:
        item = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
        item.print_time_seconds = seconds
        await db.commit()


async def _who_gets_the_h2c(ctx):
    """One pass with only the H2C free: the first job in the queue's order takes it."""
    scheduler = PrintScheduler()
    # A job pinned to the H2C checks the printer itself rather than through the matcher.
    with (
        patch.object(scheduler, "_is_printer_idle", MagicMock(side_effect=lambda pid, *_a, **_k: pid == 2)),
        patch(
            "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
            MagicMock(return_value=False),
        ),
    ):
        await _run_check_queue(ctx, scheduler, _finder_for({"H2C": 2}))
    async with ctx.session_maker() as db:
        rows = (await db.execute(select(PrintQueueItem.id).where(PrintQueueItem.printer_id == 2))).scalars().all()
    assert len(rows) == 1
    return rows[0]


@pytest.mark.asyncio
async def test_a_waiting_job_whose_shortest_version_was_deleted_orders_by_the_next(queue_db):
    """Purging a version's file deletes its candidate row; the job's own row
    still holds that version's 900, which nothing rewrites. It now runs 1200,
    so a 1000 job behind it goes first, as the queue page shows."""
    await _enable_sjf(queue_db)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    plain_job = await _add_plain_h2c_item(queue_db, position=2, seconds=1000)
    async with queue_db.session_maker() as db:
        h2s = (await db.execute(select(PrintQueueVariant).where(PrintQueueVariant.target_model == "H2S"))).scalar_one()
        await delete_dependent_variants(db, [h2s.library_file_id])
        await db.commit()
    assert (await _get_item(queue_db, variant_job)).print_time_seconds == 900, "the stale time is still on the row"

    assert await _who_gets_the_h2c(queue_db) == plain_job


@pytest.mark.asyncio
async def test_a_waiting_job_with_a_stale_stored_time_orders_by_its_shortest_version(queue_db):
    """A queue from before this fix: the old resolver wrote the version checked
    last (1200) onto a job that did not start. It orders by its shortest (900)
    without anything rewriting the row."""
    await _enable_sjf(queue_db)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    await _set_row_time(queue_db, variant_job, 1200)
    await _add_plain_h2c_item(queue_db, position=2, seconds=1000)

    assert await _who_gets_the_h2c(queue_db) == variant_job


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [False, True], ids=["any-h2c", "pinned"])
async def test_the_starvation_guard_compares_a_waiting_job_by_its_shortest_version(queue_db, pinned):
    """A shorter job lower in the queue taking a printer marks the jobs it
    jumped. A waiting job with alternatives is 900 long, not the 1200 stale on
    its row, so a 1000 job does not jump it."""
    await _enable_sjf(queue_db)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    async with queue_db.session_maker() as db:
        item = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == variant_job))).scalar_one()
        item.print_time_seconds = 1200
        # Held for the user's Start, so the 1000 job takes the H2C it wants.
        item.manual_start = True
        await db.commit()
    # Either an "any H2C" job or one pinned to the H2C: both guards.
    plain_job = await _add_plain_h2c_item(queue_db, position=2, seconds=1000, **({"printer_id": 2} if pinned else {}))

    assert await _who_gets_the_h2c(queue_db) == plain_job
    assert (await _get_item(queue_db, plain_job)).waiting_reason is None, "dispatched"
    assert (await _get_item(queue_db, variant_job)).been_jumped is False


@pytest.mark.asyncio
async def test_the_starvation_guard_still_marks_a_longer_waiting_job(queue_db):
    """The same guard against a job whose shortest version is longer."""
    await _enable_sjf(queue_db)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 1100},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    async with queue_db.session_maker() as db:
        item = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == variant_job))).scalar_one()
        item.manual_start = True
        await db.commit()
    await _add_plain_h2c_item(queue_db, position=2, seconds=1000)

    await _who_gets_the_h2c(queue_db)
    assert (await _get_item(queue_db, variant_job)).been_jumped is True


@pytest.mark.asyncio
async def test_a_taken_version_without_a_time_leaves_none_on_the_job(queue_db):
    """The H2C version has no estimate: the job must not keep the H2S
    version's 900 for history and the ETA of a print that is not the H2S's."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": None},
        ],
    )
    assert (await _get_item(queue_db, item_id)).print_time_seconds == 900

    await _run_check_queue(queue_db, PrintScheduler(), _finder_for({"H2C": 2}))

    item = await _get_item(queue_db, item_id)
    assert item.printer_id == 2
    assert item.target_model == "H2C"
    assert item.print_time_seconds is None


@pytest.mark.asyncio
async def test_a_taken_version_with_a_time_of_0_leaves_none_on_the_job(queue_db):
    """A time of 0 is unknown, not a 0-second print: the job keeps no time
    rather than storing the 0, so the ETA falls back to the archive's."""
    item_id = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 0},
        ],
    )

    await _run_check_queue(queue_db, PrintScheduler(), _finder_for({"H2C": 2}))

    item = await _get_item(queue_db, item_id)
    assert item.printer_id == 2
    assert item.target_model == "H2C"
    assert item.print_time_seconds is None


@pytest.mark.asyncio
async def test_the_starvation_guard_compares_by_the_time_the_job_was_ordered_by(queue_db):
    """The job with alternatives goes first on its 900 version but the H2C,
    the only free printer, takes its 1200 one. The 1000 job ahead of it in the
    queue was overtaken by a job ordered as shorter: it is marked jumped, as
    the guard compares by the time the order used, not the taken version's."""
    await _enable_sjf(queue_db)
    plain_job = await _add_plain_h2c_item(queue_db, position=0, seconds=1000)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )

    assert await _who_gets_the_h2c(queue_db) == variant_job
    assert (await _get_item(queue_db, variant_job)).print_time_seconds == 1200
    assert (await _get_item(queue_db, plain_job)).been_jumped is True


@pytest.mark.asyncio
async def test_a_version_in_the_trash_does_not_count_toward_the_order(queue_db):
    """The scheduler never dispatches a version whose file is in the trash, so
    its 900 is not the job's: it orders by the 1200 it can run."""
    await _enable_sjf(queue_db)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900, "trashed": True},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    plain_job = await _add_plain_h2c_item(queue_db, position=2, seconds=1000)

    assert await _sjf_key(queue_db, variant_job) == 1200
    assert await _who_gets_the_h2c(queue_db) == plain_job


@pytest.mark.asyncio
async def test_a_version_of_0_seconds_is_an_unknown_time(queue_db):
    """A time of 0 says nothing about how long it prints; it would put the job
    in front of every other."""
    await _enable_sjf(queue_db)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 0},
            {"model": "H2C", "print_time_seconds": 1200},
        ],
    )
    plain_job = await _add_plain_h2c_item(queue_db, position=2, seconds=1000)

    assert await _sjf_key(queue_db, variant_job) == 1200
    assert await _who_gets_the_h2c(queue_db) == plain_job


@pytest.mark.asyncio
async def test_a_job_with_every_version_in_the_trash_sorts_last_and_is_held(queue_db):
    await _enable_sjf(queue_db)
    variant_job = await _add_variant_item(
        queue_db,
        [
            {"model": "H2S", "print_time_seconds": 900, "trashed": True},
            {"model": "H2C", "print_time_seconds": 1200, "trashed": True},
        ],
    )
    plain_job = await _add_plain_h2c_item(queue_db, position=2, seconds=1000)

    assert await _sjf_key(queue_db, variant_job) is None
    assert await _who_gets_the_h2c(queue_db) == plain_job
    # Held for the trash, which a restore undoes, not "deleted" (#4023).
    assert "are in the library trash" in (await _get_item(queue_db, variant_job)).waiting_reason


def _keyed_item(*versions, printer_id=None, row=5000):
    return SimpleNamespace(
        printer_id=printer_id,
        print_time_seconds=row,
        variants=[
            SimpleNamespace(
                print_time_seconds=seconds,
                library_file=None if missing else SimpleNamespace(deleted_at=datetime(2026, 1, 1) if trashed else None),
            )
            for seconds, trashed, missing in versions
        ],
    )


def test_the_in_memory_key_counts_only_versions_that_can_print_with_a_known_time():
    """The starvation guards' key: the same rule as the queue query's."""
    assert _sjf_print_time(_keyed_item((900, True, False), (1200, False, False))) == 1200
    assert _sjf_print_time(_keyed_item((900, False, True), (1200, False, False))) == 1200
    assert _sjf_print_time(_keyed_item((0, False, False), (1200, False, False))) == 1200
    assert _sjf_print_time(_keyed_item((-5, False, False), (1200, False, False))) == 1200
    assert _sjf_print_time(_keyed_item((900, True, False), (1200, True, False))) is None
    assert _sjf_print_time(_keyed_item((900, False, False), printer_id=2)) == 5000, "taken: the row's"
