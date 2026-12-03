"""The scheduler holds a job for one printer whose file is for another model (#3843).

The queue routes refuse it now, but a row from before, a virtual printer or a
pipeline run can still name a printer of another model. Held, not failed, with
a reason the user can act on: moving it to a compatible printer fixes it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit.test_scheduler_model_mismatch import _get_item, _run_check_queue, queue_db  # noqa: F401


async def _add_printer_item(ctx, *, sliced_for_model=None, library_meta=None):
    """One pending job for printer 1 (an H2D), archive- or library-backed."""
    async with ctx.session_maker() as db:
        if library_meta is not None:
            source = LibraryFile(
                filename="job.3mf",
                file_path="/library/job.3mf",
                file_size=10,
                file_type="3mf",
                file_metadata=library_meta,
            )
            db.add(source)
            await db.flush()
            item = PrintQueueItem(library_file_id=source.id, printer_id=1, status="pending", position=1)
        else:
            source = PrintArchive(
                filename="job.3mf",
                file_path="archives/job.3mf",
                file_size=10,
                status="completed",
                sliced_for_model=sliced_for_model,
            )
            db.add(source)
            await db.flush()
            item = PrintQueueItem(archive_id=source.id, printer_id=1, status="pending", position=1)
        db.add(item)
        await db.commit()
        return item.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sliced_for_model", "library_meta"),
    [("X1C", None), (None, {"sliced_for_model": "A1"})],
)
async def test_a_job_for_a_printer_of_another_model_is_held(queue_db, sliced_for_model, library_meta):  # noqa: F811
    item_id = await _add_printer_item(queue_db, sliced_for_model=sliced_for_model, library_meta=library_meta)
    waiting = AsyncMock()

    await _run_check_queue(queue_db, PrintScheduler(), AsyncMock(), waiting)

    item = await _get_item(queue_db, item_id)
    assert item.status == "pending"
    assert item.printer_id == 1
    sliced = sliced_for_model or library_meta["sliced_for_model"]
    assert item.waiting_reason == (
        f"File was sliced for {sliced}, which is not compatible with H2D — move it to a printer of a compatible model"
    )
    waiting.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("sliced_for_model", ["H2D", None])
async def test_a_job_the_printer_can_run_goes_on(queue_db, sliced_for_model):  # noqa: F811
    """Same model, or a file that names none: on to the printer checks (here,
    not connected-and-idle, since the printer reports no status)."""
    item_id = await _add_printer_item(queue_db, sliced_for_model=sliced_for_model)

    await _run_check_queue(queue_db, PrintScheduler(), AsyncMock(), AsyncMock())

    item = await _get_item(queue_db, item_id)
    assert "sliced for" not in (item.waiting_reason or "")


@pytest.mark.parametrize(
    ("sliced", "printer"),
    [
        ("P1S", "Bambu Lab P1S"),
        ("P1S", "C12"),
        ("X1C", "Bambu Lab X1 Carbon"),
        ("X1C", "X1 Carbon"),
        ("X1C", "BL-P001"),
        ("A1 Mini", "A1M"),
        ("A1 Mini", "N1"),
        ("H2D", "O1D"),
        ("H2D Pro", "O1E"),
        ("P2S", "N7"),
    ],
)
def test_any_spelling_of_a_model_is_that_model(sliced, printer):
    """In is_gcode_compatible itself, so the scheduler's checks agree with the
    queue routes': a job they accept for a printer row spelled "Bambu Lab P1S"
    must not then wait forever (#3843 review). The frontend's isGcodeCompatible
    is tested on the same pairs."""
    from backend.app.utils.printer_models import is_gcode_compatible

    assert is_gcode_compatible(sliced, printer)
    assert is_gcode_compatible(printer, sliced)


def test_spellings_still_tell_models_apart():
    from backend.app.utils.printer_models import is_gcode_compatible

    assert not is_gcode_compatible("A1", "Bambu Lab P1S")
    assert not is_gcode_compatible("N2S", "A1M")
    assert not is_gcode_compatible("O1D", "O1S")
