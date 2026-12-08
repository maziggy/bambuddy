"""Removing the library file once it prints takes the library's delete permission (#3880).

A job queued with ``cleanup_library_after_dispatch`` deletes its library file when the print
starts, so POST /queue/ asks what the library's delete route asks: library:delete_all for any
file, library:delete_own for a file the caller created, delete_all for a file nobody owns. It
covers every file the job may consume (each alternative too), skips external files (the
scheduler never removes them), and leaves jobs without the flag, and auth switched off, alone.
API keys answer as their owner, narrowed to the key's library scope.
"""

import pytest
from sqlalchemy import select

from backend.app.core.auth import generate_api_key
from backend.app.models.api_key import APIKey
from backend.app.models.print_queue import PrintQueueItem
from backend.tests.integration import test_clears_plate_permission_3576 as clears_plate

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

file_factory = clears_plate.file_factory

DETAIL = "Removing the file once it prints requires library:delete_all, or library:delete_own on your own file"

# What every user here needs to queue a library file; only the delete permission differs.
BASE_PERMISSIONS = [
    "printers:read",
    "queue:create",
    "queue:read_own",
    "library:read_all",
    "library:upload",
    "archives:read_all",
    "archives:reprint_all",
]


@pytest.fixture
async def users(async_client):
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "cleanupadmin", "admin_password": "AdminPass1!"},
    )
    login = await async_client.post("/api/v1/auth/login", json={"username": "cleanupadmin", "password": "AdminPass1!"})
    admin = {"Authorization": f"Bearer {login.json()['access_token']}"}
    return {
        "admin": {"headers": admin},
        "none": await clears_plate._user(async_client, admin, "nodelete", BASE_PERMISSIONS),
        "own": await clears_plate._user(async_client, admin, "deleteown", [*BASE_PERMISSIONS, "library:delete_own"]),
        "all": await clears_plate._user(async_client, admin, "deleteall", [*BASE_PERMISSIONS, "library:delete_all"]),
    }


async def _queue(client, who: dict, payload: dict):
    return await client.post("/api/v1/queue/", headers=who["headers"], json=payload)


def _refused(response) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == DETAIL


async def _stored_flag(db_session, item_id: int) -> bool:
    db_session.expire_all()
    item = (await db_session.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
    return item.cleanup_library_after_dispatch


class TestSingleFile:
    async def test_no_delete_permission_is_refused_even_on_the_own_file(self, async_client, users, file_factory):
        own = await file_factory(created_by_id=users["none"]["id"])

        _refused(
            await _queue(
                async_client, users["none"], {"library_file_id": own.id, "cleanup_library_after_dispatch": True}
            )
        )

    async def test_delete_own_is_refused_on_another_users_file(self, async_client, users, file_factory):
        theirs = await file_factory(created_by_id=users["all"]["id"])

        _refused(
            await _queue(
                async_client, users["own"], {"library_file_id": theirs.id, "cleanup_library_after_dispatch": True}
            )
        )

    async def test_delete_own_may_remove_the_own_file(self, async_client, users, file_factory, db_session):
        own = await file_factory(created_by_id=users["own"]["id"])

        response = await _queue(
            async_client, users["own"], {"library_file_id": own.id, "cleanup_library_after_dispatch": True}
        )

        assert response.status_code == 200, response.text
        assert await _stored_flag(db_session, response.json()["id"]) is True

    async def test_delete_all_may_remove_another_users_file(self, async_client, users, file_factory, db_session):
        theirs = await file_factory(created_by_id=users["own"]["id"])

        response = await _queue(
            async_client, users["all"], {"library_file_id": theirs.id, "cleanup_library_after_dispatch": True}
        )

        assert response.status_code == 200, response.text
        assert await _stored_flag(db_session, response.json()["id"]) is True

    async def test_a_file_without_an_owner_needs_delete_all(self, async_client, users, file_factory):
        ownerless = await file_factory(created_by_id=None)
        payload = {"library_file_id": ownerless.id, "cleanup_library_after_dispatch": True}

        _refused(await _queue(async_client, users["own"], payload))
        assert (await _queue(async_client, users["all"], payload)).status_code == 200

    async def test_without_the_flag_nothing_changes(self, async_client, users, file_factory, db_session):
        theirs = await file_factory(created_by_id=users["all"]["id"])

        for payload in (
            {"library_file_id": theirs.id},
            {"library_file_id": theirs.id, "cleanup_library_after_dispatch": False},
        ):
            response = await _queue(async_client, users["none"], payload)
            assert response.status_code == 200, response.text
            assert await _stored_flag(db_session, response.json()["id"]) is False

    async def test_an_admin_may_remove_any_file(self, async_client, users, file_factory):
        theirs = await file_factory(created_by_id=users["own"]["id"])

        response = await _queue(
            async_client, users["admin"], {"library_file_id": theirs.id, "cleanup_library_after_dispatch": True}
        )

        assert response.status_code == 200, response.text

    async def test_a_job_with_an_archive_prints_from_it_so_the_file_needs_nothing(
        self, async_client, users, file_factory, db_session
    ):
        """With both set, the scheduler prints the archive and never removes the library file."""
        from backend.app.models.archive import PrintArchive

        archive = PrintArchive(
            filename="kept.gcode.3mf", file_path="archive/kept.gcode.3mf", file_size=1, status="completed"
        )
        db_session.add(archive)
        await db_session.commit()
        theirs = await file_factory(created_by_id=users["all"]["id"])

        response = await _queue(
            async_client,
            users["none"],
            {"archive_id": archive.id, "library_file_id": theirs.id, "cleanup_library_after_dispatch": True},
        )

        assert response.status_code == 200, response.text

    async def test_an_external_file_is_never_removed_so_it_needs_nothing(self, async_client, users, file_factory):
        external = await file_factory(created_by_id=users["all"]["id"], is_external=True)

        response = await _queue(
            async_client, users["none"], {"library_file_id": external.id, "cleanup_library_after_dispatch": True}
        )

        assert response.status_code == 200, response.text


class TestDirectPrint:
    async def test_the_built_in_operators_role_still_direct_prints_its_upload(self, async_client, file_factory):
        """The printer card's Direct Print queues the user's own upload with the flag set."""
        await async_client.post(
            "/api/v1/auth/setup",
            json={"auth_enabled": True, "admin_username": "dpadmin", "admin_password": "AdminPass1!"},
        )
        login = await async_client.post("/api/v1/auth/login", json={"username": "dpadmin", "password": "AdminPass1!"})
        admin = {"Authorization": f"Bearer {login.json()['access_token']}"}
        groups = (await async_client.get("/api/v1/groups/", headers=admin)).json()
        operators = next(g for g in groups if g["name"] == "Operators")
        created = await async_client.post(
            "/api/v1/users/",
            headers=admin,
            json={"username": "operator", "password": "Testpass1!", "group_ids": [operators["id"]]},
        )
        assert created.status_code in (200, 201), created.text
        session = await async_client.post("/api/v1/auth/login", json={"username": "operator", "password": "Testpass1!"})
        operator = {"headers": {"Authorization": f"Bearer {session.json()['access_token']}"}}
        upload = await file_factory(created_by_id=session.json()["user"]["id"])

        response = await _queue(
            async_client, operator, {"library_file_id": upload.id, "cleanup_library_after_dispatch": True}
        )

        assert response.status_code == 200, response.text


class TestAlternatives:
    """The alternative that prints becomes the job's file, so each one must be removable."""

    async def _files(self, printer_factory, file_factory, first_owner, second_owner):
        await printer_factory(model="H2S")
        await printer_factory(model="H2C")
        return (
            await file_factory("H2S", created_by_id=first_owner),
            await file_factory("H2C", created_by_id=second_owner),
        )

    async def test_one_foreign_alternative_refuses_delete_own(self, async_client, users, printer_factory, file_factory):
        mine, theirs = await self._files(printer_factory, file_factory, users["own"]["id"], users["all"]["id"])
        payload = {
            "variants": [{"library_file_id": mine.id}, {"library_file_id": theirs.id}],
            "cleanup_library_after_dispatch": True,
        }

        _refused(await _queue(async_client, users["own"], payload))
        assert (await _queue(async_client, users["all"], payload)).status_code == 200

    async def test_all_own_alternatives_pass_delete_own(self, async_client, users, printer_factory, file_factory):
        a, b = await self._files(printer_factory, file_factory, users["own"]["id"], users["own"]["id"])
        payload = {
            "variants": [{"library_file_id": a.id}, {"library_file_id": b.id}],
            "cleanup_library_after_dispatch": True,
        }

        response = await _queue(async_client, users["own"], payload)

        assert response.status_code == 200, response.text


class TestApiKeys:
    async def _key(self, db_session, owner_id: int, can_manage_library: bool = True) -> dict:
        full_key, key_hash, key_prefix = generate_api_key()
        db_session.add(
            APIKey(
                name="cleanup",
                key_hash=key_hash,
                key_prefix=key_prefix,
                user_id=owner_id,
                can_queue=True,
                can_read_status=True,
                can_manage_library=can_manage_library,
            )
        )
        await db_session.commit()
        return {"headers": {"X-API-Key": full_key}}

    async def test_a_key_acts_as_its_owner(self, async_client, users, file_factory, db_session):
        key = await self._key(db_session, users["own"]["id"])
        own = await file_factory(created_by_id=users["own"]["id"])
        theirs = await file_factory(created_by_id=users["all"]["id"])

        response = await _queue(async_client, key, {"library_file_id": own.id, "cleanup_library_after_dispatch": True})
        assert response.status_code == 200, response.text
        _refused(
            await _queue(async_client, key, {"library_file_id": theirs.id, "cleanup_library_after_dispatch": True})
        )

    async def test_a_key_whose_owner_has_delete_all_reaches_any_file(
        self, async_client, users, file_factory, db_session
    ):
        key = await self._key(db_session, users["all"]["id"])
        theirs = await file_factory(created_by_id=users["own"]["id"])

        response = await _queue(
            async_client, key, {"library_file_id": theirs.id, "cleanup_library_after_dispatch": True}
        )

        assert response.status_code == 200, response.text

    async def test_a_key_without_the_library_scope_is_refused(self, async_client, users, file_factory, db_session):
        key = await self._key(db_session, users["all"]["id"], can_manage_library=False)
        own = await file_factory(created_by_id=users["all"]["id"])

        # The same key may queue the file; only removing it afterwards takes the library scope.
        assert (await _queue(async_client, key, {"library_file_id": own.id})).status_code == 200
        _refused(await _queue(async_client, key, {"library_file_id": own.id, "cleanup_library_after_dispatch": True}))

    async def test_a_legacy_key_without_an_owner_follows_its_scope(self, async_client, users, file_factory, db_session):
        """A key from before key owners existed owns nothing, so its library scope decides."""
        theirs = await file_factory(created_by_id=users["own"]["id"])
        payload = {"library_file_id": theirs.id, "cleanup_library_after_dispatch": True}

        scoped = await self._key(db_session, None)
        assert (await _queue(async_client, scoped, payload)).status_code == 200
        unscoped = await self._key(db_session, None, can_manage_library=False)
        _refused(await _queue(async_client, unscoped, payload))

    async def test_an_ownerless_key_with_delete_own_does_not_own_an_ownerless_file(
        self, async_client, users, file_factory, db_session, monkeypatch
    ):
        """A key without an owner owns nothing, so delete_own covers no file, not even one nobody owns.

        Its scope flag grants delete_own and delete_all together, so the key is narrowed to
        delete_own here; otherwise its missing owner and the file's would compare equal.
        """
        from backend.app.core import auth

        effective = auth.apikey_effective_permissions

        def without_delete_all(api_key, owner=None):
            return [p for p in effective(api_key, owner) if p != "library:delete_all"]

        monkeypatch.setattr(auth, "apikey_effective_permissions", without_delete_all)
        ownerless = await file_factory(created_by_id=None)
        key = await self._key(db_session, None)

        _refused(
            await _queue(async_client, key, {"library_file_id": ownerless.id, "cleanup_library_after_dispatch": True})
        )


class TestAuthOff:
    async def test_with_auth_off_anyone_may_set_it(self, async_client, file_factory, db_session):
        some_file = await file_factory(created_by_id=None)

        response = await async_client.post(
            "/api/v1/queue/", json={"library_file_id": some_file.id, "cleanup_library_after_dispatch": True}
        )

        assert response.status_code == 200, response.text
        assert await _stored_flag(db_session, response.json()["id"]) is True
