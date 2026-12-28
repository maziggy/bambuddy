"""A library folder has an owner, so ``library:read_own`` finally means something (#624).

Before this, the folder tree returned every folder to everyone — and the tree is
also the upload-target picker, so it disclosed other people's project structure.

The rule under test:

- mine and shared folders, plus folders that hold my own files,
- plus folders without an owner (everything that existed before the upgrade),
- everything, for a caller with ``library:read_all``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture
async def users(db_session):
    from backend.app.core.auth import create_access_token, get_password_hash
    from backend.app.models.group import Group
    from backend.app.models.settings import Settings
    from backend.app.models.user import User

    db_session.add(Settings(key="auth_enabled", value="true"))
    await db_session.commit()

    admin_group = (await db_session.execute(select(Group).where(Group.name == "Administrators"))).scalar_one()
    operator_group = (await db_session.execute(select(Group).where(Group.name == "Operators"))).scalar_one()
    password_hash = get_password_hash("password")

    def _user(name: str, group) -> User:
        user = User(username=name, password_hash=password_hash, is_active=True)
        user.groups.append(group)
        return user

    alice = _user("alice_lib", operator_group)
    bob = _user("bob_lib", operator_group)
    admin = _user("admin_lib", admin_group)
    db_session.add_all([alice, bob, admin])
    await db_session.commit()

    return {
        "alice": alice,
        "bob": bob,
        "alice_headers": {"Authorization": f"Bearer {create_access_token(data={'sub': alice.username})}"},
        "bob_headers": {"Authorization": f"Bearer {create_access_token(data={'sub': bob.username})}"},
        "admin_headers": {"Authorization": f"Bearer {create_access_token(data={'sub': admin.username})}"},
    }


@pytest.fixture
async def folders(db_session, users):
    from backend.app.models.library import LibraryFile, LibraryFolder

    rows = {
        "alice": LibraryFolder(name="Alice", created_by_id=users["alice"].id),
        "bob": LibraryFolder(name="Bob", created_by_id=users["bob"].id),
        "shared": LibraryFolder(name="Shared", created_by_id=users["bob"].id, shared=True),
        "unowned": LibraryFolder(name="Unowned", created_by_id=None),
    }
    db_session.add_all(rows.values())
    await db_session.commit()

    # Bob's second folder, but holding a file Alice uploaded there.
    hosted = LibraryFolder(name="Bob with Alice's file", created_by_id=users["bob"].id)
    db_session.add(hosted)
    await db_session.commit()
    db_session.add(
        LibraryFile(
            filename="alice_part.txt",
            file_path="data/archive/library/files/alice_part.txt",
            file_type="txt",
            file_size=10,
            folder_id=hosted.id,
            created_by_id=users["alice"].id,
        )
    )
    await db_session.commit()
    rows["hosted"] = hosted
    return rows


async def _visible_names(async_client, headers) -> set[str]:
    response = await async_client.get("/api/v1/library/folders", headers=headers)
    assert response.status_code == 200, response.text

    names: set[str] = set()

    def _walk(items):
        for item in items:
            names.add(item["name"])
            _walk(item.get("children") or [])

    _walk(response.json())
    return names


async def test_a_reader_sees_their_own_shared_and_hosted_folders(async_client, folders, users):
    assert await _visible_names(async_client, users["alice_headers"]) == {
        "Alice",
        "Shared",
        "Unowned",
        "Bob with Alice's file",
    }


async def test_a_reader_does_not_see_another_users_private_folder(async_client, folders, users):
    assert "Bob" not in await _visible_names(async_client, users["alice_headers"])
    assert "Alice" not in await _visible_names(async_client, users["bob_headers"])


async def test_an_administrator_still_sees_every_folder(async_client, folders, users):
    assert await _visible_names(async_client, users["admin_headers"]) == {
        "Alice",
        "Bob",
        "Shared",
        "Unowned",
        "Bob with Alice's file",
    }


async def test_new_folders_belong_to_their_creator(async_client, db_session, users):
    from backend.app.models.library import LibraryFolder

    # Plain ids: expire_all() below expires every attribute, and reading one back
    # outside greenlet_spawn raises MissingGreenlet.
    alice_id = users["alice"].id
    response = await async_client.post(
        "/api/v1/library/folders", json={"name": "Alice new"}, headers=users["alice_headers"]
    )

    assert response.status_code == 200, response.text
    assert response.json()["created_by_id"] == alice_id
    assert response.json()["shared"] is False
    db_session.expire_all()
    created = await db_session.scalar(select(LibraryFolder).where(LibraryFolder.name == "Alice new"))
    assert created.created_by_id == alice_id


async def test_only_an_administrator_may_share_or_reassign(async_client, db_session, folders, users):
    from backend.app.models.library import LibraryFolder

    folder_id = folders["alice"].id
    denied = await async_client.put(
        f"/api/v1/library/folders/{folder_id}", json={"shared": True}, headers=users["alice_headers"]
    )
    assert denied.status_code == 403, denied.text

    allowed = await async_client.put(
        f"/api/v1/library/folders/{folder_id}", json={"shared": True}, headers=users["admin_headers"]
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["shared"] is True
    db_session.expire_all()
    assert (await db_session.get(LibraryFolder, folder_id)).shared is True


async def test_clearing_the_owner_makes_a_folder_visible_to_everyone(async_client, db_session, folders, users):
    from backend.app.models.library import LibraryFolder

    folder_id = folders["bob"].id
    response = await async_client.put(
        f"/api/v1/library/folders/{folder_id}",
        json={"created_by_id": 0},
        headers=users["admin_headers"],
    )

    assert response.status_code == 200, response.text
    assert response.json()["created_by_id"] is None
    db_session.expire_all()
    assert (await db_session.get(LibraryFolder, folder_id)).created_by_id is None
    assert "Bob" in await _visible_names(async_client, users["alice_headers"])


async def test_a_visible_child_under_a_hidden_parent_stays_reachable(async_client, db_session, users):
    """Promoting the child to a root beats hiding it behind an invisible parent."""
    from backend.app.models.library import LibraryFolder

    hidden = LibraryFolder(name="Bob private parent", created_by_id=users["bob"].id)
    db_session.add(hidden)
    await db_session.commit()
    child = LibraryFolder(name="Alice child", parent_id=hidden.id, created_by_id=users["alice"].id)
    db_session.add(child)
    await db_session.commit()

    assert "Alice child" in await _visible_names(async_client, users["alice_headers"])
    assert "Bob private parent" not in await _visible_names(async_client, users["alice_headers"])


async def test_a_hidden_folder_cannot_be_read_by_its_id(async_client, folders, users):
    """Knowing a folder id is not a permission."""
    refused = await async_client.get(f"/api/v1/library/folders/{folders['bob'].id}", headers=users["alice_headers"])
    assert refused.status_code == 404, refused.text

    allowed = await async_client.get(f"/api/v1/library/folders/{folders['alice'].id}", headers=users["alice_headers"])
    assert allowed.status_code == 200, allowed.text


async def test_the_archive_folder_listing_applies_the_same_rule(async_client, db_session, users, archive_factory):
    from backend.app.models.library import LibraryFolder

    # Owned by Alice: the listing needs an archive she may read before the folders
    # hanging off it are even considered.
    archive = await archive_factory(None, created_by_id=users["alice"].id, with_run=False)
    db_session.add(LibraryFolder(name="Bob archive folder", archive_id=archive.id, created_by_id=users["bob"].id))
    db_session.add(LibraryFolder(name="Shared archive folder", archive_id=archive.id, shared=True))
    await db_session.commit()

    response = await async_client.get(
        f"/api/v1/library/folders/by-archive/{archive.id}", headers=users["alice_headers"]
    )

    assert response.status_code == 200, response.text
    listed = {row["name"] for row in response.json()}
    assert "Shared archive folder" in listed
    assert "Bob archive folder" not in listed
