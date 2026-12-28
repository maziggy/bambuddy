"""Server-side browser sessions with opaque, host-only cookies."""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from typing import TypedDict

import jwt
from fastapi import HTTPException, Request, Response
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import URL, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.app.core.encryption import decrypt_secret, encrypt_secret, is_encryption_active
from backend.app.models.auth_ephemeral import BrowserSession

_COOKIE_NAME = "printops_session"
_SECURE_COOKIE_NAME = "__Host-printops_session"
_SESSION_HEADER = "X-PrintOps-Session"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# An open app renews its session after this share of the lifetime (2 h of 24 h).
_RENEW_FRACTION = 1 / 12


class LoginCredential(TypedDict, total=False):
    access_token: str | None
    token_type: str
    session_expires_at: int
    session_renew_at: int | None


@dataclass(frozen=True)
class BrowserAccess:
    key_hash: str = field(repr=False)
    encrypted_credential: str = field(repr=False)
    expires_at: datetime
    renewal_cookie: str | None = field(repr=False)


def _cookie_name(request: Request) -> str:
    from backend.app.core.auth import _cookie_secure

    return _SECURE_COOKIE_NAME if _cookie_secure(request) else _COOKIE_NAME


def _cookie_value(request: Request) -> str | None:
    value = request.cookies.get(_cookie_name(request))
    return value if value and re.fullmatch(r"[A-Za-z0-9_-]{43}", value) else None


def _key_hash(value: str) -> str:
    return sha256(value.encode("ascii")).hexdigest()


def _authority(url: URL, scheme: str) -> tuple[str | None, int]:
    port = url.port
    return url.hostname, port if port is not None else (443 if scheme == "https" else 80)


def same_browser_origin(request: Request) -> bool:
    """Compare the browser's Origin with the effective host and trusted scheme."""
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None and site != "same-origin":
        return False

    scheme = "https" if _cookie_name(request) == _SECURE_COOKIE_NAME else "http"
    try:
        origin = URL(request.headers.get("Origin", ""))
        return bool(
            origin.scheme == scheme
            and origin.hostname
            and origin.username is None
            and not origin.path
            and not origin.query
            and not origin.fragment
            and _authority(origin, scheme) == _authority(request.url, scheme)
        )
    except ValueError:
        return False


def browser_login_mode(request: Request) -> str | None:
    mode = request.headers.get(_SESSION_HEADER)
    if mode is None:
        return None
    if mode not in {"session", "persistent"}:
        raise HTTPException(400, "Invalid browser session mode")
    if not same_browser_origin(request):
        raise HTTPException(403, "Same-origin browser request required")
    return mode


def browser_access(request: Request) -> BrowserAccess | None:
    return getattr(request.state, "browser_access", None)


def has_browser_cookie(request: Request) -> bool:
    return getattr(request.state, "has_browser_cookie", False)


def _seal(credential: str) -> str:
    if is_encryption_active() and (encrypted := encrypt_secret(credential)):
        return encrypted
    raise HTTPException(503, "Browser session storage is unavailable")


def _claims(credential: str) -> dict:
    from backend.app.core import auth

    return jwt.decode(credential, auth.SECRET_KEY, algorithms=[auth.ALGORITHM], options={"verify_exp": False})


def _absolute_expiry(claims: dict) -> datetime:
    from backend.app.core import auth

    start = datetime.fromtimestamp(claims.get("orig_iat") or claims["iat"], tz=timezone.utc)
    return start + timedelta(hours=auth.settings.session_absolute_max_hours)


def _expiry(claims: dict) -> datetime:
    return min(datetime.fromtimestamp(claims["exp"], tz=timezone.utc), _absolute_expiry(claims))


def _renew_at(claims: dict) -> int | None:
    """When an open app should renew, or None once renewal cannot extend the session."""
    expiry = _expiry(claims)
    # JWT expiry has whole seconds, the session origin does not.
    if int(expiry.timestamp()) >= int(_absolute_expiry(claims).timestamp()):
        return None
    issued = float(claims["iat"])
    return int(issued + (expiry.timestamp() - issued) * _RENEW_FRACTION)


def browser_session_times(request: Request) -> dict[str, int | None]:
    """Expiry and renewal time of the request's cookie session for /auth/status."""
    access = browser_access(request)
    if access is None:
        return {"session_expires_at": None, "session_renew_at": None}
    renew_at = None
    credential = _open(access.encrypted_credential)
    if credential and not credential.startswith("bb_"):
        try:
            renew_at = _renew_at(_claims(credential))
        except jwt.PyJWTError:
            pass  # A signing-key change has already invalidated this session.
    return {"session_expires_at": int(access.expires_at.timestamp()), "session_renew_at": renew_at}


def _set_cookie(request: Request, response: Response, value: str, max_age: int | None) -> None:
    name = _cookie_name(request)
    response.set_cookie(
        name, value, max_age=max_age, secure=name == _SECURE_COOKIE_NAME, httponly=True, samesite="strict", path="/"
    )
    response.headers["Cache-Control"] = "no-store"


async def _retire(db: AsyncSession, credential: str | None) -> str | None:
    from backend.app.core import auth

    if not credential or credential.startswith("bb_"):
        return None
    try:
        claims = _claims(credential)
    except jwt.PyJWTError:
        return None  # A signing-key change has already invalidated this session.
    jti = claims["jti"]
    await auth.record_jti_revocation(db, jti, datetime.fromtimestamp(claims["exp"], tz=timezone.utc), claims["sub"])
    return jti


async def _commit_session_change(db: AsyncSession, credential: str | None) -> None:
    from backend.app.core.websocket import ws_manager

    retired_jti = await _retire(db, credential)
    await db.commit()
    if retired_jti is not None:
        await ws_manager.close_session(retired_jti)


async def _delete_session(db: AsyncSession, request: Request) -> str | None:
    value = _cookie_value(request)
    if value is None:
        return None
    encrypted = await db.scalar(
        delete(BrowserSession).where(BrowserSession.key_hash == _key_hash(value)).returning(BrowserSession.credential)
    )
    return _open(encrypted)


def _open(encrypted: str | None) -> str | None:
    try:
        return decrypt_secret(encrypted)
    except RuntimeError:
        # A session sealed with a previous key cannot authenticate.
        return None


async def start_browser_session(
    db: AsyncSession,
    request: Request,
    response: Response,
    credential: str,
    mode: str,
    *,
    expires_at: datetime | None = None,
) -> LoginCredential:
    now = datetime.now(timezone.utc)
    claims = _claims(credential) if expires_at is None else None
    expiry = _expiry(claims) if claims is not None else expires_at
    if expiry is None or expiry <= now:
        raise HTTPException(401, "Session expired. Please sign in again.")
    max_age = None
    if mode == "persistent":
        deadline = _absolute_expiry(claims) if claims is not None else expiry
        max_age = max(1, int((deadline - now).total_seconds()))
    value = token_urlsafe(32)
    previous = await _delete_session(db, request)
    db.add(
        BrowserSession(
            key_hash=_key_hash(value),
            credential=_seal(credential),
            expires_at=expiry,
            renewal_cookie=_seal(value) if claims is None else None,
        )
    )
    await _commit_session_change(db, previous)
    _set_cookie(request, response, value, max_age)
    return {
        "token_type": "cookie",
        "session_expires_at": int(expiry.timestamp()),
        "session_renew_at": _renew_at(claims) if claims is not None else None,
    }


async def login_credential(db: AsyncSession, request: Request, response: Response, jwt_token: str) -> LoginCredential:
    mode = browser_login_mode(request)
    if mode is None:
        return {"access_token": jwt_token, "token_type": "bearer"}
    return await start_browser_session(db, request, response, jwt_token, mode)


async def renew_browser_session(
    db: AsyncSession,
    request: Request,
    response: Response,
    access: BrowserAccess,
    credential: str,
    *,
    expires_at: datetime | None = None,
) -> LoginCredential:
    claims = _claims(credential) if expires_at is None else None
    expiry = _expiry(claims) if claims is not None else expires_at
    # Kiosks renew the server-issued cookie without reflecting the request cookie.
    renewal_value = _open(access.renewal_cookie) if expires_at is not None else None
    if expires_at is not None and renewal_value is None:
        raise HTTPException(401, "Session expired. Please sign in again.")
    now = datetime.now(timezone.utc)
    if expiry is None or expiry <= now:
        raise HTTPException(401, "Session expired. Please sign in again.")

    updated = await db.scalar(
        update(BrowserSession)
        .where(
            BrowserSession.key_hash == access.key_hash,
            BrowserSession.credential == access.encrypted_credential,
            BrowserSession.expires_at > now,
        )
        .values(credential=_seal(credential), expires_at=expiry)
        .returning(BrowserSession.expires_at)
    )
    if updated is None:
        # Another tab may already have renewed this cookie. Report that expiry.
        updated = await db.scalar(
            select(BrowserSession.expires_at).where(
                BrowserSession.key_hash == access.key_hash, BrowserSession.expires_at > now
            )
        )
        if updated is None:
            raise HTTPException(401, "Session expired. Please sign in again.")
    else:
        await _commit_session_change(db, _open(access.encrypted_credential))
    updated = updated.replace(tzinfo=timezone.utc)  # AuthDateTime reads naive UTC.
    if renewal_value is not None:
        _set_cookie(request, response, renewal_value, max(1, int((updated - now).total_seconds())))
    return {
        "token_type": "cookie",
        "session_expires_at": int(updated.timestamp()),
        "session_renew_at": _renew_at(claims) if claims is not None else None,
    }


async def drop_browser_sessions(db: AsyncSession) -> None:
    await db.execute(delete(BrowserSession))


async def end_browser_session(db: AsyncSession, request: Request, response: Response) -> None:
    if not same_browser_origin(request):
        raise HTTPException(403, "Same-origin browser request required")
    previous = await _delete_session(db, request)
    await _commit_session_change(db, previous)
    _set_cookie(request, response, "", 0)


class BrowserSessionMiddleware:
    """Resolve cookie credentials before the existing route and gateway checks."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api/"):
            denied = await self._authenticate(Request(scope))
            if denied is not None:
                await denied(scope, receive, send)
                return
        await self.app(scope, receive, send)

    @staticmethod
    async def _authenticate(request: Request) -> Response | None:
        from backend.app.core import auth

        # Explicit credentials retain priority and their own authentication rules.
        value = _cookie_value(request)
        if value is None or "authorization" in request.headers or "x-api-key" in request.headers:
            return None
        if request.method in _SAFE_METHODS:
            if request.headers.get("Sec-Fetch-Site") in {"same-site", "cross-site"}:
                return None
        elif not same_browser_origin(request):
            return JSONResponse({"detail": "Same-origin browser request required"}, status_code=403)

        request.state.has_browser_cookie = True
        async with auth.async_session() as db:
            key_hash = _key_hash(value)
            session = await db.scalar(
                select(BrowserSession).where(
                    BrowserSession.key_hash == key_hash, BrowserSession.expires_at > datetime.now(timezone.utc)
                )
            )
            if session is not None:
                credential = _open(session.credential)
                if credential:
                    request.state.browser_access = BrowserAccess(
                        key_hash,
                        session.credential,
                        session.expires_at.replace(tzinfo=timezone.utc),
                        session.renewal_cookie,
                    )
                    MutableHeaders(scope=request.scope)["Authorization"] = f"Bearer {credential}"
        return None
