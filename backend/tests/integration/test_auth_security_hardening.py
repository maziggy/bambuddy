"""Integration tests for auth hardening fixes (#601, #613, #615, #616).

Grouped in one module because they all exercise the /api/v1/auth login and
refresh endpoints; each class corresponds to one audit issue.
"""

import pytest
from httpx import AsyncClient
from passlib.context import CryptContext
from sqlalchemy import select

from backend.app.core.auth import verify_password
from backend.app.models.user import User

AUTH_SETUP_URL = "/api/v1/auth/setup"
LOGIN_URL = "/api/v1/auth/login"


def _rounds_of(hashed: str) -> int:
    return int(hashed.split("$")[2])


class TestRehashOnLoginApi:
    """#601: a weak-round password hash is upgraded transparently on login."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_low_round_hash_upgraded_on_successful_login(self, async_client: AsyncClient, db_session):
        # Enable auth with an admin account (conftest injects the setup code header)
        setup = await async_client.post(
            AUTH_SETUP_URL,
            json={"auth_enabled": True, "admin_username": "rehash_admin", "admin_password": "Rehash_pw1"},
        )
        assert setup.status_code == 200

        # Simulate a legacy credential row: same password, 1 PBKDF2 round.
        weak_ctx = CryptContext(schemes=["pbkdf2_sha256"], pbkdf2_sha256__rounds=1)
        result = await db_session.execute(select(User).where(User.username == "rehash_admin"))
        user = result.scalar_one()
        user.password_hash = weak_ctx.hash("Rehash_pw1")
        await db_session.commit()
        assert _rounds_of(user.password_hash) == 1

        # Login still succeeds …
        resp = await async_client.post(LOGIN_URL, json={"username": "rehash_admin", "password": "Rehash_pw1"})
        assert resp.status_code == 200
        assert resp.json().get("access_token") or resp.json().get("pre_auth_token")

        # … and the stored hash was transparently upgraded to the configured rounds.
        db_session.expire_all()
        row = (await db_session.execute(select(User).where(User.username == "rehash_admin"))).scalar_one()
        from backend.app.core.config import settings

        assert _rounds_of(row.password_hash) >= settings.password_hash_rounds
        assert verify_password("Rehash_pw1", row.password_hash)


class TestLoginTimingOracle:
    """#614: unknown usernames must get a generic 401 like wrong passwords."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_unknown_user_login_returns_401(self, async_client: AsyncClient):
        await async_client.post(
            AUTH_SETUP_URL,
            json={"auth_enabled": True, "admin_username": "timing_admin", "admin_password": "Timing_pw1"},
        )

        resp = await async_client.post(LOGIN_URL, json={"username": "definitely_missing_user_614", "password": "wrong"})
        assert resp.status_code == 401
        body = resp.json()
        assert body["detail"] == "Incorrect username or password"
        assert "access_token" not in body


class TestLoginLockoutDosMitigation:
    """#613: the pre-auth failure bucket keys on username AND client IP."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_attacker_bucket_does_not_lock_out_user_from_other_ip(self, async_client: AsyncClient):
        from unittest.mock import patch as _patch

        from backend.app.api.routes.mfa import MAX_LOGIN_ATTEMPTS

        await async_client.post(
            AUTH_SETUP_URL,
            json={"auth_enabled": True, "admin_username": "dos_admin", "admin_password": "Dos_pw1"},
        )

        # An attacker floods the (victim, attacker-IP) bucket past the limit.
        codes: list[int] = []
        with _patch("backend.app.api.routes.auth._get_client_ip", return_value="10.77.0.9"):
            for _ in range(MAX_LOGIN_ATTEMPTS + 2):
                r = await async_client.post(LOGIN_URL, json={"username": "dos_admin", "password": "wrong"})
                codes.append(r.status_code)
        assert codes[-1] == 429, f"Attacker source must eventually be limited: {codes}"

        # The legitimate user from their own IP is NOT locked out (the fix).
        resp = await async_client.post(LOGIN_URL, json={"username": "dos_admin", "password": "Dos_pw1"})
        assert resp.status_code == 200, f"Victim locked out by third party: {resp.status_code}"


class TestSecureCookieFlag:
    """#615: the 2fa_challenge cookie must honour FORCE_SECURE_COOKIES."""

    async def _login_requiring_2fa(self, async_client: AsyncClient, db_session, monkeypatch):
        """Enable auth, give the admin TOTP, and return the login response."""
        import pyotp

        from backend.app.models.user_totp import UserTOTP

        await async_client.post(
            AUTH_SETUP_URL,
            json={"auth_enabled": True, "admin_username": "secure_admin", "admin_password": "Secure_pw1"},
        )
        result = await db_session.execute(select(User).where(User.username == "secure_admin"))
        user = result.scalar_one()
        db_session.add(UserTOTP(user_id=user.id, secret=pyotp.random_base32(), is_enabled=True))
        await db_session.commit()
        return await async_client.post(LOGIN_URL, json={"username": "secure_admin", "password": "Secure_pw1"})

    @staticmethod
    def _cookie_is_secure(response) -> bool:
        return "secure" in response.headers.get("set-cookie", "").lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_default_http_transport_has_no_secure_flag(self, async_client, db_session, monkeypatch):
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "force_secure_cookies", False)
        resp = await self._login_requiring_2fa(async_client, db_session, monkeypatch)
        assert resp.status_code == 200
        assert resp.json()["requires_2fa"] is True
        assert not self._cookie_is_secure(resp), "plain-HTTP test transport must not set Secure"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_force_secure_cookies_sets_secure_flag(self, async_client, db_session, monkeypatch):
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "force_secure_cookies", True)
        resp = await self._login_requiring_2fa(async_client, db_session, monkeypatch)
        assert resp.status_code == 200
        assert self._cookie_is_secure(resp), "FORCE_SECURE_COOKIES must force the Secure flag"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_forwarded_proto_honoured_only_for_trusted_proxy(self, async_client, db_session, monkeypatch):
        from unittest.mock import patch as _patch

        from backend.app.core import auth as auth_core
        from backend.app.core.config import settings

        monkeypatch.setattr(settings, "force_secure_cookies", False)
        await self._login_requiring_2fa(async_client, db_session, monkeypatch)  # setup + warm-up

        # Untrusted peer sends X-Forwarded-Proto — must be ignored.
        with _patch.object(auth_core, "_TRUSTED_PROXY_IPS", frozenset({"10.5.5.5"})):
            resp = await async_client.post(
                LOGIN_URL,
                json={"username": "secure_admin", "password": "Secure_pw1"},
                headers={"X-Forwarded-Proto": "https"},
            )
        assert resp.status_code == 200
        assert not self._cookie_is_secure(resp), "untrusted X-Forwarded-Proto must be ignored"

        # Trusted proxy (the test transport peer 127.0.0.1) sends https — honoured.
        with _patch.object(auth_core, "_TRUSTED_PROXY_IPS", frozenset({"127.0.0.1"})):
            resp = await async_client.post(
                LOGIN_URL,
                json={"username": "secure_admin", "password": "Secure_pw1"},
                headers={"X-Forwarded-Proto": "https"},
            )
        assert resp.status_code == 200
        assert self._cookie_is_secure(resp), "trusted proxy X-Forwarded-Proto=https must set Secure"


class TestAbsoluteSessionCap:
    """#616: refresh rotations cannot push a session past the absolute cap."""

    async def _login_token(self, async_client: AsyncClient, username: str, password: str) -> str:
        await async_client.post(
            AUTH_SETUP_URL,
            json={"auth_enabled": True, "admin_username": username, "admin_password": password},
        )
        resp = await async_client.post(LOGIN_URL, json={"username": username, "password": password})
        assert resp.status_code == 200
        return resp.json()["access_token"]

    @staticmethod
    def _decode(token: str) -> dict:
        import jwt as pyjwt

        from backend.app.core.auth import ALGORITHM, SECRET_KEY

        return pyjwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"verify_exp": False})

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_refresh_within_cap_rotates_and_preserves_orig_iat(self, async_client: AsyncClient):
        import jwt as pyjwt

        from backend.app.core.auth import ALGORITHM, SECRET_KEY

        token = await self._login_token(async_client, "cap_admin", "Cap_pw1")
        claims = self._decode(token)
        assert claims["orig_iat"] == claims["iat"]

        resp = await async_client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        new_token = resp.json()["access_token"]
        new_claims = pyjwt.decode(new_token, SECRET_KEY, algorithms=[ALGORITHM], options={"verify_exp": False})
        assert new_claims["jti"] != claims["jti"], "refresh must rotate the jti (single use)"
        assert new_claims["orig_iat"] == claims["orig_iat"], "chain origin must be preserved, not bumped"

        # The rotated (presented) jti is revoked — single use still holds.
        replay = await async_client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {token}"})
        assert replay.status_code == 401

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_refresh_rejected_when_orig_iat_beyond_cap(self, async_client: AsyncClient):
        from datetime import datetime as dt, timedelta, timezone

        from backend.app.core.auth import create_access_token
        from backend.app.core.config import settings

        await async_client.post(
            AUTH_SETUP_URL,
            json={"auth_enabled": True, "admin_username": "cap_admin2", "admin_password": "Cap_pw2"},
        )
        # A token whose chain started 1 hour past the default 30-day cap.
        stale_origin = dt.now(timezone.utc) - timedelta(hours=settings.session_absolute_max_hours + 1)
        token = create_access_token(
            data={"sub": "cap_admin2"},
            expires_delta=timedelta(hours=24),
            orig_iat=stale_origin.timestamp(),
        )
        resp = await async_client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401, "refresh must be refused past the absolute cap"
        assert resp.json()["detail"] == "Session expired. Please sign in again."

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_refresh_rejected_with_short_cap_setting(self, async_client: AsyncClient, monkeypatch):
        from datetime import datetime as dt, timedelta, timezone

        from backend.app.core.config import settings

        token = await self._login_token(async_client, "cap_admin3", "Cap_pw3")
        monkeypatch.setattr(settings, "session_absolute_max_hours", 0)
        # A zero-hour cap rejects even a brand-new session's refresh.
        resp = await async_client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401
