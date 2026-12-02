"""Hidden entries of external folders, decided in the database (#3142).

Rows are inserted directly, not scanned from disk, so names keep their exact
characters (a filesystem may normalise the Kelvin sign to ``K``).
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from backend.app.api.routes.settings import set_setting
from backend.app.models.library import LibraryFile, LibraryFolder
from backend.app.services.library_hidden import folder_file_activity, load_hidden_entries
from backend.app.utils.hidden_files import HIDDEN_PATTERNS_KEY

KELVIN = "\u212a"


async def _folder(db, name: str, path: str, parent: LibraryFolder | None = None) -> LibraryFolder:
    folder = LibraryFolder(
        name=name,
        parent_id=parent.id if parent else None,
        is_external=True,
        external_path=path,
        external_readonly=True,
        external_show_hidden=False,
    )
    db.add(folder)
    await db.flush()
    return folder


async def _files(db, folder: LibraryFolder, paths: list[str], sep: str = "/") -> None:
    for path in paths:
        db.add(
            LibraryFile(
                folder_id=folder.id,
                is_external=True,
                filename=path.rsplit(sep, 1)[-1],
                file_path=path,
                file_type="stl",
                file_size=1,
            )
        )
    await db.flush()


async def _candidates(db, entries) -> set[str]:
    result = await db.execute(select(LibraryFile.filename).where(entries.name_candidates()))
    return set(result.scalars().all())


@pytest.mark.asyncio
@pytest.mark.integration
async def test_name_candidates_match_in_sql(db_session):
    """The LIKE narrowing run by the database itself: every hidden name is a
    candidate, also where SQLite's lower() leaves a non-ASCII letter alone,
    and escaped wildcards stay literal."""
    await set_setting(db_session, HIDDEN_PATTERNS_KEY, json.dumps(["İptal*", "keep*", "old_*", "100%_done"]))
    root = await _folder(db_session, "Toys", "/nas/toys")
    names = [
        ".dot.stl",
        "Thumbs.db",
        "old_part.stl",
        "oldXpart.stl",
        "İptal.stl",
        f"{KELVIN}eep.stl",
        "100%_done",
        "100x_done",
        "banana.stl",
    ]
    await _files(db_session, root, [f"/nas/toys/{name}" for name in names], "/")
    await db_session.commit()

    entries = await load_hidden_entries(db_session)
    hidden = {".dot.stl", "Thumbs.db", "old_part.stl", "İptal.stl", f"{KELVIN}eep.stl", "100%_done"}
    assert await _candidates(db_session, entries) == hidden
    counts = await folder_file_activity(db_session, entries)
    assert counts[root.id][0] == 3
    rows = await entries.hidden_file_rows(db_session, (LibraryFile.filename,))
    assert {row[0] for row in rows} == hidden
