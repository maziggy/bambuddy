"""Who sees which pending uploads.

Users who may approve uploads (queue:create and library:upload) or who may
read every queue item see all pending uploads. Everyone else sees only the
uploads sent under their own account: the list, the count and the single
upload all follow the same rule, as do discarding one upload and discarding
all of them. An API key follows its owner.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import generate_api_key
from backend.app.models.api_key import APIKey
from backend.app.models.group import Group
from backend.app.models.pending_upload import PendingUpload

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _login(client: AsyncClient, username: str, password: str) -> dict[str, str]:
    response = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _user(client: AsyncClient, admin: dict[str, str], username: str, group_id: int) -> int:
    response = await client.post(
        "/api/v1/users/",
        headers=admin,
        json={"username": username, "password": "Visibility1!", "group_ids": [group_id]},
    )
    return response.json()["id"]


async def _upload(db: AsyncSession, filename: str, owner_id: int | None) -> int:
    pending = PendingUpload(
        filename=filename,
        file_path=f"/test/pending/{filename}",
        file_size=1,
        source_ip="192.168.1.50",
        status="pending",
        uploaded_by_id=owner_id,
    )
    db.add(pending)
    await db.commit()
    await db.refresh(pending)
    return pending.id


@pytest.fixture
async def world(async_client: AsyncClient, db_session: AsyncSession):
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "uploadadmin", "admin_password": "AdminPass1!"},
    )
    admin = await _login(async_client, "uploadadmin", "AdminPass1!")
    groups = {g["name"]: g["id"] for g in (await async_client.get("/api/v1/groups/", headers=admin)).json()}

    viewer_id = await _user(async_client, admin, "viewer_a", groups["Viewers"])
    other_viewer_id = await _user(async_client, admin, "viewer_b", groups["Viewers"])
    reviewer_id = await _user(async_client, admin, "reviewer", groups["Operators"])

    uploads = {
        "own": await _upload(db_session, "own.3mf", viewer_id),
        "other": await _upload(db_session, "other.3mf", other_viewer_id),
        "ownerless": await _upload(db_session, "ownerless.3mf", None),
    }
    return {
        "admin": admin,
        "viewer": await _login(async_client, "viewer_a", "Visibility1!"),
        "reviewer": await _login(async_client, "reviewer", "Visibility1!"),
        "viewer_id": viewer_id,
        "reviewer_id": reviewer_id,
        "uploads": uploads,
    }


async def _add_to_viewers(db: AsyncSession, *permissions: str) -> None:
    viewers = await db.scalar(select(Group).where(Group.name == "Viewers"))
    viewers.permissions = [*viewers.permissions, *permissions]
    await db.commit()


async def _key(db: AsyncSession, owner_id: int) -> dict[str, str]:
    full_key, key_hash, key_prefix = generate_api_key()
    db.add(
        APIKey(
            name="uploads key",
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=owner_id,
            can_read_status=True,
            can_queue=True,
            can_manage_library=True,
        )
    )
    await db.commit()
    return {"X-API-Key": full_key}


async def _status(db: AsyncSession, upload_id: int) -> str:
    pending = await db.get(PendingUpload, upload_id)
    await db.refresh(pending)
    return pending.status


async def _listed(client: AsyncClient, headers: dict[str, str]) -> set[str]:
    response = await client.get("/api/v1/pending-uploads/", headers=headers)
    assert response.status_code == 200
    return {item["filename"] for item in response.json()}


async def _count(client: AsyncClient, headers: dict[str, str]) -> int:
    response = await client.get("/api/v1/pending-uploads/count", headers=headers)
    assert response.status_code == 200
    return response.json()["count"]


async def test_viewer_lists_and_counts_only_own_uploads(async_client, world):
    assert await _listed(async_client, world["viewer"]) == {"own.3mf"}
    assert await _count(async_client, world["viewer"]) == 1


async def test_viewer_gets_404_for_other_and_ownerless_uploads(async_client, world):
    uploads = world["uploads"]
    own = await async_client.get(f"/api/v1/pending-uploads/{uploads['own']}", headers=world["viewer"])
    assert own.status_code == 200
    assert own.json()["filename"] == "own.3mf"
    for name in ("other", "ownerless"):
        response = await async_client.get(f"/api/v1/pending-uploads/{uploads[name]}", headers=world["viewer"])
        assert response.status_code == 404


async def test_user_who_may_approve_sees_every_upload(async_client, world):
    every = {"own.3mf", "other.3mf", "ownerless.3mf"}
    assert await _listed(async_client, world["reviewer"]) == every
    assert await _count(async_client, world["reviewer"]) == 3
    response = await async_client.get(f"/api/v1/pending-uploads/{world['uploads']['other']}", headers=world["reviewer"])
    assert response.status_code == 200


async def test_admin_sees_every_upload(async_client, world):
    assert await _listed(async_client, world["admin"]) == {"own.3mf", "other.3mf", "ownerless.3mf"}
    assert await _count(async_client, world["admin"]) == 3


async def test_read_all_without_approving_sees_every_upload(async_client, db_session, world):
    await _add_to_viewers(db_session, "queue:read_all")
    assert await _listed(async_client, world["viewer"]) == {"own.3mf", "other.3mf", "ownerless.3mf"}


@pytest.mark.parametrize("permission", ["queue:create", "library:upload"])
async def test_one_of_the_two_approve_permissions_is_not_enough(async_client, db_session, world, permission):
    await _add_to_viewers(db_session, permission)
    assert await _listed(async_client, world["viewer"]) == {"own.3mf"}
    assert await _count(async_client, world["viewer"]) == 1


async def test_api_key_sees_what_its_owner_sees(async_client, db_session, world):
    headers = await _key(db_session, world["viewer_id"])
    assert await _listed(async_client, headers) == {"own.3mf"}
    assert await _count(async_client, headers) == 1
    response = await async_client.get(f"/api/v1/pending-uploads/{world['uploads']['other']}", headers=headers)
    assert response.status_code == 404


async def test_api_key_of_a_user_who_may_approve_sees_every_upload(async_client, db_session, world):
    headers = await _key(db_session, world["reviewer_id"])
    assert await _listed(async_client, headers) == {"own.3mf", "other.3mf", "ownerless.3mf"}
    assert await _count(async_client, headers) == 3


async def test_discard_all_only_discards_visible_uploads(async_client, db_session, world):
    await _add_to_viewers(db_session, "queue:delete_all")
    response = await async_client.delete("/api/v1/pending-uploads/discard-all", headers=world["viewer"])
    assert response.status_code == 200
    assert response.json() == {"discarded": 1}
    uploads = world["uploads"]
    assert await _status(db_session, uploads["own"]) == "discarded"
    assert await _status(db_session, uploads["other"]) == "pending"
    assert await _status(db_session, uploads["ownerless"]) == "pending"


async def test_discard_one_refuses_uploads_the_caller_cannot_see(async_client, db_session, world):
    await _add_to_viewers(db_session, "queue:delete_all")
    uploads = world["uploads"]
    response = await async_client.delete(f"/api/v1/pending-uploads/{uploads['other']}", headers=world["viewer"])
    assert response.status_code == 404
    assert await _status(db_session, uploads["other"]) == "pending"
    response = await async_client.delete(f"/api/v1/pending-uploads/{uploads['own']}", headers=world["viewer"])
    assert response.status_code == 200
    assert await _status(db_session, uploads["own"]) == "discarded"


async def test_admin_discard_all_discards_every_upload(async_client, world):
    response = await async_client.delete("/api/v1/pending-uploads/discard-all", headers=world["admin"])
    assert response.json() == {"discarded": 3}
