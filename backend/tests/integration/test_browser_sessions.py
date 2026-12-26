"""Browser sessions exercise the existing API boundaries using local test clients."""

import asyncio
from datetime import datetime, timedelta, timezone

import pyotp
import pytest
from sqlalchemy import select, update

from backend.app.core.auth import generate_api_key
from backend.app.core.auth_issuers import bind_login_step
from backend.app.models.api_key import APIKey
from backend.app.models.auth_ephemeral import AuthEphemeralToken, BrowserSession, TokenType
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.tests.integration.test_mfa_api import _auth_header, _setup_and_login

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

_LOGIN = "/api/v1/auth/login"
_ME = "/api/v1/auth/me"
_REFRESH = "/api/v1/auth/refresh"
_LOGOUT = "/api/v1/auth/logout"
_STATUS = "/api/v1/auth/status"
_CREDENTIALS = {"username": "sessionuser", "password": "SessionFixture123!"}


def _origin(client) -> dict[str, str]:
    return {"Origin": str(client.base_url).rstrip("/")}


async def _login(client, mode: str = "session"):
    return await client.post(_LOGIN, headers={**_origin(client), "X-PrintOps-Session": mode}, json=_CREDENTIALS)


@pytest.fixture
async def bearer(async_client):
    return await _setup_and_login(async_client, _CREDENTIALS["username"], _CREDENTIALS["password"])


@pytest.mark.parametrize("mode", ["session", "persistent"])
async def test_cookie_login_renewal_and_logout(async_client, db_session, bearer, mode):
    assert (await async_client.get(_ME)).status_code == 401
    assert (await async_client.get(_ME, headers=_auth_header(bearer))).status_code == 200
    response = await _login(async_client, mode)
    assert response.status_code == 200
    assert response.json()["access_token"] is None
    assert response.json()["token_type"] == "cookie"
    set_cookie = response.headers["Set-Cookie"]
    assert "HttpOnly" in set_cookie and "SameSite=strict" in set_cookie
    assert ("Max-Age=" in set_cookie) == (mode == "persistent")
    cookie_name = next(iter(response.cookies.keys()))
    cookie = response.cookies[cookie_name]
    row = await db_session.scalar(select(BrowserSession))
    assert row.key_hash != cookie
    assert row.credential.startswith("fernet:")
    assert not row.credential.endswith(bearer)
    assert (await async_client.get(_ME)).json()["username"] == _CREDENTIALS["username"]
    assert (await async_client.get(_STATUS)).json()["session_expires_at"] == response.json()["session_expires_at"]
    media = await async_client.post("/api/v1/auth/media-token", headers=_origin(async_client))
    assert media.status_code == 200
    assert (await async_client.get(_ME, headers=_auth_header("invalid-fixture"))).status_code == 401

    renewed = await async_client.post(_REFRESH, headers=_origin(async_client))
    assert renewed.status_code == 200
    assert renewed.json()["access_token"] is None
    assert async_client.cookies[cookie_name] == cookie
    logout = await async_client.post(_LOGOUT, headers=_origin(async_client))
    assert logout.status_code == 200 and "Max-Age=0" in logout.headers["Set-Cookie"]
    assert (await async_client.get(_ME)).status_code == 401
    async_client.cookies.set(cookie_name, cookie)
    assert (await async_client.get(_ME)).status_code == 401
    assert (await async_client.get(_ME, headers=_auth_header(bearer))).status_code == 200


@pytest.mark.parametrize("hours", [1, 24, 720])
async def test_open_app_is_asked_to_renew_early_until_the_absolute_cap(async_client, db_session, bearer, hours):
    db_session.add(Settings(key="session_max_hours", value=str(hours)))
    await db_session.commit()
    before = datetime.now(timezone.utc).timestamp()
    login = (await _login(async_client, "persistent")).json()
    renewed = (await async_client.post(_REFRESH, headers=_origin(async_client))).json()
    status = (await async_client.get(_STATUS)).json()
    assert status["session_renew_at"] == renewed["session_renew_at"]
    for body in (login, renewed):
        if hours == 720:  # The cap already ends this session; renewing cannot extend it.
            assert body["session_renew_at"] is None
        else:
            assert body["session_renew_at"] - before == pytest.approx(hours * 3600 / 12, abs=30)


@pytest.mark.parametrize("test_engine", ["file"], indirect=True)
async def test_logout_ends_the_session_even_during_renewal(async_client, bearer):
    assert (await _login(async_client)).status_code == 200
    headers = _origin(async_client)
    renewed, logout = await asyncio.gather(
        async_client.post(_REFRESH, headers=headers),
        async_client.post(_LOGOUT, headers=headers),
    )
    assert renewed.status_code in {200, 401}
    assert logout.status_code == 200
    assert (await async_client.get(_ME)).status_code == 401


async def test_cookie_session_requires_same_origin_for_writes(async_client, bearer):
    rejected = await async_client.post(_LOGIN, headers={"X-PrintOps-Session": "session"}, json=_CREDENTIALS)
    assert rejected.status_code == 403
    assert (await _login(async_client)).status_code == 200
    for headers in (
        {},
        {"Origin": "http://other.example.test"},
        {**_origin(async_client), "Sec-Fetch-Site": "same-site"},
    ):
        assert (await async_client.post(_REFRESH, headers=headers)).status_code == 403
        assert (await async_client.post(_LOGOUT, headers=headers)).status_code == 403
    assert (await async_client.get(_ME)).status_code == 200
    # Header-authenticated API clients keep their existing contract.
    assert (await async_client.post(_REFRESH, headers=_auth_header(bearer))).status_code == 200


async def test_expired_cookie_cannot_authenticate_or_renew(async_client, db_session, bearer):
    assert (await _login(async_client)).status_code == 200
    await db_session.execute(
        update(BrowserSession).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    await db_session.commit()
    assert (await async_client.get(_ME)).status_code == 401
    assert (await async_client.post(_REFRESH, headers=_origin(async_client))).status_code == 401
    assert (await async_client.get(_STATUS)).json()["session_expires_at"] is None


async def test_password_mfa_completes_browser_session(async_client, bearer):
    setup = await async_client.post("/api/v1/auth/2fa/totp/setup", headers=_auth_header(bearer))
    totp = pyotp.TOTP(setup.json()["secret"])
    enabled = await async_client.post(
        "/api/v1/auth/2fa/totp/enable", headers=_auth_header(bearer), json={"code": totp.now()}
    )
    assert enabled.status_code == 200
    login = await _login(async_client)
    assert login.json()["requires_2fa"] is True
    assert "printops_session" not in login.headers.get("Set-Cookie", "")
    verified = await async_client.post(
        "/api/v1/auth/2fa/verify",
        headers={**_origin(async_client), "X-PrintOps-Session": "session"},
        json={"pre_auth_token": login.json()["pre_auth_token"], "code": totp.now(), "method": "totp"},
    )
    assert verified.status_code == 200, verified.text
    assert "HttpOnly" in verified.headers["Set-Cookie"]
    assert verified.json()["access_token"] is None
    assert (await async_client.get(_ME)).status_code == 200


async def test_kiosk_cookie_preserves_key_scope_and_revocation(async_client, db_session, bearer):
    value, key_hash, prefix = generate_api_key()
    key = APIKey(name="Fixture kiosk", key_hash=key_hash, key_prefix=prefix, can_read_status=True)
    db_session.add(key)
    await db_session.commit()
    issued = await async_client.post(
        "/api/v1/auth/browser-session",
        headers={**_origin(async_client), "X-API-Key": value, "X-PrintOps-Session": "persistent"},
    )
    assert issued.status_code == 200
    assert issued.json()["access_token"] is None
    assert (await async_client.get(_ME)).json()["id"] == 0
    assert (await async_client.get("/api/v1/users/")).status_code == 403
    renewed = await async_client.post(_REFRESH, headers=_origin(async_client))
    assert renewed.status_code == 200
    assert renewed.cookies == issued.cookies
    stored = await db_session.scalar(select(BrowserSession))
    assert stored.renewal_cookie.startswith("fernet:")
    key.enabled = False
    await db_session.commit()
    assert (await async_client.get(_ME)).status_code == 401


async def test_https_cookie_has_host_prefix_and_secure_attribute(async_client, bearer):
    async_client.base_url = async_client.base_url.copy_with(scheme="https")
    result = await _login(async_client)
    assert result.status_code == 200
    cookie = result.headers["Set-Cookie"]
    assert cookie.startswith("__Host-printops_session=")
    assert "Secure" in cookie and "Path=/" in cookie and "Domain=" not in cookie
    assert (await async_client.get(_ME)).status_code == 200


async def test_oidc_exchange_completes_browser_session(async_client, db_session, bearer):
    user = await db_session.scalar(select(User).where(User.username == _CREDENTIALS["username"]))
    now = datetime.now(timezone.utc)
    row = AuthEphemeralToken(
        token="oidc-exchange-fixture",
        token_type=TokenType.OIDC_EXCHANGE,
        expires_at=now + timedelta(seconds=60),
    )
    bind_login_step(row, user)
    db_session.add(row)
    await db_session.commit()
    completed = await async_client.post(
        "/api/v1/auth/oidc/exchange",
        headers={**_origin(async_client), "X-PrintOps-Session": "persistent"},
        json={"oidc_token": row.token},
    )
    assert completed.status_code == 200
    assert completed.json()["access_token"] is None
    assert "HttpOnly" in completed.headers["Set-Cookie"]
    assert (await async_client.get(_ME)).status_code == 200
