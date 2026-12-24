"""An autologin sign-in can be kept past the tab, per provider (#4082).

The autologin redirect never carried Remember Me, so the token always came
back for the tab only and a closed tab or PWA went through SSO again. Each
provider now says whether its autologin sign-ins are kept; off by default.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.core.oidc_env import apply_env_oidc_provider
from backend.app.models.oidc_provider import OIDCProvider
from backend.tests.integration.test_mfa_api import _auth_header
from backend.tests.integration.test_oidc_env_apply import ALL_VARS, _configure, _env_provider
from backend.tests.integration.test_oidc_group_sync_routes import _admin_token, _create_provider

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in (*ALL_VARS, "BAMBUDDY_OIDC_AUTOLOGIN_REMEMBER"):
        monkeypatch.delenv(key, raising=False)


async def _add(db_session, **fields) -> OIDCProvider:
    provider = OIDCProvider(issuer_url="https://idp.example.com", client_id="c", **fields)
    provider.client_secret = "s"
    db_session.add(provider)
    await db_session.commit()
    return provider


async def _status(async_client: AsyncClient) -> dict:
    response = await async_client.get("/api/v1/auth/advanced-auth/status")
    assert response.status_code == 200
    return response.json()


class TestStatus:
    async def test_the_autologin_provider_keeping_sign_ins_says_so(self, async_client, db_session):
        provider = await _add(db_session, name="Authentik", is_autologin=True, autologin_remember=True)

        status = await _status(async_client)

        assert (status["autologin_provider_id"], status["autologin_remember"]) == (provider.id, True)

    async def test_an_autologin_provider_is_for_the_tab_only_by_default(self, async_client, db_session):
        await _add(db_session, name="Authentik", is_autologin=True)

        assert (await _status(async_client))["autologin_remember"] is False

    async def test_a_provider_that_is_not_the_autologin_does_not_count(self, async_client, db_session):
        await _add(db_session, name="Other", autologin_remember=True)

        status = await _status(async_client)

        assert (status["autologin_provider_id"], status["autologin_remember"]) == (None, False)


class TestProviderSetting:
    async def test_created_and_changed_through_the_api(self, async_client, db_session):
        created = await _create_provider(async_client, is_autologin=True, autologin_remember=True)
        assert created.status_code in (200, 201), created.text
        assert created.json()["autologin_remember"] is True

        token = await _admin_token(async_client)
        updated = await async_client.put(
            f"/api/v1/auth/oidc/providers/{created.json()['id']}",
            json={"autologin_remember": False},
            headers=_auth_header(token),
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["autologin_remember"] is False
        row = (
            await db_session.execute(select(OIDCProvider).where(OIDCProvider.id == created.json()["id"]))
        ).scalar_one()
        await db_session.refresh(row)
        assert row.autologin_remember is False

    async def test_off_when_created_without_it(self, async_client):
        created = await _create_provider(async_client, name="Plain")
        assert created.json()["autologin_remember"] is False


class TestEnvProvider:
    async def test_the_env_var_keeps_autologin_sign_ins(self, db_session, monkeypatch):
        _configure(monkeypatch, BAMBUDDY_OIDC_AUTOLOGIN="true", BAMBUDDY_OIDC_AUTOLOGIN_REMEMBER="true")
        await apply_env_oidc_provider(db_session)

        assert (await _env_provider(db_session)).autologin_remember is True

    async def test_unset_it_is_off_and_removing_it_turns_it_off(self, db_session, monkeypatch):
        _configure(monkeypatch, BAMBUDDY_OIDC_AUTOLOGIN="true", BAMBUDDY_OIDC_AUTOLOGIN_REMEMBER="true")
        await apply_env_oidc_provider(db_session)
        monkeypatch.delenv("BAMBUDDY_OIDC_AUTOLOGIN_REMEMBER")
        await apply_env_oidc_provider(db_session)

        provider = await _env_provider(db_session)
        await db_session.refresh(provider)
        assert provider.autologin_remember is False
