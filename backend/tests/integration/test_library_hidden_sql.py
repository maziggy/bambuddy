"""Hidden entries of external folders, decided in the database (#3142).

Rows are inserted directly, not scanned from disk, so names keep their exact
characters (a filesystem may normalise the Kelvin sign to ``K``) and Windows
paths can be tested on any host.
"""

from __future__ import annotations

import json
from pathlib import PurePosixPath, PureWindowsPath

import pytest
from sqlalchemy import select

from backend.app.api.routes.settings import set_setting
from backend.app.models.library import LibraryFile, LibraryFolder
from backend.app.services.library_hidden import folder_file_activity, hidden_below, load_hidden_entries
from backend.app.utils.hidden_files import HIDDEN_PATTERNS_KEY, HiddenNames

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


async def _files(db, folder: LibraryFolder, paths: list[str], sep: str) -> None:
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


@pytest.mark.asyncio
@pytest.mark.integration
async def test_windows_paths_hide_entries(db_session):
    """Paths stored by a scan on Windows, read as Windows paths."""
    await set_setting(db_session, HIDDEN_PATTERNS_KEY, json.dumps(["old_*"]))
    root = await _folder(db_session, "Toys", r"C:\NAS\toys")
    ea_dir = await _folder(db_session, "@eaDir", r"C:\NAS\toys\@eaDir", root)
    await _files(db_session, ea_dir, [r"C:\NAS\toys\@eaDir\thumb.stl"], "\\")
    await _files(
        db_session,
        root,
        [r"C:\NAS\toys\Thumbs.db", r"C:\NAS\toys\old_part.stl", r"C:\NAS\toys\oldXpart.stl", r"C:\NAS\toys\part.stl"],
        "\\",
    )
    await db_session.commit()

    entries = await load_hidden_entries(db_session, PureWindowsPath)
    assert entries.hidden_folder_ids == {ea_dir.id}
    assert await _candidates(db_session, entries) == {"Thumbs.db", "old_part.stl"}
    counts = await folder_file_activity(db_session, entries)
    assert counts[root.id][0] == 2
    files = (await db_session.execute(select(LibraryFile))).scalars().all()
    assert {f.filename for f in entries.visible_files(files)} == {"oldXpart.stl", "part.stl"}
    rows = await entries.hidden_file_rows(db_session, (LibraryFile.filename,))
    assert {row[0] for row in rows} == {"thumb.stl", "Thumbs.db", "old_part.stl"}

    # Read as POSIX paths, as before the fix, nothing below the root is hidden.
    posix = await load_hidden_entries(db_session, PurePosixPath)
    assert posix.hidden_folder_ids == frozenset()
    assert posix.visible_files(files) == list(files)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_stored_pattern_with_a_nul_is_not_used(db_session):
    """Saved before control characters were refused: dropped on read, so no
    NUL reaches a LIKE parameter (PostgreSQL refuses one in text)."""
    await set_setting(db_session, HIDDEN_PATTERNS_KEY, json.dumps(["old\x00.stl", "old_*"]))
    root = await _folder(db_session, "Toys", "/nas/toys")
    await _files(db_session, root, ["/nas/toys/old_part.stl", "/nas/toys/part.stl"], "/")
    await db_session.commit()

    entries = await load_hidden_entries(db_session)
    assert await _candidates(db_session, entries) == {"old_part.stl"}
    assert (await folder_file_activity(db_session, entries))[root.id][0] == 1


@pytest.mark.parametrize(
    ("root", "path", "hidden"),
    [
        (PureWindowsPath(r"C:\NAS"), r"C:\NAS\@eaDir\x.stl", True),
        (PureWindowsPath(r"C:\NAS"), r"c:\nas\Banana\Thumbs.db", True),
        (PureWindowsPath(r"C:\NAS"), r"C:\NAS\Banana\part.stl", False),
        (PureWindowsPath(r"C:\.hidden\NAS"), r"C:\.hidden\NAS\part.stl", False),
        (PureWindowsPath(r"C:\NAS"), r"D:\NAS\@eaDir\x.stl", False),
        (PurePosixPath("/nas"), "/nas/@eaDir/x.stl", True),
        (PurePosixPath("/nas"), r"C:\NAS\@eaDir\x.stl", False),
    ],
)
def test_hidden_below_parses_paths_in_the_flavour_of_the_root(root, path, hidden):
    assert hidden_below(HiddenNames(presets=["synology", "windows"]), root, path) is hidden
