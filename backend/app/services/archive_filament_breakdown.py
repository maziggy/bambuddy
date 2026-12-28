"""Where each archive's filament goes, as sliced (#3781).

An archive's ``plate_breakdowns`` splits the filament of each plate of its file
into the part, support, prime tower, purges, brim and skirt, and prime line, in
grams, from the plate's G-code (``threemf_tools.extract_filament_breakdowns``).
Every plate is read, once per file: a reprint can be of another plate, so which
one counts is chosen when it is shown (``plate_breakdown``). The archive shows
``archive.plate_id``, its latest print's, and Statistics each print's own.

``NO_BREAKDOWN`` (``{}``) marks an archive read without one (no file, no
G-code, unreadable), so it is read once and shows no breakdown rather than
zeros; NULL is not read yet.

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
import lzma
import zipfile
import zlib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from backend.app.core.config import settings
from backend.app.core.tasks import spawn_background_task
from backend.app.models.archive import PrintArchive
from backend.app.utils.threemf_tools import (
    FILAMENT_PARTS,
    UNNUMBERED_PLATE,
    WASTE_PARTS,
    extract_filament_breakdowns,
)

logger = logging.getLogger(__name__)

NO_BREAKDOWN: dict = {}

# Seconds the fill waits after startup before its first read, and between
# two archives, so it never competes with a print starting for long.
STARTUP_DELAY = 60.0
PAUSE = 1.0


def read_breakdowns(file_path: str | None) -> dict | None:
    """The filament breakdown of each plate of the archived file at
    ``file_path`` (relative to the data directory): ``NO_BREAKDOWN`` for a
    file without readable G-code, None when there is no file to read."""
    if not file_path:
        return None
    path: Path = settings.base_dir / file_path  # SEC-PATH-OK: archive.file_path is DB-stored, internally generated
    if not path.is_file():
        return None
    try:
        return extract_filament_breakdowns(path) or NO_BREAKDOWN
    # zlib.error and lzma.LZMAError: a damaged plate in a readable zip.
    # EOFError: a file cut short while it is read.
    except (
        OSError,
        EOFError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        lzma.LZMAError,
        RuntimeError,
        ValueError,
    ) as exc:
        logger.debug("Filament breakdown of %s failed: %s", path, exc)
        return NO_BREAKDOWN


def plate_breakdown(stored: dict | None, plate_id: int | None) -> dict | None:
    """The breakdown of one print of plate ``plate_id``, from an archive's
    ``plate_breakdowns``, as the API shows it, with its total and the grams
    not in the part. As ``print_cost_estimate.run_estimate`` picks a plate:
    that plate's, or the only plate's. None until the file is read, for a file
    or a plate without one, and for an unknown plate of several: never zeros,
    and never another plate's."""
    if not stored:
        return None
    if plate_id is not None and str(plate_id) in stored:
        plate = str(plate_id)
    elif len(stored) == 1:
        plate = next(iter(stored))
    else:
        return None
    breakdown = stored[plate]
    if not breakdown:
        return None
    parts = {part: float(breakdown["parts"].get(part) or 0.0) for part in FILAMENT_PARTS}
    return {
        "parts": parts,
        "filaments": breakdown.get("filaments") or {},
        "plate": int(plate) if plate != UNNUMBERED_PLATE else None,
        "total_grams": round(sum(parts.values()), 2),
        "waste_grams": round(sum(parts[part] for part in WASTE_PARTS), 2),
    }


def breakdown_stats(rows: Iterable[Any], top: int = 5, *, named: set[int] | None = None) -> dict | None:
    """Where the filament of completed prints went, for Statistics: the parts
    added up over ``rows`` (one per print: ``archive_id``, the ``plate_id`` it
    printed, ``print_name``, its archive's ``plate_breakdowns``), and the
    ``top`` archives that wasted the most. None when no print has one.

    Each print counts the breakdown of the plate it printed; one whose plate
    has none, or is not known in a file of several, is left out. With
    ``named``, only those archives are listed among the ``top``: the ones the
    caller may see.
    """
    parts = dict.fromkeys(FILAMENT_PARTS, 0.0)
    prints = 0
    by_archive: dict[int, dict] = {}
    for row in rows:
        breakdown = plate_breakdown(row.plate_breakdowns, row.plate_id)
        if breakdown is None:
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
    """Read the filament breakdowns of every archive not yet read, newest
    first, one at a time with ``pause`` seconds between them. An archive whose
    file is missing or unreadable gets ``NO_BREAKDOWN``: it is read once, and
    never stops the older ones after it. Returns how many were read.

    Each is written only while it is still unread, and while it still has the
    file that was read: an archive given another file meanwhile is read again.
    """
    filled = 0
    last_id: int | None = None
    while True:
        async with session_factory() as db:
            query = select(PrintArchive.id, PrintArchive.file_path).where(PrintArchive.plate_breakdowns.is_(None))
            if last_id is not None:
                query = query.where(PrintArchive.id < last_id)
            rows = (await db.execute(query.order_by(PrintArchive.id.desc()).limit(batch))).all()
        if not rows:
            return filled
        for row in rows:
            try:
                breakdowns = await asyncio.to_thread(read_breakdowns, row.file_path)
            except Exception:
                logger.warning("Reading the filament breakdown of archive %s failed", row.id, exc_info=True)
                breakdowns = NO_BREAKDOWN
            async with session_factory() as db:
                written = await db.execute(
                    update(PrintArchive)
                    .where(
                        PrintArchive.id == row.id,
                        PrintArchive.plate_breakdowns.is_(None),
                        PrintArchive.file_path == row.file_path
                        if row.file_path is not None
                        else PrintArchive.file_path.is_(None),
                    )
                    .values(plate_breakdowns=breakdowns if breakdowns is not None else NO_BREAKDOWN)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
            filled += written.rowcount or 0
            if pause and breakdowns is not None:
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
