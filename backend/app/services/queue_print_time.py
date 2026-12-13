"""The print time of a queued job with alternatives, as a column expression (#3823).

A job with alternatives (#671) that no printer has taken yet could run any of
its versions that can print (file not deleted, not in the trash); a time of 0
or less is unknown. The row's own ``print_time_seconds`` is only the job's once
a printer has taken a version. Shortest Job First orders such a job by the
shortest of those versions; the queue page and an order's totals show the
longest, the worst case.
"""

from __future__ import annotations

from sqlalchemy import and_, case, exists, func, select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant


def job_print_time_sql(aggregate=func.max):
    """A job's time as a column expression: *aggregate* of its printable versions
    while no printer has taken one, the row's own time otherwise.

    ``func.min`` gives the Shortest Job First key, ``func.max`` (the default)
    the time the queue shows. NULL when none of the versions has a known time.
    """
    versions = (
        select(aggregate(PrintQueueVariant.print_time_seconds))
        .join(LibraryFile, LibraryFile.id == PrintQueueVariant.library_file_id)
        .where(PrintQueueVariant.queue_item_id == PrintQueueItem.id)
        .where(PrintQueueVariant.print_time_seconds > 0)
        .where(LibraryFile.deleted_at.is_(None))
        .correlate(PrintQueueItem)
        .scalar_subquery()
    )
    has_variants = exists().where(PrintQueueVariant.queue_item_id == PrintQueueItem.id).correlate(PrintQueueItem)
    return case(
        (and_(PrintQueueItem.printer_id.is_(None), has_variants), versions),
        else_=PrintQueueItem.print_time_seconds,
    )
