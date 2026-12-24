"""A user sees and revokes the connected apps they let in (#3293).

Not only an admin: every signed-in user lists the apps they allowed and the
apps holding a login token for them, and takes that back. Revoking ends the
app's login tokens for that user at once, forgets their consent and drops
codes not yet redeemed; other users' grants and tokens are untouched, and
nobody reaches another user's grant.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from backend.app.models.auth_ephemeral import AuthEphemeralToken, TokenType
from backend.app.models.connected_app import ConnectedAppGrant
from backend.tests.integration.test_connected_apps import (
    _auth,
    _code,
    _exchange,
    _register,
    admin_token,  # noqa: F401 (fixture)
    operator,  # noqa: F401 (fixture)
)
from backend.tests.integration.test_connected_apps_native_3293 import _me, _register_native, _sign_in

GRANTS = "/api/v1/connect/grants"


@pytest.fixture
async def other(async_client: AsyncClient, admin_token: str) -> dict:  # noqa: F811
    groups = (await async_client.get("/api/v1/groups/", headers=_auth(admin_token))).json()
    operators = next(g for g in groups if g["name"] == "Operators")
    user = (
        await async_client.post(
            "/api/v1/users/",
            headers=_auth(admin_token),
            json={"username": "otherworker", "password": "Otherpass1!", "group_ids": [operators["id"]]},
        )
    ).json()
    login = await async_client.post("/api/v1/auth/login", json={"username": "otherworker", "password": "Otherpass1!"})
    return {"id": user["id"], "token": login.json()["access_token"]}


async def _grants(async_client: AsyncClient, token: str) -> list[dict]:
    response = await async_client.get(GRANTS, headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


async def _already_granted(async_client: AsyncClient, token: str, app: dict) -> bool:
    info = await async_client.get(
        "/api/v1/connect/authorize/info",
        headers=_auth(token),
        params={"client_id": app["client_id"], "redirect_uri": app["redirect_uri"]},
    )
    assert info.status_code == 200, info.text
    return info.json()["already_granted"]


class TestListing:
    async def test_lists_only_the_users_own_apps(self, async_client, admin_token, operator, other):  # noqa: F811
        server = await _register(async_client, admin_token, name="Orders")
        phone = await _register_native(async_client, admin_token, name="Phone app")
        unused = await _register(async_client, admin_token, name="Unused")
        await _sign_in(async_client, operator["token"], server)
        await _sign_in(async_client, operator["token"], phone)
        await _sign_in(async_client, other["token"], server)

        mine = {g["app_name"]: g for g in await _grants(async_client, operator["token"])}
        assert set(mine) == {"Orders", "Phone app"}
        assert mine["Orders"]["app_id"] == server["id"]
        assert mine["Orders"]["client_type"] == "confidential"
        assert mine["Orders"]["acts_as_user"] is False
        assert mine["Orders"]["granted_at"] is not None
        assert mine["Orders"]["last_sign_in_at"] is None
        # A native app keeps no consent, but holds a login token.
        assert mine["Phone app"]["client_type"] == "native"
        assert mine["Phone app"]["acts_as_user"] is True
        assert mine["Phone app"]["granted_at"] is None
        assert mine["Phone app"]["last_sign_in_at"] is not None
        assert mine["Phone app"]["signed_in_until"] is not None

        assert [g["app_name"] for g in await _grants(async_client, other["token"])] == ["Orders"]
        # The admin allowed nothing: other users' apps are not theirs to see here.
        assert await _grants(async_client, admin_token) == []
        assert unused["id"] not in {g["app_id"] for g in await _grants(async_client, operator["token"])}

    async def test_an_expired_login_token_is_not_listed(self, async_client, admin_token, operator, db_session):  # noqa: F811
        phone = await _register_native(async_client, admin_token)
        await _sign_in(async_client, operator["token"], phone)
        rows = (
            (
                await db_session.execute(
                    select(AuthEphemeralToken).where(AuthEphemeralToken.token_type == TokenType.CONNECT_ACCESS)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            row.expires_at = row.created_at
        await db_session.commit()
        assert await _grants(async_client, operator["token"]) == []

    async def test_needs_a_signed_in_user(self, async_client, admin_token):  # noqa: F811
        assert (await async_client.get(GRANTS)).status_code == 401
        assert (await async_client.delete(f"{GRANTS}/1")).status_code == 401


class TestRevoking:
    async def test_revoking_ends_the_apps_tokens_for_the_user_at_once(
        self,
        async_client,
        admin_token,  # noqa: F811
        operator,  # noqa: F811
        other,
    ):
        phone = await _register_native(async_client, admin_token)
        acting = await _register(async_client, admin_token, name="Acting server", can_act_as_user=True)
        first = (await _sign_in(async_client, operator["token"], phone))["access_token"]
        second = (await _sign_in(async_client, operator["token"], phone))["access_token"]
        others = (await _sign_in(async_client, other["token"], phone))["access_token"]
        acting_token = (await _sign_in(async_client, operator["token"], acting))["access_token"]
        for token in (first, second, others, acting_token):
            assert (await _me(async_client, token)).status_code == 200

        response = await async_client.delete(f"{GRANTS}/{phone['id']}", headers=_auth(operator["token"]))
        assert response.status_code == 204

        assert (await _me(async_client, first)).status_code == 401
        assert (await _me(async_client, second)).status_code == 401
        # Not the user's own session, not another app's token, not another user's.
        assert (await _me(async_client, operator["token"])).status_code == 200
        assert (await _me(async_client, acting_token)).status_code == 200
        assert (await _me(async_client, others)).status_code == 200
        assert [g["app_name"] for g in await _grants(async_client, operator["token"])] == ["Acting server"]
        assert [g["app_id"] for g in await _grants(async_client, other["token"])] == [phone["id"]]

        # Once revoked, there is nothing left of it to revoke.
        response = await async_client.delete(f"{GRANTS}/{phone['id']}", headers=_auth(operator["token"]))
        assert response.status_code == 404

    async def test_revoking_forgets_consent_and_the_next_sign_in_asks_again(
        self,
        async_client,
        admin_token,  # noqa: F811
        operator,  # noqa: F811
    ):
        acting = await _register(async_client, admin_token, can_act_as_user=True)
        token = (await _sign_in(async_client, operator["token"], acting))["access_token"]
        assert await _already_granted(async_client, operator["token"], acting) is True

        response = await async_client.delete(f"{GRANTS}/{acting['id']}", headers=_auth(operator["token"]))
        assert response.status_code == 204
        assert (await _me(async_client, token)).status_code == 401
        assert await _already_granted(async_client, operator["token"], acting) is False
        assert await _grants(async_client, operator["token"]) == []
        # The app itself is untouched: the user can let it in again.
        body = await _sign_in(async_client, operator["token"], acting)
        assert (await _me(async_client, body["access_token"])).status_code == 200

    async def test_an_identity_only_app_loses_the_consent(self, async_client, admin_token, operator):  # noqa: F811
        server = await _register(async_client, admin_token)
        await _sign_in(async_client, operator["token"], server)
        response = await async_client.delete(f"{GRANTS}/{server['id']}", headers=_auth(operator["token"]))
        assert response.status_code == 204
        assert await _already_granted(async_client, operator["token"], server) is False

    async def test_a_code_not_yet_redeemed_is_dropped(self, async_client, admin_token, operator):  # noqa: F811
        acting = await _register(async_client, admin_token, can_act_as_user=True)
        code, verifier = await _code(async_client, operator["token"], acting)
        response = await async_client.delete(f"{GRANTS}/{acting['id']}", headers=_auth(operator["token"]))
        assert response.status_code == 204
        exchange = await _exchange(async_client, acting, code, verifier)
        assert exchange.status_code == 400
        assert exchange.json()["detail"] == {"error": "invalid_grant"}

    async def test_cannot_revoke_another_users_grant(
        self,
        async_client,
        admin_token,  # noqa: F811
        operator,  # noqa: F811
        other,
        db_session,
    ):
        acting = await _register(async_client, admin_token, can_act_as_user=True)
        others = (await _sign_in(async_client, other["token"], acting))["access_token"]

        # The operator has nothing with this app; the other user's grant is out of reach.
        response = await async_client.delete(f"{GRANTS}/{acting['id']}", headers=_auth(operator["token"]))
        assert response.status_code == 404
        # The admin can disable or delete the app, but this is not the way.
        response = await async_client.delete(f"{GRANTS}/{acting['id']}", headers=_auth(admin_token))
        assert response.status_code == 404

        assert (await _me(async_client, others)).status_code == 200
        assert await _already_granted(async_client, other["token"], acting) is True
        count = await db_session.scalar(
            select(func.count()).select_from(ConnectedAppGrant).where(ConnectedAppGrant.user_id == other["id"])
        )
        assert count == 1

    async def test_an_unknown_app_is_404(self, async_client, admin_token, operator):  # noqa: F811
        response = await async_client.delete(f"{GRANTS}/999999", headers=_auth(operator["token"]))
        assert response.status_code == 404

    async def test_a_revoked_apps_token_cannot_revoke(self, async_client, admin_token, operator):  # noqa: F811
        phone = await _register_native(async_client, admin_token)
        token = (await _sign_in(async_client, operator["token"], phone))["access_token"]
        response = await async_client.delete(f"{GRANTS}/{phone['id']}", headers=_auth(token))
        # The app's own token may give it up; then it is spent.
        assert response.status_code == 204
        assert (await async_client.get(GRANTS, headers=_auth(token))).status_code == 401


class TestAuthenticationOff:
    async def test_answers_auth_disabled_and_keeps_the_grants(
        self,
        async_client,
        admin_token,  # noqa: F811
        operator,  # noqa: F811
        db_session,
    ):
        server = await _register(async_client, admin_token)
        await _sign_in(async_client, operator["token"], server)
        disabled = await async_client.post("/api/v1/auth/disable", headers=_auth(admin_token))
        assert disabled.status_code == 200, disabled.text

        # With authentication off there is no "you" to list or revoke for.
        listed = await async_client.get(GRANTS, headers=_auth(operator["token"]))
        assert listed.status_code == 409
        assert listed.json()["detail"] == "auth_disabled"
        revoked = await async_client.delete(f"{GRANTS}/{server['id']}", headers=_auth(operator["token"]))
        assert revoked.status_code == 409
        assert (await async_client.get(GRANTS)).status_code == 409
        count = await db_session.scalar(select(func.count()).select_from(ConnectedAppGrant))
        assert count == 1
