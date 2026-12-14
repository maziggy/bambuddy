"""A connected app's access is checked on every request, not only taken back at revoke time (#3293 review).

Every way of ending an app's access deletes the record of the login tokens
handed to it, and every request with such a token checks that its record is
still there and that the app is still enabled and may still act as the user.
So a token stops working even when its record goes some other way (a user
deactivated and reactivated) or when a revoke commits while the token is
being minted. Download tokens and camera streams an app opens go with it, and
signing out with an app's token takes it off the user's list.
"""

from datetime import datetime, timedelta

from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import delete, select, update

from backend.app.core.auth import (
    _authenticated_user,
    app_bound,
    camera_stream_access,
    require_ownership_permission,
    stream_opener_still_allowed,
)
from backend.app.core.permissions import Permission
from backend.app.models.auth_ephemeral import AuthEphemeralToken, TokenType
from backend.app.models.connected_app import ConnectedApp
from backend.tests.integration.test_connected_apps import (
    _auth,
    _register,
    admin_token,  # noqa: F401 (fixture)
    operator,  # noqa: F401 (fixture)
)
from backend.tests.integration.test_connected_apps_native_3293 import _claims, _register_native, _sign_in

GRANTS = "/api/v1/connect/grants"


async def _me(async_client, token: str) -> int:
    return (await async_client.get("/api/v1/auth/me", headers=_auth(token))).status_code


async def _record(db_session, token: str) -> AuthEphemeralToken | None:
    db_session.expire_all()
    jti = _claims(token)["jti"]
    return (
        await db_session.execute(
            select(AuthEphemeralToken).where(
                AuthEphemeralToken.token == f"ca_{jti}", AuthEphemeralToken.token_type == TokenType.CONNECT_ACCESS
            )
        )
    ).scalar_one_or_none()


class TestDeactivatedUser:
    async def test_reactivating_the_user_does_not_bring_the_apps_token_back(
        self,
        async_client,
        admin_token,  # noqa: F811
        operator,  # noqa: F811
        db_session,
    ):
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        assert await _me(async_client, token) == 200

        for active in (False, True):
            response = await async_client.patch(
                f"/api/v1/users/{operator['id']}", headers=_auth(admin_token), json={"is_active": active}
            )
            assert response.status_code == 200, response.text

        assert await _record(db_session, token) is None
        assert await _me(async_client, token) == 401


class TestCheckedOnEveryRequest:
    """What a revoke committing during an exchange would leave behind: the
    token is minted, but the app was disabled, lost "May act as the user", or
    the user took their access back, after the exchange read them."""

    async def test_a_disabled_apps_token_is_refused(self, async_client, admin_token, operator, db_session):  # noqa: F811
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        await db_session.execute(update(ConnectedApp).where(ConnectedApp.id == app["id"]).values(enabled=False))
        await db_session.commit()
        assert await _record(db_session, token) is not None
        assert await _me(async_client, token) == 401

    async def test_a_server_apps_token_is_refused_once_it_may_no_longer_act_as_the_user(
        self,
        async_client,
        admin_token,  # noqa: F811
        operator,  # noqa: F811
        db_session,
    ):
        app = await _register(async_client, admin_token, can_act_as_user=True)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        assert await _me(async_client, token) == 200
        await db_session.execute(update(ConnectedApp).where(ConnectedApp.id == app["id"]).values(can_act_as_user=False))
        await db_session.commit()
        assert await _me(async_client, token) == 401

    async def test_a_token_without_its_record_is_refused(self, async_client, admin_token, operator, db_session):  # noqa: F811
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        await db_session.execute(
            delete(AuthEphemeralToken).where(AuthEphemeralToken.token_type == TokenType.CONNECT_ACCESS)
        )
        await db_session.commit()
        assert await _me(async_client, token) == 401
        # The user's own sign-in is not an app's and needs no record.
        assert await _me(async_client, operator["token"]) == 200

    async def test_the_exchange_records_the_token_it_hands_out(self, async_client, admin_token, operator, db_session):  # noqa: F811
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        record = await _record(db_session, token)
        assert record is not None and record.provider_id == app["id"]
        assert abs((record.expires_at - datetime.utcfromtimestamp(_claims(token)["exp"])).total_seconds()) < 1

    async def test_a_failed_exchange_leaves_no_record(self, async_client, admin_token, operator, db_session):  # noqa: F811
        from backend.tests.integration.test_connected_apps import _code
        from backend.tests.integration.test_connected_apps_native_3293 import _native_exchange

        app = await _register_native(async_client, admin_token)
        code, _ = await _code(async_client, operator["token"], app)
        response = await _native_exchange(async_client, app, code, "a-wrong-verifier-" + "x" * 40)
        assert response.status_code == 400
        db_session.expire_all()
        left = (
            await db_session.execute(
                select(AuthEphemeralToken).where(AuthEphemeralToken.token_type == TokenType.CONNECT_ACCESS)
            )
        ).all()
        assert left == []


class TestDownloadTokens:
    async def test_a_download_token_an_app_mints_is_bound_to_it(self, async_client, admin_token, operator):  # noqa: F811
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        checker = require_ownership_permission(Permission.LIBRARY_READ_ALL, Permission.LIBRARY_READ_OWN)
        try:
            await checker(credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))
            bound = app_bound(datetime.utcnow() + timedelta(minutes=5))
        finally:
            _authenticated_user.set(None)
        assert bound["provider_id"] == app["id"]
        assert bound["username"] == "shopworker"


class TestCameraStream:
    async def test_an_open_stream_ends_when_the_app_is_revoked(self, async_client, admin_token, db_session):  # noqa: F811
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, admin_token, app))["access_token"]
        response = await async_client.post("/api/v1/printers/camera/stream-token", headers=_auth(token))
        assert response.status_code == 200, response.text
        _, opener = await camera_stream_access(response.json()["token"])
        assert opener.app_id == app["id"]
        assert await stream_opener_still_allowed(opener, 1) is True

        response = await async_client.delete(f"{GRANTS}/{app['id']}", headers=_auth(admin_token))
        assert response.status_code == 204
        assert await stream_opener_still_allowed(opener, 1) is False

    async def test_the_users_own_stream_is_not_an_apps(self, async_client, admin_token):  # noqa: F811
        response = await async_client.post("/api/v1/printers/camera/stream-token", headers=_auth(admin_token))
        _, opener = await camera_stream_access(response.json()["token"])
        assert opener.app_id is None


class TestLogout:
    async def test_signing_out_with_an_apps_token_takes_it_off_the_list(
        self,
        async_client,
        admin_token,  # noqa: F811
        operator,  # noqa: F811
        db_session,
    ):
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        listed = (await async_client.get(GRANTS, headers=_auth(operator["token"]))).json()
        assert [g["signed_in_until"] is not None for g in listed] == [True]

        response = await async_client.post("/api/v1/auth/logout", headers=_auth(token))
        assert response.status_code == 200

        assert await _record(db_session, token) is None
        assert (await async_client.get(GRANTS, headers=_auth(operator["token"]))).json() == []
        assert await _me(async_client, token) == 401
