"""Queueing and starting are two rights (#625).

These predicates answer the only two questions the queue asks about review:
does a job this user queues have to wait for someone else, and may this caller
start a waiting job. They live outside ``core.auth`` because that module is at
its size budget, and because both answer a queue policy question rather than
authenticate anyone.
"""

from backend.app.core.permissions import Permission
from backend.app.models.user import User


def queue_review_required_for(user: User | None) -> bool:
    """Whether jobs this user queues must wait for someone else to start them.

    ``None`` is an installation with auth off, which has no reviewer above it.
    Whoever may change every job (``queue:update_all``) is the reviewer, so their
    own jobs do not wait for them either.
    """
    if user is None:
        return False
    if user.has_permission(Permission.QUEUE_START_UNREVIEWED.value):
        return False
    return not user.has_permission(Permission.QUEUE_UPDATE_ALL.value)


def may_start_queue_item(user: User | None, can_modify_all: bool, created_by_id: int | None) -> bool:
    """Whether the caller may start a waiting queue item.

    ``can_modify_all`` is what ``require_ownership_permission`` answered for
    queue:update_all. Everyone else needs the permission to print without review,
    and the job has to be theirs or still unowned (a virtual-printer upload,
    claimed by starting it).
    """
    if can_modify_all or user is None:
        return True
    if queue_review_required_for(user):
        return False
    return created_by_id is None or created_by_id == user.id
