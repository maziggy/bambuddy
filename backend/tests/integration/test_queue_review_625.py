"""Queueing and starting are two rights, not one (#625).

A job created with `queue:create` used to be dispatchable immediately, so anyone
who could queue could send an unreviewed job straight to a machine. Without
`queue:start_unreviewed` a job now arrives staged and waits for someone who may
start it.
"""

from __future__ import annotations

import zipfile

import pytest
from sqlalchemy import delete, select

from backend.app.core.auth import get_password_hash
from backend.app.core.config import settings
from backend.app.core.database import seed_default_groups
from backend.app.core.group_permission_backfills import apply_legacy_group_grants
from backend.app.core.permissions import ALL_PERMISSIONS, PERMISSION_CATEGORIES, Permission
from backend.app.models.group import Group
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.app.services.queue_review import may_start_queue_item, queue_review_required_for

pytestmark = pytest.mark.integration


class _User:
    def __init__(self, *permissions: str) -> None:
        self.id = 1
        self.permissions = set(permissions)

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions


def test_the_permission_exists_and_is_offered_in_the_ui():
    assert Permission.QUEUE_START_UNREVIEWED.value == "queue:start_unreviewed"
    assert "queue:start_unreviewed" in ALL_PERMISSIONS
    offered = {permission for permissions in PERMISSION_CATEGORIES.values() for permission in permissions}
    assert Permission.QUEUE_START_UNREVIEWED in offered


def test_an_installation_without_auth_has_no_reviewer():
    assert queue_review_required_for(None) is False
    assert may_start_queue_item(None, False, None) is True


def test_a_queuer_without_the_permission_waits_for_review():
    queuer = _User(Permission.QUEUE_CREATE.value, Permission.QUEUE_UPDATE_OWN.value)

    assert queue_review_required_for(queuer) is True
    # ... and may not lift the wait themselves.
    assert may_start_queue_item(queuer, False, queuer.id) is False


def test_the_permission_lets_a_job_skip_the_wait():
    starter = _User(Permission.QUEUE_CREATE.value, Permission.QUEUE_START_UNREVIEWED.value)

    assert queue_review_required_for(starter) is False
    assert may_start_queue_item(starter, False, starter.id) is True


def test_the_reviewer_does_not_wait_for_themselves():
    reviewer = _User(Permission.QUEUE_CREATE.value, Permission.QUEUE_UPDATE_ALL.value)

    assert queue_review_required_for(reviewer) is False
    assert may_start_queue_item(reviewer, True, 999) is True


def test_an_unowned_job_may_be_claimed_by_starting_it():
    starter = _User(Permission.QUEUE_CREATE.value, Permission.QUEUE_START_UNREVIEWED.value)

    # A virtual-printer upload has no owner yet.
    assert may_start_queue_item(starter, False, None) is True
    # Someone else's job stays out of reach.
    assert may_start_queue_item(starter, False, 4242) is False


@pytest.mark.asyncio
async def test_an_existing_group_keeps_printing_without_review(async_client, db_session):
    """The upgrade must not silently stage every job of an existing installation."""
    # The backfill is claimed by its marker and skipped once Administrators already
    # hold the permission — which they do after the fixture seeded a fresh install.
    # So the rule is exercised directly against one existing custom group, on a
    # session bound to the test database.
    await db_session.execute(delete(Settings).where(Settings.key == "_backfill_625_start_unreviewed_permission_done"))
    custom = Group(name="Custom workshop", permissions=[Permission.QUEUE_CREATE.value])
    db_session.add(custom)
    await db_session.commit()

    await apply_legacy_group_grants(db_session, [custom], previous_admin_permissions=set())
    await db_session.commit()

    await db_session.refresh(custom)
    assert Permission.QUEUE_START_UNREVIEWED.value in custom.permissions
    assert (
        await db_session.scalar(
            select(Settings.value).where(Settings.key == "_backfill_625_start_unreviewed_permission_done")
        )
        == "true"
    )


@pytest.mark.asyncio
async def test_the_operators_group_may_start_what_it_queues(async_client, db_session):
    operators = await db_session.scalar(select(Group).where(Group.name == "Operators"))

    assert operators is not None
    assert Permission.QUEUE_START_UNREVIEWED.value in operators.permissions


@pytest.mark.asyncio
async def test_a_job_still_starts_immediately_with_auth_disabled(
    async_client, db_session, printer_factory, archive_factory, tmp_path, monkeypatch
):
    """A single-user installation has nothing to review; behaviour is unchanged."""
    printer = await printer_factory()
    source = tmp_path / "Bracket.3mf"
    with zipfile.ZipFile(source, "w") as sliced:
        sliced.writestr("Metadata/plate_1.gcode", "G90\n")
    archive = await archive_factory(printer.id, filename="Bracket.3mf", file_path="Bracket.3mf", with_run=False)
    monkeypatch.setattr(settings, "base_dir", tmp_path)

    response = await async_client.post("/api/v1/queue/", json={"archive_id": archive.id, "printer_id": printer.id})

    assert response.status_code == 200, response.text
    assert response.json()["manual_start"] is False


async def _queuer_with_a_staged_job(async_client, db_session, printer_factory) -> tuple[dict, dict, int]:
    """Auth on, a user who may only queue, and one job waiting for review."""
    setup = await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "review625admin", "admin_password": "AdminPass1!"},
    )
    assert setup.status_code == 200, setup.text
    admin_login = await async_client.post(
        "/api/v1/auth/login", json={"username": "review625admin", "password": "AdminPass1!"}
    )
    assert admin_login.status_code == 200, admin_login.text

    group = Group(
        name="Review 625 queuers",
        permissions=[
            Permission.QUEUE_CREATE.value,
            Permission.QUEUE_READ_OWN.value,
            Permission.QUEUE_UPDATE_OWN.value,
        ],
    )
    db_session.add(group)
    await db_session.commit()
    queuer = User(username="review625queuer", password_hash=get_password_hash("QueuerPass1!"))
    queuer.groups.append(group)
    db_session.add(queuer)
    await db_session.commit()
    await db_session.refresh(queuer)

    printer = await printer_factory()
    item = PrintQueueItem(
        printer_id=printer.id, status="pending", position=1, manual_start=True, created_by_id=queuer.id
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)

    login = await async_client.post(
        "/api/v1/auth/login", json={"username": "review625queuer", "password": "QueuerPass1!"}
    )
    assert login.status_code == 200, login.text
    return (
        {"Authorization": f"Bearer {login.json()['access_token']}"},
        {"Authorization": f"Bearer {admin_login.json()['access_token']}"},
        item.id,
    )


@pytest.mark.asyncio
async def test_a_queuer_cannot_clear_the_staging_flag_by_editing(async_client, db_session, printer_factory):
    """PATCH must not hand back the right /start refuses (#625)."""
    queuer, admin, item_id = await _queuer_with_a_staged_job(async_client, db_session, printer_factory)

    refused = await async_client.patch(f"/api/v1/queue/{item_id}", headers=queuer, json={"manual_start": False})
    assert refused.status_code == 403, refused.text
    db_session.expire_all()
    assert (await db_session.get(PrintQueueItem, item_id)).manual_start is True

    bulk = await async_client.patch(
        "/api/v1/queue/bulk", headers=queuer, json={"item_ids": [item_id], "manual_start": False}
    )
    assert bulk.status_code == 403, bulk.text
    db_session.expire_all()
    assert (await db_session.get(PrintQueueItem, item_id)).manual_start is True

    reviewed = await async_client.patch(f"/api/v1/queue/{item_id}", headers=admin, json={"manual_start": False})
    assert reviewed.status_code == 200, reviewed.text
    db_session.expire_all()
    released = await db_session.get(PrintQueueItem, item_id)
    assert (released.manual_start, released.manual_start_approved) == (False, True)
