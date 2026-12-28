"""One answer to "which library folders may this caller see?" (#624).

`library:read_own` and `library:read_all` existed, but a folder had no owner, so
the two levels returned the same list. The folder tree is also the upload-target
picker, which makes an unfiltered tree a disclosure of other people's project
structure rather than a cosmetic leak.

Three sources count as "mine", and one of them is deliberately generous:

- folders I own,
- folders shared with everyone,
- folders that hold my own files (moving a file into a colleague's project folder
  must not make that folder unreadable to the person who put it there),
- folders without an owner.

The last one is the migration rule: every folder that existed before ownership
was recorded has no owner, and hiding those would delete a library from view on
upgrade. An administrator assigns or shares them explicitly.
"""

from sqlalchemy import or_, select

from backend.app.core.permissions import Permission
from backend.app.core.row_visibility import RowVisibility
from backend.app.models.library import LibraryFile, LibraryFolder


def folder_read_conditions(visibility: RowVisibility) -> tuple:
    """SQL conditions on ``LibraryFolder`` that limit rows to the caller's view.

    Empty tuple means "no restriction" and must be unpacked into the query, the
    same shape as :meth:`RowVisibility.criteria`.
    """
    if visibility.has_permission(Permission.LIBRARY_READ_ALL):
        return ()
    if visibility.user is None:
        # An API key without an owner has no folders of its own; it sees what
        # everybody sees.
        return (or_(LibraryFolder.created_by_id.is_(None), LibraryFolder.shared.is_(True)),)

    user_id = visibility.user.id
    # A plain IN list, not a correlated EXISTS: some callers already join
    # ``library_files``, and a correlated subquery over the same table is
    # auto-correlated away until the statement has no FROM clause left.
    holds_my_files = LibraryFolder.id.in_(
        select(LibraryFile.folder_id)
        .where(
            LibraryFile.folder_id.is_not(None),
            LibraryFile.created_by_id == user_id,
        )
        .correlate(None)
    )
    return (
        or_(
            LibraryFolder.created_by_id.is_(None),
            LibraryFolder.created_by_id == user_id,
            LibraryFolder.shared.is_(True),
            holds_my_files,
        ),
    )


def folder_is_manageable(visibility: RowVisibility) -> bool:
    """Whether the caller may assign an owner or share a folder.

    Reuse and renaming stay with ``library:update_all``; ownership is an
    administrative decision about who else sees a folder, so it lives there too.
    """
    return visibility.has_permission(Permission.LIBRARY_UPDATE_ALL)
