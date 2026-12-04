"""Hidden and system files of external folders, left out at read time (#3142).

A scan does not add hidden names, but it keeps the rows of files that are
still on disk and were indexed before they became hidden: a settings change,
a typo or a file moved into a mount under a hidden name must not take their
notes, photos, tags, queue jobs and archive links with it. The listings leave
those rows out instead, with the settings of the moment, so hiding applies at
once and showing brings every row back as it was.

Whether an entry is hidden follows the linked root of its external tree: its
path relative to the root has a hidden part and the root does not show hidden
files.
"""

from __future__ import annotations

import ntpath
import posixpath
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePath, PureWindowsPath
from typing import Any

from sqlalchemy import ColumnElement, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.library import LibraryFile, LibraryFolder
from backend.app.utils.hidden_files import HIDDEN_PATTERNS_KEY, HIDDEN_PRESETS_KEY, HiddenNames

# Folder ids per statement; SQLite binds at most 32766 values in one.
_ID_BATCH = 10_000

# The flavour of the stored paths: the scan stores ``str(Path)`` of the host,
# so ``C:\NAS\@eaDir\x.stl`` on Windows.
NATIVE_PATH: type[PurePath] = type(PurePath())


def is_mount_subfolder(
    external_path: str, parent: LibraryFolder | None, path_type: type[PurePath] = NATIVE_PATH
) -> bool:
    """Whether ``parent`` is an external folder and ``external_path`` a directory
    directly in it, as for every subfolder a scan creates."""
    dirname = ntpath.dirname if issubclass(path_type, PureWindowsPath) else posixpath.dirname
    return (
        parent is not None
        and parent.is_external
        and bool(parent.external_path)
        and dirname(external_path) == parent.external_path
    )


def is_external_root(
    folder: LibraryFolder, parent: LibraryFolder | None, path_type: type[PurePath] = NATIVE_PATH
) -> bool:
    """Whether ``folder`` is the root of its external tree.

    True for a linked folder, also one linked inside another mount: linking
    refuses a path directly in its parent folder, where a scan creates the row.
    A row linked there before it did counts as a subfolder and follows the
    mount's flag; nothing stored tells the two apart.
    """
    if not folder.is_external or not folder.external_path:
        return False
    return not is_mount_subfolder(folder.external_path, parent, path_type)


def hidden_below(names: HiddenNames, root: PurePath, path: str | PurePath | None) -> bool:
    """Whether ``path`` has a hidden part below ``root``, parsed in the flavour
    of ``root``. False for a path outside it."""
    if not path:
        return False
    try:
        return names.matches_any(type(root)(path).relative_to(root).parts)
    except ValueError:
        return False


@dataclass
class HiddenEntries:
    """Which library rows the listings leave out, for one request.

    ``names`` is None when no external folder hides anything, and then every
    check is a no-op without a query.
    """

    names: HiddenNames | None = None
    # External folder id -> its root's path, for folders whose root hides.
    _root_paths: dict[int, PurePath] = field(default_factory=dict)
    hidden_folder_ids: frozenset[int] = frozenset()
    path_type: type[PurePath] = NATIVE_PATH

    @property
    def active(self) -> bool:
        return self.names is not None

    def is_folder_hidden(self, folder_id: int | None) -> bool:
        return folder_id is not None and folder_id in self.hidden_folder_ids

    def is_file_hidden(self, folder_id: int | None, is_external: bool | None, file_path: str | None) -> bool:
        if self.names is None or not is_external or folder_id is None:
            return False
        root = self._root_paths.get(folder_id)
        if root is None:
            return False
        return folder_id in self.hidden_folder_ids or hidden_below(self.names, root, file_path)

    def visible_files(self, files: Sequence[LibraryFile]) -> list[LibraryFile]:
        if self.names is None:
            return list(files)
        return [f for f in files if not self.is_file_hidden(f.folder_id, f.is_external, f.file_path)]

    def name_candidates(self) -> ColumnElement[bool]:
        """SQL condition true for at least every file hidden by its own name,
        and for few others: narrows a query before :meth:`is_file_hidden`
        decides. Never NULL, so its negation is safe in a WHERE."""
        if self.names is None:
            return false()
        lowered = func.lower(func.coalesce(LibraryFile.file_path, ""))
        # A name follows a separator; Windows paths may hold either.
        separators = ["/", "\\\\"] if issubclass(self.path_type, PureWindowsPath) else ["/"]
        return LibraryFile.is_external.is_(True) & or_(
            *(
                lowered.like("%" + separator + pattern, escape="\\")
                for pattern in self.names.name_like_patterns()
                for separator in separators
            )
        )

    async def hidden_file_rows(
        self, db: AsyncSession, columns: Iterable[Any], *filters: ColumnElement[bool]
    ) -> list[tuple[Any, ...]]:
        """``columns`` of every hidden, untrashed file that matches ``filters``.

        For totals that subtract hidden files: the files of hidden folders, in
        batches, and the files hidden by their own name in the others.
        """
        if self.names is None:
            return []
        columns = list(columns)
        base = [LibraryFile.deleted_at.is_(None), *filters]
        rows: list[tuple[Any, ...]] = []
        folder_ids = sorted(self.hidden_folder_ids)
        for start in range(0, len(folder_ids), _ID_BATCH):
            batch = folder_ids[start : start + _ID_BATCH]
            result = await db.execute(select(*columns).where(*base, LibraryFile.folder_id.in_(batch)))
            rows.extend(tuple(row) for row in result.all())
        result = await db.execute(
            select(LibraryFile.folder_id, LibraryFile.is_external, LibraryFile.file_path, *columns).where(
                *base, self.name_candidates()
            )
        )
        for folder_id, is_external, file_path, *values in result.all():
            if folder_id not in self.hidden_folder_ids and self.is_file_hidden(folder_id, is_external, file_path):
                rows.append(tuple(values))
        return rows


async def load_hidden_entries(db: AsyncSession, path_type: type[PurePath] = NATIVE_PATH) -> HiddenEntries:
    """What the listings leave out now: one query for the external folders,
    and the settings only when a linked folder hides hidden files.

    Stored paths are read as ``path_type``, the host's flavour, as the scan
    wrote them.
    """
    folders = (await db.execute(select(LibraryFolder).where(LibraryFolder.is_external.is_(True)))).scalars().all()
    by_id = {folder.id: folder for folder in folders}

    roots: dict[int, LibraryFolder] = {}

    def root_of(folder: LibraryFolder) -> LibraryFolder:
        chain = []
        current = folder
        while current.id not in roots:
            chain.append(current)
            parent = by_id.get(current.parent_id) if current.parent_id is not None else None
            if parent is None or parent in chain or is_external_root(current, parent, path_type):
                roots[current.id] = current
                break
            current = parent
        root = roots[current.id]
        for member in chain:
            roots[member.id] = root
        return root

    hiding = {folder.id: root for folder in folders if not (root := root_of(folder)).external_show_hidden}
    if not hiding:
        return HiddenEntries(path_type=path_type)

    from backend.app.api.routes.settings import get_setting

    names = HiddenNames.from_settings(
        await get_setting(db, HIDDEN_PRESETS_KEY), await get_setting(db, HIDDEN_PATTERNS_KEY)
    )
    root_paths: dict[int, PurePath] = {}
    hidden: set[int] = set()
    for folder_id, root in hiding.items():
        if not root.external_path:
            continue
        root_path = path_type(root.external_path)
        root_paths[folder_id] = root_path
        if hidden_below(names, root_path, by_id[folder_id].external_path):
            hidden.add(folder_id)
    return HiddenEntries(names=names, _root_paths=root_paths, hidden_folder_ids=frozenset(hidden), path_type=path_type)


async def folder_file_activity(
    db: AsyncSession, entries: HiddenEntries, *filters: ColumnElement[bool]
) -> dict[int, tuple[int, datetime | None]]:
    """Visible untrashed files per folder: their count and newest activity
    (on-disk mtime, else ``updated_at``; #1770/#2680), for files matching
    ``filters``. Hidden files count for nothing."""
    activity = func.coalesce(LibraryFile.fs_modified_at, LibraryFile.updated_at)
    base = [LibraryFile.folder_id.isnot(None), LibraryFile.deleted_at.is_(None), *filters]
    candidates = entries.name_candidates()
    result = await db.execute(
        select(LibraryFile.folder_id, func.count(LibraryFile.id), func.max(activity))
        .where(*base, ~candidates)
        .group_by(LibraryFile.folder_id)
    )
    stats: dict[int, tuple[int, datetime | None]] = {
        folder_id: (count, latest) for folder_id, count, latest in result.all() if folder_id is not None
    }
    if not entries.active:
        return stats
    # The few files the condition above set aside: back in unless hidden.
    result = await db.execute(
        select(LibraryFile.folder_id, LibraryFile.is_external, LibraryFile.file_path, activity).where(*base, candidates)
    )
    for folder_id, is_external, file_path, latest in result.all():
        if folder_id is None or entries.is_file_hidden(folder_id, is_external, file_path):
            continue
        count, newest = stats.get(folder_id, (0, None))
        if latest is not None and (newest is None or latest > newest):
            newest = latest
        stats[folder_id] = (count + 1, newest)
    return stats
