"""Ephemeral authentication tokens and rate-limit events.

These tables replace the module-level in-memory dicts in mfa.py, making
the 2FA / OIDC flow compatible with multi-worker deployments and persistent
across server restarts.

Tables
------
AuthEphemeralToken
    Short-lived, single-use tokens for:
    - pre_auth   : issued after password check, consumed when 2FA is verified
    - oidc_state : CSRF nonce for the OIDC authorization-code flow
    - oidc_exchange : short bridge token from the OIDC callback to the SPA

AuthRateLimitEvent
    Timestamped events used for sliding-window rate limiting:
    - 2fa_attempt  : each failed 2FA verification attempt
    - email_send   : each OTP email sent (prevents email flooding)
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class TokenType(str, Enum):
    """T3: Enumerated token types for AuthEphemeralToken.token_type.

    Using str-based Enum keeps the stored values human-readable and
    backward-compatible with existing rows.
    """

    PRE_AUTH = "pre_auth"
    OIDC_STATE = "oidc_state"
    OIDC_EXCHANGE = "oidc_exchange"
    PASSWORD_RESET = "password_reset"
    EMAIL_OTP_SETUP = "email_otp_setup"
    SLICER_DOWNLOAD = "slicer_download"
    CONNECT_CODE = "connect_code"
    # A login token handed to a connected app: its jti (in ``nonce``) and app
    # (``provider_id``), so disabling or deleting the app can revoke it. A
    # record, not a credential.
    CONNECT_ACCESS = "connect_access"
    # Written as bare strings where they are used; listed here so every kind is
    # known (see test_token_outlived_session).
    WEBSOCKET = "websocket"
    CAMERA_STREAM = "camera_stream"
    MEDIA = "media"
    REVOKED_JTI = "revoked_jti"  # the logout list, not a credential


class EventType(str, Enum):
    """T3: Enumerated event types for AuthRateLimitEvent.event_type.

    Using str-based Enum keeps the stored values human-readable and
    backward-compatible with existing rows.
    """

    TWO_FA_ATTEMPT = "2fa_attempt"
    EMAIL_SEND = "email_send"
    LOGIN_ATTEMPT = "login_attempt"
    LOGIN_IP = "login_ip"
    PASSWORD_RESET_SEND = "password_reset_send"
    PASSWORD_RESET_IP = "password_reset_ip"
    CONNECT_TOKEN_CLIENT = "connect_client"
    CONNECT_TOKEN_IP = "connect_ip"


class AuthEphemeralToken(Base):
    """Single-use, time-limited token for pre-auth / OIDC flows."""

    __tablename__ = "auth_ephemeral_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    token_type: Mapped[str] = mapped_column(String(20), nullable=False)  # 'pre_auth' | 'oidc_state' | 'oidc_exchange'

    # pre_auth + oidc_exchange: which user this session belongs to
    username: Mapped[str | None] = mapped_column(String(150), nullable=True)

    # oidc_state: which provider initiated the flow
    provider_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # camera_stream + websocket: the API key that minted the token, when one
    # did, so the token carries that key's printer scope (#1727)
    api_key_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # oidc_state: replay-protection nonce embedded in the ID token
    nonce: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # oidc_state: PKCE code verifier (S256 method)
    code_verifier: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # pre_auth: HttpOnly cookie value bound to this token to prevent token theft
    # (XSS can read JS memory but cannot read HttpOnly cookies).
    challenge_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # connect_code: when the consenting session signed in, and when it
    # expires, so a login token minted from the code never outlives it
    auth_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    session_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    # ------------------------------------------------------------------
    # T1: Classmethod factories — enforce required fields per token type
    # and prevent accidentally leaving optional fields at their defaults.
    # ------------------------------------------------------------------

    @classmethod
    def new_connect_code(
        cls,
        code_hash: str,
        username: str,
        app_id: int,
        code_challenge: str,
        expires_at: datetime,
        created_at: datetime | None = None,
        auth_time: datetime | None = None,
        session_expires_at: datetime | None = None,
    ) -> AuthEphemeralToken:
        """Create a connected-app authorization code.

        Only the SHA-256 of the code is stored (``token``), so a database read
        does not yield a usable code. Field reuse: ``provider_id`` holds the
        connected app's id and ``nonce`` the PKCE S256 challenge.
        ``auth_time`` and ``session_expires_at`` come from the consenting
        session; a login token minted from the code is capped by them.
        """
        return cls(
            token=code_hash,
            token_type=TokenType.CONNECT_CODE,
            username=username,
            provider_id=app_id,
            nonce=code_challenge,
            expires_at=expires_at,
            auth_time=auth_time,
            session_expires_at=session_expires_at,
            # When the minting session began (core/auth.session_dated), if given
            **({"created_at": created_at} if created_at is not None else {}),
        )

    @classmethod
    def new_connect_access(cls, jti: str, username: str, app_id: int, expires_at: datetime) -> AuthEphemeralToken:
        """Record a login token handed to a connected app, so it can be revoked.

        ``nonce`` holds the token's jti and ``provider_id`` the app. ``token``
        is the jti with a prefix: the logout list (revoked_jti) stores the bare
        jti in the same unique column, and must still be able to.
        """
        return cls(
            token=f"ca_{jti}",
            token_type=TokenType.CONNECT_ACCESS,
            username=username,
            provider_id=app_id,
            nonce=jti,
            expires_at=expires_at,
        )


class AuthRateLimitEvent(Base):
    """Timestamped events used for sliding-window rate limiting."""

    __tablename__ = "auth_rate_limit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(150), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)  # '2fa_attempt' | 'email_send'
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
