"""Where each archive's filament goes, as sliced (#3781).

An archive's ``filament_breakdown`` splits the filament of the plate it printed
into the part, support, prime tower, purges and prime line, in grams, from the
G-code of its file (``threemf_tools.parse_gcode_filament_breakdown``). It is
read once per file and kept on the archive.

``NO_BREAKDOWN`` (``{}``) marks an archive read without one (no file, no G-code
for its plate, unreadable), so it is read once and shows no breakdown rather
than zeros; NULL is not read yet.

Reading a large G-code takes seconds, so nothing reads one on the path that
makes an archive. A file given to an archive leaves the column NULL and wakes
a background fill (``request_fill``), which reads one archive at a time, off
the event loop, with a pause between files. At startup the fill waits before
its first read, so the archives made before this was kept are filled in the
background without holding up startup.
"""

from __future__ import annotations

import asyncio
import logging
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from backend.app.core.config import settings
from backend.app.core.tasks import spawn_background_task
from backend.app.models.archive import PrintArchive
from backend.app.utils.threemf_tools import FILAMENT_PARTS, WASTE_PARTS, extract_filament_breakdown

logger = logging.getLogger(__name__)

NO_BREAKDOWN: dict = {}

# Seconds the fill waits after startup before its first read, and between
# two archives, so it never competes with a print starting for long.
STARTUP_DELAY = 60.0
PAUSE = 1.0


def read_breakdown(file_path: str | None, plate_id: int | None) -> dict | None:
    """The filament breakdown of the archived file at ``file_path`` (relative
    to the data directory): ``NO_BREAKDOWN`` for a file without G-code for
    the plate, None when there is no file to read."""
    if not file_path:
        return None
    path: Path = settings.base_dir / file_path  # SEC-PATH-OK: archive.file_path is DB-stored, internally generated
    if not path.is_file():
        return None
    try:
        return extract_filament_breakdown(path, plate_id) or NO_BREAKDOWN
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, ValueError, EOFError) as exc:
        logger.debug("Filament breakdown of %s failed: %s", path, exc)
        return NO_BREAKDOWN


def breakdown_for_response(stored: dict | None) -> dict | None:
    """A stored breakdown as the API shows it, with its total and the grams
    not in the part: None until it is read and for a file without one, never
    zeros."""
    if not stored or not isinstance(stored.get("parts"), dict):
        return None
    parts = {part: float(stored["parts"].get(part) or 0.0) for part in FILAMENT_PARTS}
    return {
        "parts": parts,
        "filaments": stored.get("filaments") or {},
        "plate": stored.get("plate"),
        "total_grams": round(sum(parts.values()), 2),
        "waste_grams": round(sum(parts[part] for part in WASTE_PARTS), 2),
    }


def breakdown_stats(rows: Iterable[Any], top: int = 5, *, named: set[int] | None = None) -> dict | None:
    """Where the filament of completed prints went, for Statistics: the parts
    added up over ``rows`` (one per print: ``archive_id``, the ``plate_id`` it
    printed, ``print_name``, its archive's ``filament_breakdown``), and the
    ``top`` archives that wasted the most. None when no print has one.

    A print of another plate than the one the breakdown was read from is not
    counted: what it used is not known. With ``named``, only those archives
    are listed among the ``top``: the ones the caller may see.
    """
    parts = dict.fromkeys(FILAMENT_PARTS, 0.0)
    prints = 0
    by_archive: dict[int, dict] = {}
    for row in rows:
        breakdown = breakdown_for_response(row.filament_breakdown)
        if breakdown is None:
            continue
        if row.plate_id is not None and breakdown["plate"] is not None and row.plate_id != breakdown["plate"]:
            continue
        prints += 1
        for part, grams in breakdown["parts"].items():
            parts[part] += grams
        entry = by_archive.setdefault(
            row.archive_id,
            {
                "archive_id": row.archive_id,
                "print_name": row.print_name,
                "prints": 0,
                "total_grams": 0.0,
                "waste_grams": 0.0,
            },
        )
        entry["prints"] += 1
        entry["total_grams"] += breakdown["total_grams"]
        entry["waste_grams"] += breakdown["waste_grams"]
    if not prints:
        return None
    wasters = sorted(
        (
            entry
            for entry in by_archive.values()
            if entry["waste_grams"] > 0 and (named is None or entry["archive_id"] in named)
        ),
        key=lambda entry: (-entry["waste_grams"], entry["archive_id"]),
    )[:top]
    for entry in wasters:
        entry["total_grams"] = round(entry["total_grams"], 2)
        entry["waste_grams"] = round(entry["waste_grams"], 2)
    return {
        "prints": prints,
        "parts": {part: round(grams, 2) for part, grams in parts.items()},
        "total_grams": round(sum(parts.values()), 2),
        "waste_grams": round(sum(parts[part] for part in WASTE_PARTS), 2),
        "top_waste": wasters,
    }


async def fill_filament_breakdowns(session_factory, *, pause: float = PAUSE, batch: int = 20) -> int:
    """Read the filament breakdown of every archive not yet read, newest
    first, one at a time with ``pause`` seconds between them. An archive whose
    file is missing or unreadable gets ``NO_BREAKDOWN``: it is read once.
    Returns how many were read.

    Each is written only while it is still unread, and while it still has the
    file that was read: an archive given another file meanwhile is read again.
    """
    filled = 0
    last_id: int | None = None
    while True:
        async with session_factory() as db:
            query = select(PrintArchive.id, PrintArchive.file_path, PrintArchive.plate_id).where(
                PrintArchive.filament_breakdown.is_(None)
            )
            if last_id is not None:
                query = query.where(PrintArchive.id < last_id)
            rows = (await db.execute(query.order_by(PrintArchive.id.desc()).limit(batch))).all()
        if not rows:
            return filled
        for row in rows:
            breakdown = await asyncio.to_thread(read_breakdown, row.file_path, row.plate_id)
            async with session_factory() as db:
                written = await db.execute(
                    update(PrintArchive)
                    .where(
                        PrintArchive.id == row.id,
                        PrintArchive.filament_breakdown.is_(None),
                        PrintArchive.file_path == row.file_path
                        if row.file_path is not None
                        else PrintArchive.file_path.is_(None),
                    )
                    .values(filament_breakdown=breakdown if breakdown is not None else NO_BREAKDOWN)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
            filled += written.rowcount or 0
            if pause and breakdown is not None:
                await asyncio.sleep(pause)
        last_id = rows[-1].id


# The one fill that runs at a time, and whether another was asked for while it
# ran. Set up by ``start_fill`` at startup; ``request_fill`` does nothing
# before then, so code that makes archives outside the app (tests, scripts)
# starts no background work.
_session_factory = None
_task: asyncio.Task | None = None
_again = False
_wake: asyncio.Event | None = None


async def _run(delay: float) -> None:
    global _again
    if delay and _wake is not None:
        # The startup delay, cut short by an archive made meanwhile.
        try:
            await asyncio.wait_for(_wake.wait(), delay)
        except TimeoutError:
            pass
    while True:
        _again = False
        try:
            filled = await fill_filament_breakdowns(_session_factory)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[ARCHIVE] Reading filament breakdowns failed: %s", exc)
            return
        if filled:
            logger.info("[ARCHIVE] Read the filament breakdown of %d archive(s)", filled)
        if not _again:
            return


def start_fill(session_factory, *, delay: float = STARTUP_DELAY) -> None:
    """Fill every unread archive in the background, after ``delay`` seconds
    or once an archive is given a file, whichever comes first."""
    global _session_factory, _task, _wake
    _session_factory = session_factory
    _wake = asyncio.Event()
    _task = spawn_background_task(_run(delay), name="filament-breakdown-fill")


def request_fill() -> None:
    """Read the archives given a file since the last fill, in the background.
    Call after committing the archive."""
    global _task, _again
    if _session_factory is None:
        return
    if _wake is not None:
        _wake.set()
    if _task is not None and not _task.done():
        _again = True
        return
    _task = spawn_background_task(_run(0), name="filament-breakdown-fill")


def stop_fill() -> None:
    """Cancel a fill in progress (shutdown)."""
    global _session_factory, _task, _wake
    if _task is not None and not _task.done():
        _task.cancel()
    _task = None
    _wake = None
    _session_factory = None
