"""Watching the camera during one's own print: camera:view_own (#3854).

The print is the caller's when the run open on the printer came from a queue
job they created. Not the in-memory current print user, which a restart
forgets, and not the run's own created_by_id, which is copied from the archive
and so names the archive's first uploader on every reprint. A print without an
open run, a run without a queue job (one started from the printer's screen or
a virtual printer) or a job without an owner is no one's.

A stream allowed this way is for one run. It ends as soon as a print starts or
ends on its printer, or a run there is opened, closed or dropped
(``print_changed``), and the 30-second re-check compares the run as well.
While the printer's print start or end is being handled, and after a print
start until its run is written, no print there is anyone's: until then the run
still open can be an earlier print's whose end was never seen.
"""

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# How many times a print has started or ended, or a run changed, on each
# printer since startup. A stream remembers the count it was opened at; any
# change ends it.
_print_changes: dict[int, int] = {}
# Print start and end handlers running for each printer.
_handling: dict[int, int] = {}
# Printers whose print started and whose run for it is not written yet.
_awaiting_run: set[int] = set()


def print_changes(printer_id: int) -> int:
    """The printer's count of print starts, ends and run changes, for a
    stream to remember."""
    return _print_changes.get(printer_id, 0)


def print_changed(printer_id: int) -> None:
    """A print started or ended, or a run changed, on the printer: its
    camera:view_own streams end."""
    _print_changes[printer_id] = _print_changes.get(printer_id, 0) + 1


def run_opened(printer_id: int) -> None:
    """The run of the print that started on the printer is written."""
    _awaiting_run.discard(printer_id)


def ends_own_camera_views(
    *, starts_print: bool
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """For the print start and end handlers (``printer_id`` first): the
    printer's camera:view_own streams end when the handler begins and again
    when it is done, and none opens while it runs. After a start, none opens
    until the new print's run is written (``run_opened``)."""

    def wrap(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(handler)
        async def handle(printer_id: int, *args: Any, **kwargs: Any) -> Any:
            if starts_print:
                _awaiting_run.add(printer_id)
            _handling[printer_id] = _handling.get(printer_id, 0) + 1
            print_changed(printer_id)
            try:
                return await handler(printer_id, *args, **kwargs)
            finally:
                left = _handling.get(printer_id, 0) - 1
                if left > 0:
                    _handling[printer_id] = left
                else:
                    _handling.pop(printer_id, None)
                print_changed(printer_id)

        return handle

    return wrap


def print_unsettled(printer_id: int) -> bool:
    """Whether the printer's print is changing: a start or end being handled,
    or a start whose run is not written yet. No print there is anyone's."""
    return printer_id in _handling or printer_id in _awaiting_run


async def own_open_run(db: AsyncSession, printer_id: int, user_id: int) -> int | None:
    """The id of the run open on the printer when its queue job is the user's,
    else None."""
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services.print_log import open_run_on_printer

    if print_unsettled(printer_id):
        return None
    run = await open_run_on_printer(db, printer_id)
    if run is None or run.queue_item_id is None:
        return None
    owner = await db.scalar(select(PrintQueueItem.created_by_id).where(PrintQueueItem.id == run.queue_item_id))
    return run.id if owner is not None and owner == user_id else None
