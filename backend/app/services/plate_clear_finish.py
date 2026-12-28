"""Decide whether a printer waits for a plate confirmation after a print (#630).

The completion callback knows the printer and the run, not the file — so the
decision lives here, in one place, and the callback stays a single call. The
declaration is read from the queue item the run belongs to, because a job made
from an archive shares that archive with every other job of the same file and
must not write its own decision onto it.

Precedence matches the dispatch gate exactly: the printer's own setting decides on
its own; only when it is unset does the app setting apply, and then a job that
clears its own plate needs no confirmation. A run only counts as clearing the
plate when it actually finished: a failed, aborted or cancelled job may have
stopped before its clearing G-code, so it always keeps the confirmation. Files
that declare nothing behave exactly as before.
"""

import logging

from sqlalchemy import select

from backend.app.core import database
from backend.app.models.archive import PrintArchive
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.services import plate_clear
from backend.app.services.printer_manager import printer_manager

logger = logging.getLogger(__name__)


async def _app_requirement(db) -> bool:
    value = await db.scalar(select(Settings.value).where(Settings.key == "require_plate_clear"))
    return (value or "").lower() == "true"


async def _job_clears_plate(db, archive_id: int | None, queue_item_id: int | None) -> bool:
    """Whether the run that just ended was declared to clear its own plate.

    The queue item wins when the run names one: it is the per-job record. A
    printer-initiated reprint has no queue item, and then the archive's declaration
    for that file is the only thing there is.
    """
    if queue_item_id is not None:
        declared = await db.scalar(select(PrintQueueItem.clears_plate).where(PrintQueueItem.id == queue_item_id))
        if declared is not None:
            return bool(declared)
    if archive_id is not None:
        return bool(await db.scalar(select(PrintArchive.clears_plate).where(PrintArchive.id == archive_id)))
    return False


async def finish_needs_plate_confirmation(
    printer_id: int,
    archive_id: int | None,
    queue_item_id: int | None = None,
    *,
    completed: bool,
) -> bool:
    """Whether this printer must wait for a human after the run that just ended."""
    try:
        async with database.async_session() as db:
            clears_plate = await _job_clears_plate(db, archive_id, queue_item_id)
            requirement = await _app_requirement(db)
    except Exception:
        # The flag is a safety prompt, not a print decision: if the settings row
        # cannot be read, fall back to today's behaviour and ask for the plate.
        logger.warning("Plate-clear policy unreadable for printer %s; assuming a confirmation", printer_id)
        return True
    return plate_clear.finish_requires_confirmation(
        printer_id, requirement, job_clears_plate=clears_plate and completed
    )


async def mark_plate_clear_after_print(
    printer_id: int,
    archive_id: int | None,
    queue_item_id: int | None = None,
    *,
    completed: bool,
) -> None:
    """Set the printer's persisted plate-clear wait when the run left material behind."""
    if await finish_needs_plate_confirmation(printer_id, archive_id, queue_item_id, completed=completed):
        printer_manager.set_awaiting_plate_clear(printer_id, True)
