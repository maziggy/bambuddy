"""What a connected app can do with its login token, and who can lock it out (#3293 review).

A login token handed to an app ends with the sign-in that approved it and with
the app's access. These lock down that it can't mint a credential that outlives
either: no API key and no long-lived token, and the short-lived tokens it mints
(websocket, media, camera stream) expire with it and go when its access is
revoked, and the sockets it opened close with that. It can't sign its user in
to another app either. And that failed exchanges for a mobile or desktop app's public client
ID count per caller, so nobody can lock every user of the app out.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete, func, select

from backend.app.api.routes import connected_apps as connected_apps_route
from backend.app.core.auth import websocket_token_app
from backend.app.core.websocket import ConnectionManager
from backend.app.models.auth_ephemeral import AuthEphemeralToken, AuthRateLimitEvent, EventType, TokenType
from backend.tests.integration.test_connected_apps import (
    _auth,
    _authorize,
    _code,
    _pkce,
    _register,
    admin_token,  # noqa: F401 (fixture)
    operator,  # noqa: F401 (fixture)
)
from backend.tests.integration.test_connected_apps_native_3293 import (
    _claims,
    _native_exchange,
    _register_native,
    _sign_in,
)

MINT_ROUTES = {
    TokenType.WEBSOCKET: "/api/v1/auth/ws-token",
    TokenType.MEDIA: "/api/v1/auth/media-token",
    TokenType.CAMERA_STREAM: "/api/v1/printers/camera/stream-token",
}


async def _app_token(async_client, admin_token, user_token, **overrides) -> tuple[dict, str]:
    app = await _register_native(async_client, admin_token, **overrides)
    return app, (await _sign_in(async_client, user_token, app))["access_token"]


async def _mint_all(async_client, token: str) -> dict[str, str]:
    minted = {}
    for token_type, route in MINT_ROUTES.items():
        response = await async_client.post(route, headers=_auth(token))
        assert response.status_code == 200, (route, response.text)
        minted[token_type] = response.json()["token"]
    return minted


async def _rows(db_session, tokens) -> list[AuthEphemeralToken]:
    db_session.expire_all()
    result = await db_session.execute(select(AuthEphemeralToken).where(AuthEphemeralToken.token.in_(list(tokens))))
    return list(result.scalars().all())


class TestNoLastingCredentials:
    async def test_an_app_token_creates_no_api_key(self, async_client, admin_token):
        _, token = await _app_token(async_client, admin_token, admin_token)
        response = await async_client.post("/api/v1/api-keys/", headers=_auth(token), json={"name": "from the app"})
        assert response.status_code == 403
        assert "connected app" in response.json()["detail"]
        # The admin's own sign-in still can.
        own = await async_client.post("/api/v1/api-keys/", headers=_auth(admin_token), json={"name": "own"})
        assert own.status_code == 200, own.text

    async def test_an_app_token_changes_no_api_key(self, async_client, admin_token):
        key = (await async_client.post("/api/v1/api-keys/", headers=_auth(admin_token), json={"name": "own"})).json()
        _, token = await _app_token(async_client, admin_token, admin_token)
        response = await async_client.patch(
            f"/api/v1/api-keys/{key['id']}", headers=_auth(token), json={"name": "renamed by the app"}
        )
        assert response.status_code == 403

    async def test_an_app_token_creates_no_long_lived_token(self, async_client, admin_token):
        _, token = await _app_token(async_client, admin_token, admin_token)
        response = await async_client.post(
            "/api/v1/auth/tokens",
            headers=_auth(token),
            json={"name": "from the app", "expires_in_days": 30, "scope": "camera_stream"},
        )
        assert response.status_code == 403


class TestShortLivedTokensFollowTheApp:
    async def test_they_expire_with_the_app_token(self, async_client, admin_token, operator, db_session):
        app, token = await _app_token(async_client, admin_token, operator["token"])
        until = datetime.fromtimestamp(_claims(token)["exp"], tz=timezone.utc).replace(tzinfo=None)
        rows = await _rows(db_session, (await _mint_all(async_client, token)).values())
        assert len(rows) == len(MINT_ROUTES)
        for row in rows:
            assert row.expires_at.replace(tzinfo=None) <= until, row.token_type
            assert row.provider_id == app["id"], row.token_type
            assert row.username == "shopworker", row.token_type

    async def test_a_users_own_tokens_are_not_bound(self, async_client, admin_token, operator, db_session):
        rows = await _rows(db_session, (await _mint_all(async_client, operator["token"])).values())
        assert [row.provider_id for row in rows] == [None] * len(MINT_ROUTES)

    async def test_disabling_the_app_deletes_them(self, async_client, admin_token, operator, db_session):
        app, token = await _app_token(async_client, admin_token, operator["token"])
        minted = await _mint_all(async_client, token)
        own = await _mint_all(async_client, operator["token"])
        await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"enabled": False}
        )
        assert await _rows(db_session, minted.values()) == []
        assert len(await _rows(db_session, own.values())) == len(MINT_ROUTES)

    async def test_the_user_revoking_the_app_deletes_only_theirs(self, async_client, admin_token, operator, db_session):
        app = await _register_native(async_client, admin_token)
        theirs = await _mint_all(async_client, (await _sign_in(async_client, operator["token"], app))["access_token"])
        admins = await _mint_all(async_client, (await _sign_in(async_client, admin_token, app))["access_token"])
        response = await async_client.delete(f"/api/v1/connect/grants/{app['id']}", headers=_auth(operator["token"]))
        assert response.status_code == 204
        assert await _rows(db_session, theirs.values()) == []
        assert len(await _rows(db_session, admins.values())) == len(MINT_ROUTES)


class TestAnAppSignsInNoOtherApp:
    """An app's login token would get a code for another app, whose token then
    outlives the first app's revocation."""

    async def test_authorize_refuses_an_app_token(self, async_client, admin_token, operator):
        _, token = await _app_token(async_client, admin_token, operator["token"])
        other = await _register_native(async_client, admin_token, name="Other app")
        _, challenge = _pkce()
        response = await _authorize(async_client, token, other, challenge)
        assert response.status_code == 403
        assert "connected app" in response.json()["detail"]

    async def test_the_consent_screen_refuses_it_too(self, async_client, admin_token, operator):
        _, token = await _app_token(async_client, admin_token, operator["token"])
        other = await _register_native(async_client, admin_token, name="Other app")
        response = await async_client.get(
            "/api/v1/connect/authorize/info",
            headers=_auth(token),
            params={"client_id": other["client_id"], "redirect_uri": other["redirect_uri"]},
        )
        assert response.status_code == 403

    async def test_the_users_own_sign_in_still_can(self, async_client, admin_token, operator):
        other = await _register_native(async_client, admin_token, name="Other app")
        await _code(async_client, operator["token"], other)


def _socket(app_id=None, user_id=None) -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(bambuddy_app_id=app_id, bambuddy_principal_user_id=user_id), close=AsyncMock()
    )


class TestRevokingClosesTheAppsSockets:
    """A socket is checked only when it connects: revoking an app's access
    closes the ones it opened, and only those."""

    async def test_close_app_closes_only_that_apps_sockets(self):
        manager = ConnectionManager()
        app_a, app_b, own, other_user = _socket(1, 7), _socket(2, 7), _socket(None, 7), _socket(1, 8)
        manager.active_connections = [app_a, app_b, own, other_user]
        await manager.close_app(1, 7)
        assert manager.active_connections == [app_b, own, other_user]
        app_a.close.assert_awaited_once()
        await manager.close_app(1)
        assert manager.active_connections == [app_b, own]

    async def test_the_socket_knows_its_app(self, async_client, admin_token, operator):
        app, token = await _app_token(async_client, admin_token, operator["token"])
        minted = (await async_client.post("/api/v1/auth/ws-token", headers=_auth(token))).json()["token"]
        own = (await async_client.post("/api/v1/auth/ws-token", headers=_auth(operator["token"]))).json()["token"]
        assert await websocket_token_app(minted) == app["id"]
        assert await websocket_token_app(own) is None

    async def test_disabling_and_deleting_close_them(self, async_client, admin_token):
        app = await _register_native(async_client, admin_token)
        with patch.object(connected_apps_route.ws_manager, "close_app", AsyncMock()) as close_app:
            await async_client.patch(
                f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"enabled": False}
            )
            close_app.assert_awaited_once_with(app["id"], None)
            await async_client.delete(f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token))
            assert close_app.await_count == 2

    async def test_the_user_revoking_closes_only_theirs(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        await _sign_in(async_client, operator["token"], app)
        with patch.object(connected_apps_route.ws_manager, "close_app", AsyncMock()) as close_app:
            response = await async_client.delete(
                f"/api/v1/connect/grants/{app['id']}", headers=_auth(operator["token"])
            )
            assert response.status_code == 204
            close_app.assert_awaited_once_with(app["id"], operator["id"])


async def _failures(db_session, key: str, event_type: str) -> int:
    db_session.expire_all()
    return (
        await db_session.execute(
            select(func.count())
            .select_from(AuthRateLimitEvent)
            .where(AuthRateLimitEvent.username == key, AuthRateLimitEvent.event_type == event_type)
        )
    ).scalar_one()


class TestNobodyLocksANativeAppOut:
    async def test_failures_for_a_native_app_count_per_caller_only(
        self, async_client, admin_token, operator, db_session
    ):
        app = await _register_native(async_client, admin_token)
        for _ in range(25):
            response = await _native_exchange(async_client, app, "not-a-code", "x" * 43)
            assert response.status_code in (400, 429)
        assert await _failures(db_session, app["client_id"], EventType.CONNECT_TOKEN_CLIENT) == 0

        # The caller who failed is limited; a user anywhere else is not.
        await db_session.execute(
            delete(AuthRateLimitEvent).where(AuthRateLimitEvent.event_type == EventType.CONNECT_TOKEN_IP)
        )
        await db_session.commit()
        code, verifier = await _code(async_client, operator["token"], app)
        response = await _native_exchange(async_client, app, code, verifier)
        assert response.status_code == 200, response.text

    async def test_failures_for_a_server_app_still_count_per_app(self, async_client, admin_token, db_session):
        app = await _register(async_client, admin_token)
        payload = {
            "grant_type": "authorization_code",
            "code": "not-a-code",
            "redirect_uri": app["redirect_uri"],
            "client_id": app["client_id"],
            "client_secret": "wrong",
            "code_verifier": "x" * 43,
        }
        assert (await async_client.post("/api/v1/connect/token", json=payload)).status_code == 401
        assert await _failures(db_session, app["client_id"], EventType.CONNECT_TOKEN_CLIENT) == 1

    async def test_an_unknown_client_id_counts_too(self, async_client, admin_token, db_session):
        payload = {
            "grant_type": "authorization_code",
            "code": "not-a-code",
            "redirect_uri": "https://example.com/cb",
            "client_id": "no-such-app",
            "code_verifier": "x" * 43,
        }
        assert (await async_client.post("/api/v1/connect/token", json=payload)).status_code == 401
        assert await _failures(db_session, "no-such-app", EventType.CONNECT_TOKEN_CLIENT) == 1
