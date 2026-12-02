"""Native connected apps and apps that act as the user (#3293).

A native app (phone or desktop, no secret) signs a user in the way the web UI
does and gets a login token; so does a confidential app an admin lets act as
the user. These lock down the callback denylist, consent on every native
sign-in, a login token that never outlives the session it came from and is
revoked with its app, the built-in mobile app, and that confidential apps
without the setting see exactly what they always did.
"""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update

from backend.app.core.auth import ALGORITHM, SECRET_KEY, create_access_token
from backend.app.models.auth_ephemeral import AuthEphemeralToken, TokenType
from backend.app.models.connected_app import BUILTIN_MOBILE_CLIENT_ID, ConnectedApp, ConnectedAppGrant
from backend.tests.integration.test_connected_apps import (
    CALLBACK,
    _auth,
    _authorize,
    _code,
    _exchange,
    _pkce,
    _register,
    admin_token,  # noqa: F401 (fixture)
    operator,  # noqa: F401 (fixture)
)

NATIVE_CALLBACK = "bambuddy-test://oauth"


async def _register_native(async_client: AsyncClient, admin_token: str, **overrides) -> dict:
    return await _register(
        async_client,
        admin_token,
        **{"name": "Phone app", "redirect_uri": NATIVE_CALLBACK, "client_type": "native", **overrides},
    )


async def _native_exchange(async_client: AsyncClient, app: dict, code: str, verifier: str, **overrides):
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": app["redirect_uri"],
        "client_id": app["client_id"],
        "code_verifier": verifier,
        **overrides,
    }
    return await async_client.post("/api/v1/connect/token", json=payload)


async def _me(async_client: AsyncClient, token: str):
    return await async_client.get("/api/v1/auth/me", headers=_auth(token))


def _claims(token: str) -> dict:
    return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])


async def _sign_in(async_client: AsyncClient, user_token: str, app: dict) -> dict:
    code, verifier = await _code(async_client, user_token, app)
    exchange = _native_exchange if app["client_type"] == "native" else _exchange
    response = await exchange(async_client, app, code, verifier)
    assert response.status_code == 200, response.text
    return response.json()


class TestNativeRegistration:
    async def test_native_app_has_no_secret(self, async_client, admin_token):
        app = await _register_native(async_client, admin_token)
        assert app["client_type"] == "native"
        assert app["client_secret"] is None
        assert app["builtin"] is False

    @pytest.mark.parametrize(
        "redirect_uri",
        ["bambuddy://oauth", "com.example.app:/oauth2redirect", "bambuddy-test://oauth/callback?x=1"],
    )
    async def test_private_use_schemes_are_accepted(self, async_client, admin_token, redirect_uri):
        app = await _register_native(async_client, admin_token, redirect_uri=redirect_uri)
        assert app["redirect_uri"] == redirect_uri

    @pytest.mark.parametrize(
        "redirect_uri",
        [
            "javascript:alert(1)",
            "JavaScript:alert(1)",
            "javascript://%0aalert(1)",
            " javascript:alert(1)",
            "java\tscript:alert(1)",
            "java\nscript:alert(1)",
            "\x00javascript:alert(1)",
            "vbscript:msgbox(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
            "blob:https://evil.example/uuid",
            "intent://scan/#Intent;scheme=zxing;end",
            "http://evil.example/cb",
            "https://evil.example/cb",
            "HTTPS://evil.example/cb",
            "about:blank",
            "view-source:https://evil.example",
            "ws://evil.example",
            "bambuddy://oauth#fragment",
            "bambuddy:\\\\evil.example",
            "bambuddy://oauth cb",
            "bambuddy:",
            "://oauth",
            "1bambuddy://oauth",
            "bambüddy://oauth",
        ],
    )
    async def test_dangerous_or_malformed_callbacks_are_refused(self, async_client, admin_token, redirect_uri):
        response = await async_client.post(
            "/api/v1/connect/apps",
            headers=_auth(admin_token),
            json={"name": "Phone app", "redirect_uri": redirect_uri, "client_type": "native"},
        )
        assert response.status_code == 422, redirect_uri

    async def test_a_confidential_app_still_needs_http(self, async_client, admin_token):
        response = await async_client.post(
            "/api/v1/connect/apps",
            headers=_auth(admin_token),
            json={"name": "Orders", "redirect_uri": NATIVE_CALLBACK},
        )
        assert response.status_code == 422

    async def test_changing_a_native_callback_is_checked_against_its_type(self, async_client, admin_token):
        app = await _register_native(async_client, admin_token)
        for wrong in ("javascript:alert(1)", "https://evil.example/cb"):
            response = await async_client.patch(
                f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"redirect_uri": wrong}
            )
            assert response.status_code == 422
        response = await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"redirect_uri": "other://cb"}
        )
        assert response.status_code == 200
        assert response.json()["redirect_uri"] == "other://cb"

    async def test_a_native_app_has_no_secret_to_rotate(self, async_client, admin_token):
        app = await _register_native(async_client, admin_token)
        response = await async_client.post(
            f"/api/v1/connect/apps/{app['id']}/rotate-secret", headers=_auth(admin_token)
        )
        assert response.status_code == 400

    async def test_act_as_user_is_not_a_native_setting(self, async_client, admin_token):
        response = await async_client.post(
            "/api/v1/connect/apps",
            headers=_auth(admin_token),
            json={"name": "Phone", "redirect_uri": NATIVE_CALLBACK, "client_type": "native", "can_act_as_user": True},
        )
        assert response.status_code == 422
        app = await _register_native(async_client, admin_token)
        response = await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"can_act_as_user": False}
        )
        assert response.status_code == 400


class TestNativeSignIn:
    async def test_full_flow_returns_a_working_login_token(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        body = await _sign_in(async_client, operator["token"], app)
        assert body["user"]["username"] == "shopworker"
        assert body["token_type"] == "bearer"
        assert body["expires_in"] > 0
        me = await _me(async_client, body["access_token"])
        assert me.status_code == 200
        assert me.json()["username"] == "shopworker"
        assert _claims(body["access_token"])["azp"] == app["client_id"]

    async def test_consent_is_asked_on_every_sign_in(self, async_client, admin_token, operator, db_session):
        app = await _register_native(async_client, admin_token)
        params = {"client_id": app["client_id"], "redirect_uri": NATIVE_CALLBACK}
        await _sign_in(async_client, operator["token"], app)
        info = await async_client.get("/api/v1/connect/authorize/info", headers=_auth(operator["token"]), params=params)
        assert info.status_code == 200
        assert info.json()["already_granted"] is False
        assert info.json()["client_type"] == "native"
        assert info.json()["acts_as_user"] is True
        grants = await db_session.execute(select(func.count()).select_from(ConnectedAppGrant))
        assert grants.scalar_one() == 0

    async def test_a_secret_sent_by_a_native_app_is_refused(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        code, verifier = await _code(async_client, operator["token"], app)
        response = await _native_exchange(async_client, app, code, verifier, client_secret="bbs_anything")
        assert response.status_code == 401
        assert response.json()["detail"] == {"error": "invalid_client"}
        # Like a wrong secret, it doesn't spend the code.
        assert (await _native_exchange(async_client, app, code, verifier)).status_code == 200

    async def test_wrong_verifier_burns_the_code(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        code, verifier = await _code(async_client, operator["token"], app)
        other_verifier, _ = _pkce()
        assert (await _native_exchange(async_client, app, code, other_verifier)).status_code == 400
        assert (await _native_exchange(async_client, app, code, verifier)).status_code == 400

    async def test_callback_must_match_exactly(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        _, challenge = _pkce()
        for wrong in (NATIVE_CALLBACK + "/", "BAMBUDDY-TEST://oauth", "bambuddy-test://evil"):
            response = await _authorize(async_client, operator["token"], app, challenge, redirect_uri=wrong)
            assert response.status_code == 400

    async def test_auth_time_is_the_sessions(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        session = _claims(operator["token"])
        body = await _sign_in(async_client, operator["token"], app)
        assert _claims(body["access_token"])["auth_time"] == session["auth_time"]


class TestTokenNeverOutlivesItsSession:
    async def test_login_tokens_carry_auth_time(self, operator):
        claims = _claims(operator["token"])
        assert claims["auth_time"] == claims["iat"]

    async def test_capped_by_the_consenting_session(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        short = create_access_token(data={"sub": "shopworker"}, expires_delta=timedelta(minutes=10))
        body = await _sign_in(async_client, short, app)
        assert _claims(body["access_token"])["exp"] <= _claims(short)["exp"]
        assert body["expires_in"] <= 600

    async def test_minting_from_a_minted_token_gains_nothing(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        short = create_access_token(data={"sub": "shopworker"}, expires_delta=timedelta(minutes=10))
        first = (await _sign_in(async_client, short, app))["access_token"]
        second = (await _sign_in(async_client, first, app))["access_token"]
        assert _claims(second)["exp"] <= _claims(short)["exp"]
        assert _claims(second)["auth_time"] == _claims(short)["auth_time"]

    async def test_a_code_whose_session_has_ended_is_refused(self, async_client, admin_token, operator, db_session):
        app = await _register_native(async_client, admin_token)
        code, verifier = await _code(async_client, operator["token"], app)
        await db_session.execute(
            update(AuthEphemeralToken)
            .where(AuthEphemeralToken.token_type == TokenType.CONNECT_CODE)
            .values(session_expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1))
        )
        await db_session.commit()
        response = await _native_exchange(async_client, app, code, verifier)
        assert response.status_code == 400
        assert response.json()["detail"] == {"error": "invalid_grant"}

    async def test_the_session_lifetime_setting_caps_it_too(self, async_client, admin_token, operator, db_session):
        app = await _register_native(async_client, admin_token)
        long = create_access_token(data={"sub": "shopworker"}, expires_delta=timedelta(hours=100))
        await db_session.execute(text("INSERT INTO settings (\"key\", value) VALUES ('session_max_hours', '2')"))
        await db_session.commit()
        body = await _sign_in(async_client, long, app)
        assert body["expires_in"] <= 2 * 3600


class TestRevocation:
    async def test_disabling_the_app_revokes_its_tokens(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"enabled": False}
        )
        assert (await _me(async_client, token)).status_code == 401
        # Turning the app back on doesn't bring them back.
        await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"enabled": True}
        )
        assert (await _me(async_client, token)).status_code == 401
        # The user's own session is untouched.
        assert (await _me(async_client, operator["token"])).status_code == 200

    async def test_deleting_the_app_revokes_its_tokens(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        response = await async_client.delete(f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token))
        assert response.status_code == 200
        assert (await _me(async_client, token)).status_code == 401

    async def test_disabling_the_user_refuses_the_token(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        await async_client.patch(
            f"/api/v1/users/{operator['id']}", headers=_auth(admin_token), json={"is_active": False}
        )
        assert (await _me(async_client, token)).status_code in (401, 403)

    async def test_signing_out_then_revoking_does_not_fail(self, async_client, admin_token, operator):
        app = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        assert (await async_client.post("/api/v1/auth/logout", headers=_auth(token))).status_code == 200
        assert (await _me(async_client, token)).status_code == 401
        response = await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"enabled": False}
        )
        assert response.status_code == 200


class TestConfidentialApps:
    async def test_without_the_setting_nothing_changes(self, async_client, admin_token, operator):
        app = await _register(async_client, admin_token)
        assert app["client_type"] == "confidential"
        assert app["can_act_as_user"] is False
        body = await _sign_in(async_client, operator["token"], app)
        assert set(body) == {"user", "issued_at"}
        assert set(body["user"]) == {"id", "username", "email", "is_admin", "groups", "permissions"}

    async def test_a_missing_secret_is_invalid_client(self, async_client, admin_token, operator):
        app = await _register(async_client, admin_token)
        code, verifier = await _code(async_client, operator["token"], app)
        response = await _native_exchange(async_client, app, code, verifier)
        assert response.status_code == 401
        assert response.json()["detail"] == {"error": "invalid_client"}

    async def test_an_app_allowed_to_act_as_the_user_gets_a_login_token(self, async_client, admin_token, operator):
        app = await _register(async_client, admin_token, can_act_as_user=True)
        info = await async_client.get(
            "/api/v1/connect/authorize/info",
            headers=_auth(operator["token"]),
            params={"client_id": app["client_id"], "redirect_uri": CALLBACK},
        )
        assert info.json()["acts_as_user"] is True
        assert info.json()["client_type"] == "confidential"
        short = create_access_token(data={"sub": "shopworker"}, expires_delta=timedelta(minutes=10))
        body = await _sign_in(async_client, short, app)
        assert body["token_type"] == "bearer"
        assert _claims(body["access_token"])["exp"] <= _claims(short)["exp"]
        me = await _me(async_client, body["access_token"])
        assert me.status_code == 200
        assert me.json()["username"] == "shopworker"
        # Its consent is remembered, as for any confidential app.
        info = await async_client.get(
            "/api/v1/connect/authorize/info",
            headers=_auth(operator["token"]),
            params={"client_id": app["client_id"], "redirect_uri": CALLBACK},
        )
        assert info.json()["already_granted"] is True

    async def test_allowing_it_later_asks_everyone_again(self, async_client, admin_token, operator):
        app = await _register(async_client, admin_token)
        await _sign_in(async_client, operator["token"], app)
        pending_code, pending_verifier = await _code(async_client, operator["token"], app)
        response = await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"can_act_as_user": True}
        )
        assert response.status_code == 200
        assert response.json()["can_act_as_user"] is True
        info = await async_client.get(
            "/api/v1/connect/authorize/info",
            headers=_auth(operator["token"]),
            params={"client_id": app["client_id"], "redirect_uri": CALLBACK},
        )
        assert info.json()["already_granted"] is False
        # A code consented to before can't be turned into a login token.
        assert (await _exchange(async_client, app, pending_code, pending_verifier)).status_code == 400

    async def test_taking_the_setting_away_revokes_its_tokens(self, async_client, admin_token, operator):
        app = await _register(async_client, admin_token, can_act_as_user=True)
        token = (await _sign_in(async_client, operator["token"], app))["access_token"]
        await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"can_act_as_user": False}
        )
        assert (await _me(async_client, token)).status_code == 401
        body = await _sign_in(async_client, operator["token"], app)
        assert "access_token" not in body


class TestBuiltinMobileApp:
    @pytest.fixture
    async def seeded(self, test_engine):
        from backend.app.core.database import _seed_builtin_connected_apps

        async with test_engine.begin() as conn:
            await _seed_builtin_connected_apps(conn)
            await _seed_builtin_connected_apps(conn)

    async def _builtin(self, async_client, admin_token) -> dict:
        apps = (await async_client.get("/api/v1/connect/apps", headers=_auth(admin_token))).json()
        return next(a for a in apps if a["client_id"] == BUILTIN_MOBILE_CLIENT_ID)

    async def test_seeded_once_native_and_disabled(self, seeded, db_session):
        rows = (
            (await db_session.execute(select(ConnectedApp).where(ConnectedApp.client_id == BUILTIN_MOBILE_CLIENT_ID)))
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].client_type == "native"
        assert rows[0].enabled is False
        assert rows[0].redirect_uri == "bambuddy://oauth"

    async def test_public_lookup_says_whether_to_offer_sign_in(self, seeded, async_client, admin_token):
        url = f"/api/v1/connect/clients/{BUILTIN_MOBILE_CLIENT_ID}"
        response = await async_client.get(url)
        assert response.status_code == 200
        assert response.json() == {
            "client_id": BUILTIN_MOBILE_CLIENT_ID,
            "name": "Bambuddy mobile app",
            "enabled": False,
        }
        app = await self._builtin(async_client, admin_token)
        assert app["builtin"] is True
        response = await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"enabled": True}
        )
        assert response.status_code == 200
        assert (await async_client.get(url)).json()["enabled"] is True

    async def test_public_lookup_hides_confidential_and_unknown_apps(self, async_client, admin_token):
        app = await _register(async_client, admin_token)
        assert (await async_client.get(f"/api/v1/connect/clients/{app['client_id']}")).status_code == 404
        assert (await async_client.get("/api/v1/connect/clients/nope")).status_code == 404

    async def test_public_lookup_says_off_while_authentication_is_off(self, seeded, async_client, db_session):
        await db_session.execute(update(ConnectedApp).values(enabled=True))
        await db_session.commit()
        response = await async_client.get(f"/api/v1/connect/clients/{BUILTIN_MOBILE_CLIENT_ID}")
        assert response.json()["enabled"] is False

    async def test_can_be_disabled_but_not_deleted_or_edited(self, seeded, async_client, admin_token):
        app = await self._builtin(async_client, admin_token)
        url = f"/api/v1/connect/apps/{app['id']}"
        assert (await async_client.delete(url, headers=_auth(admin_token))).status_code == 400
        for change in ({"name": "Mine"}, {"redirect_uri": "evil://cb"}):
            assert (await async_client.patch(url, headers=_auth(admin_token), json=change)).status_code == 400
        assert (await async_client.patch(url, headers=_auth(admin_token), json={"enabled": True})).status_code == 200

    async def test_signs_in_once_enabled(self, seeded, async_client, admin_token, operator):
        app = await self._builtin(async_client, admin_token)
        await async_client.patch(
            f"/api/v1/connect/apps/{app['id']}", headers=_auth(admin_token), json={"enabled": True}
        )
        body = await _sign_in(async_client, operator["token"], app)
        assert (await _me(async_client, body["access_token"])).status_code == 200
