"""Connected apps: sign users in to external applications with Bambuddy.

A minimal OAuth 2.0 authorization-code flow with PKCE (S256 only):

1. The app sends the user's browser to the SPA page ``/connect/authorize``.
   The page, running with the user's normal Bambuddy session, calls
   ``GET /connect/authorize/info`` to show who is asking and, after consent,
   ``POST /connect/authorize`` for a code. It then sends the browser back to
   the app's registered callback URL with that code.
2. The app calls ``POST /connect/token`` with the code, the PKCE verifier and,
   for a confidential app, its client secret, and receives the user's
   identity and permissions.

A confidential app (a server, with a secret) does not get the user's Bambuddy
login token, unless an admin lets it act as the user (``can_act_as_user``). A
native app (installed on a phone or desktop, no secret) always gets one: it is
the user's own client, signing them in the way the web UI does. Because any
app on a phone can claim a native app's callback scheme, the user confirms
every native sign-in; no consent is remembered for it.

A login token handed to an app follows the rules of the session it came from:
it carries that session's ``auth_time``, expires no later than it, and stops
working on a password change or when the user is disabled, like any login
token. It is also revoked when the app is disabled or deleted, or loses
``can_act_as_user``, and for one user when that user revokes the app's access
(``DELETE /connect/grants/{app_id}``, from their account menu).

What a code is worth is deliberately small: single use, 60 seconds, bound to
one app, its exact callback URL and the PKCE challenge, and for a confidential
app only redeemable with its secret.

Sign-in through an app only exists while Bambuddy authentication is enabled.
With it disabled there are no users to sign in, and both authorize and token
answer ``auth_disabled`` so the app can fall back to its own login rather
than let everyone in.
"""

import base64
import functools
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import (
    ALGORITHM,
    SECRET_KEY,
    RequireAdminIfAuthEnabled,
    RequirePermissionIfAuthEnabled,
    create_access_token,
    get_current_user,
    get_password_hash,
    get_user_by_username,
    is_auth_enabled,
    minting_session_limits,
    refuse_app_session,
    resolve_session_max_minutes,
    security,
    session_dated,
    token_outlived_its_session,
    verify_password,
)
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.websocket import ws_manager
from backend.app.models.auth_ephemeral import AuthEphemeralToken, EventType, TokenType
from backend.app.models.connected_app import CLIENT_TYPE_NATIVE, ConnectedApp, ConnectedAppGrant
from backend.app.models.user import User
from backend.app.schemas.connected_app import (
    ConnectAuthorizeInfo,
    ConnectAuthorizeRequest,
    ConnectAuthorizeResponse,
    ConnectedAppCreate,
    ConnectedAppGrantResponse,
    ConnectedAppResponse,
    ConnectedAppSecretResponse,
    ConnectedAppUpdate,
    ConnectedClientInfo,
    ConnectedUser,
    ConnectTokenRequest,
    ConnectTokenResponse,
    validate_redirect_uri_for,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connect", tags=["connected-apps"])

CODE_TTL = timedelta(seconds=60)
# Failed token exchanges tolerated per client and per IP in the rate-limit
# window (mfa.LOCKOUT_WINDOW). A working app fails almost never; this only has
# to stop someone guessing secrets or codes.
MAX_FAILED_TOKEN_EXCHANGES = 20

AUTH_DISABLED = "auth_disabled"


@functools.cache
def _dummy_secret_hash() -> str:
    """Verified against when the client_id is unknown, so an unknown client
    costs the same bcrypt round as a wrong secret and the two can't be told
    apart by timing. Built on first use to keep bcrypt out of import time."""
    return get_password_hash(secrets.token_urlsafe(32))


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _new_client_credentials() -> tuple[str, str]:
    return f"bba_{secrets.token_hex(12)}", f"bbs_{secrets.token_urlsafe(32)}"


def _with_secret(app: ConnectedApp, client_secret: str | None) -> ConnectedAppSecretResponse:
    return ConnectedAppSecretResponse(
        **ConnectedAppResponse.model_validate(app).model_dump(), client_secret=client_secret
    )


async def _get_app_or_404(db: AsyncSession, app_id: int) -> ConnectedApp:
    app = await db.get(ConnectedApp, app_id)
    if app is None:
        raise HTTPException(404, "Connected app not found")
    return app


# Tokens a connected app can mint with its login token (auth.app_bound).
APP_MINTED_TOKEN_TYPES = (TokenType.WEBSOCKET, TokenType.CAMERA_STREAM, TokenType.MEDIA, TokenType.SLICER_DOWNLOAD)


def _of_user(username: str | None) -> list:
    """Rows of one user only (usernames are unique without case), or of everyone."""
    if username is None:
        return []
    return [func.lower(AuthEphemeralToken.username) == username.lower()]


async def _revoke_app_tokens(db: AsyncSession, app_id: int, username: str | None = None) -> int:
    """Revoke the login tokens handed to an app, through the logout list:
    every user's, or with ``username`` only that user's.

    Login tokens are stateless JWTs; what stops one early is its jti on the
    revoked list, which every route checks. Expired ones need nothing. The
    caller commits.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # The short-lived tokens the app minted with them (auth.app_bound) go with them.
    await db.execute(
        delete(AuthEphemeralToken).where(
            AuthEphemeralToken.token_type.in_(APP_MINTED_TOKEN_TYPES),
            AuthEphemeralToken.provider_id == app_id,
            *_of_user(username),
        )
    )
    issued = (
        await db.execute(
            delete(AuthEphemeralToken)
            .where(
                AuthEphemeralToken.token_type == TokenType.CONNECT_ACCESS,
                AuthEphemeralToken.provider_id == app_id,
                *_of_user(username),
            )
            .returning(AuthEphemeralToken.nonce, AuthEphemeralToken.username, AuthEphemeralToken.expires_at)
        )
    ).all()
    live = {jti: (username, expires_at) for jti, username, expires_at in issued if jti and expires_at > now}
    if not live:
        return 0
    # A token its holder already signed out with is on the list.
    listed = set(
        (
            await db.execute(
                select(AuthEphemeralToken.token).where(
                    AuthEphemeralToken.token_type == TokenType.REVOKED_JTI,
                    AuthEphemeralToken.token.in_(live),
                )
            )
        ).scalars()
    )
    for jti, (username, expires_at) in live.items():
        if jti not in listed:
            db.add(
                AuthEphemeralToken(
                    token=jti, token_type=TokenType.REVOKED_JTI, username=username, expires_at=expires_at
                )
            )
    return len(live)


async def _close_app_sockets(app_id: int, user_id: int | None = None) -> None:
    """Close the WebSockets the app opened, after the commit that revoked its
    tokens: a socket is checked only when it connects, and one connecting in
    between finds its token gone."""
    await ws_manager.close_app(app_id, user_id)


async def _forget_consent(db: AsyncSession, app_id: int) -> None:
    """Drop the app's grants and pending codes: everyone is asked again. The caller commits."""
    await db.execute(delete(ConnectedAppGrant).where(ConnectedAppGrant.app_id == app_id))
    await db.execute(
        delete(AuthEphemeralToken).where(
            AuthEphemeralToken.token_type == TokenType.CONNECT_CODE,
            AuthEphemeralToken.provider_id == app_id,
        )
    )


def _refuse_builtin(app: ConnectedApp) -> None:
    if app.builtin:
        raise HTTPException(400, "A built-in app can only be enabled or disabled")


# --------------------------------------------------------------------------
# Admin: register and manage apps
# --------------------------------------------------------------------------


@router.get("/apps", response_model=list[ConnectedAppResponse])
async def list_connected_apps(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    result = await db.execute(select(ConnectedApp).order_by(ConnectedApp.created_at.desc()))
    return list(result.scalars().all())


@router.post("/apps", response_model=ConnectedAppSecretResponse)
async def create_connected_app(
    data: ConnectedAppCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _admin: User | None = RequireAdminIfAuthEnabled(),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Register an app. The client secret is in this response and nowhere else.
    A native app gets none."""
    if not await is_auth_enabled(db):
        # Nobody could sign in through it, and an admin who set one up would
        # reasonably assume the app is now protected by Bambuddy's login.
        raise HTTPException(400, "Connected apps require authentication to be enabled")
    client_id, client_secret = _new_client_credentials()
    native = data.client_type == CLIENT_TYPE_NATIVE
    app = ConnectedApp(
        name=data.name.strip(),
        client_id=client_id,
        # A native app has no secret: nothing is ever checked against this.
        client_secret_hash="" if native else get_password_hash(client_secret),
        redirect_uri=data.redirect_uri,
        enabled=True,
        client_type=data.client_type,
        can_act_as_user=data.can_act_as_user,
        created_by_id=current_user.id if current_user else None,
    )
    db.add(app)
    await db.commit()
    await db.refresh(app)
    logger.info("Connected app %s '%s' (%s) registered", app.id, app.name, app.client_type)
    return _with_secret(app, None if native else client_secret)


@router.patch("/apps/{app_id}", response_model=ConnectedAppResponse)
async def update_connected_app(
    app_id: int,
    data: ConnectedAppUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Change an app. Disabling it, or taking away can_act_as_user, revokes
    the login tokens it was given; allowing it to act as the user asks everyone
    for consent again, since they agreed only to share who they are."""
    app = await _get_app_or_404(db, app_id)
    if app.builtin and (data.name is not None or data.redirect_uri is not None or data.can_act_as_user is not None):
        _refuse_builtin(app)
    if data.can_act_as_user is not None and app.is_native:
        raise HTTPException(400, "Native apps always act as the user")
    if data.name is not None:
        app.name = data.name.strip()
    if data.redirect_uri is not None:
        try:
            app.redirect_uri = validate_redirect_uri_for(app.client_type, data.redirect_uri)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    revoked = False
    if data.enabled is not None:
        if app.enabled and not data.enabled:
            await _revoke_app_tokens(db, app.id)
            revoked = True
        app.enabled = data.enabled
    if data.can_act_as_user is not None and data.can_act_as_user != app.can_act_as_user:
        if data.can_act_as_user:
            await _forget_consent(db, app.id)
        else:
            await _revoke_app_tokens(db, app.id)
            revoked = True
        app.can_act_as_user = data.can_act_as_user
    await db.commit()
    if revoked:
        await _close_app_sockets(app_id)
    await db.refresh(app)
    return app


@router.post("/apps/{app_id}/rotate-secret", response_model=ConnectedAppSecretResponse)
async def rotate_connected_app_secret(
    app_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Replace the client secret. The old one stops working immediately."""
    app = await _get_app_or_404(db, app_id)
    if app.is_native:
        raise HTTPException(400, "A native app has no secret")
    _, client_secret = _new_client_credentials()
    app.client_secret_hash = get_password_hash(client_secret)
    await db.commit()
    await db.refresh(app)
    logger.info("Connected app %s secret rotated", app.id)
    return _with_secret(app, client_secret)


@router.delete("/apps/{app_id}")
async def delete_connected_app(
    app_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    app = await _get_app_or_404(db, app_id)
    _refuse_builtin(app)
    # Outstanding codes would fail anyway (their app is gone); drop them now.
    await _forget_consent(db, app.id)
    await _revoke_app_tokens(db, app.id)
    await db.delete(app)
    await db.commit()
    await _close_app_sockets(app_id)
    logger.info("Connected app %s deleted", app_id)
    return {"message": "Connected app deleted"}


@router.get("/clients/{client_id}", response_model=ConnectedClientInfo)
async def native_client_info(
    client_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Public: whether a native app may sign in here, so it knows whether to
    offer "Sign in in browser". Confidential apps are not listed."""
    result = await db.execute(
        select(ConnectedApp).where(ConnectedApp.client_id == client_id, ConnectedApp.client_type == CLIENT_TYPE_NATIVE)
    )
    app = result.scalar_one_or_none()
    if app is None:
        raise HTTPException(404, "Unknown app")
    return ConnectedClientInfo(
        client_id=app.client_id, name=app.name, enabled=app.enabled and await is_auth_enabled(db)
    )


# --------------------------------------------------------------------------
# Authorize: called by the SPA with the signed-in user's session
# --------------------------------------------------------------------------


async def require_signed_in_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)] = None,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> User:
    """The user behind a Bambuddy login token. API keys are refused.

    An API key would let a script sign its owner in to an app without the
    owner ever seeing a consent screen; only a person's own session may do
    that. ``get_current_user`` accepts JWTs only, so a ``bb_`` key fails there.
    """
    if not await is_auth_enabled(db):
        raise HTTPException(409, AUTH_DISABLED)
    return await get_current_user(credentials)


async def _app_for_authorize(db: AsyncSession, client_id: str, redirect_uri: str) -> ConnectedApp:
    # A connected app's login token may not sign its user in to an app (#3293):
    # that app's token would outlive this one's revocation.
    refuse_app_session("Sign-ins to connected apps")
    result = await db.execute(select(ConnectedApp).where(ConnectedApp.client_id == client_id))
    app = result.scalar_one_or_none()
    # One message for every case: the page must not redirect anywhere unless
    # all of these hold, and there is nothing useful to tell the user apart.
    if app is None or not app.enabled or not hmac.compare_digest(app.redirect_uri, redirect_uri):
        raise HTTPException(400, "Unknown app, app disabled, or callback URL does not match its registration")
    return app


@router.get("/authorize/info", response_model=ConnectAuthorizeInfo)
async def authorize_info(
    client_id: str = Query(..., max_length=64),
    redirect_uri: str = Query(..., max_length=500),
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(require_signed_in_user),
):
    """What the consent screen shows. Validates the request before the page acts on it."""
    app = await _app_for_authorize(db, client_id, redirect_uri)
    granted = await db.execute(
        select(ConnectedAppGrant.id).where(ConnectedAppGrant.app_id == app.id, ConnectedAppGrant.user_id == user.id)
    )
    return ConnectAuthorizeInfo(
        app_name=app.name,
        username=user.username,
        # A native app asks every time (see ConnectedAppGrant).
        already_granted=not app.is_native and granted.scalar_one_or_none() is not None,
        client_type="native" if app.is_native else "confidential",
        acts_as_user=app.acts_as_user,
    )


@router.post("/authorize", response_model=ConnectAuthorizeResponse)
async def authorize(
    data: ConnectAuthorizeRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(require_signed_in_user),
):
    """Issue a code for the signed-in user and record their consent."""
    app = await _app_for_authorize(db, data.client_id, data.redirect_uri)
    now = datetime.now(timezone.utc)

    # Keep the table small: codes live for a minute, so anything expired is junk.
    await db.execute(
        delete(AuthEphemeralToken).where(
            AuthEphemeralToken.token_type == TokenType.CONNECT_CODE,
            AuthEphemeralToken.expires_at < now,
        )
    )

    if not app.is_native:
        granted = await db.execute(
            select(ConnectedAppGrant.id).where(ConnectedAppGrant.app_id == app.id, ConnectedAppGrant.user_id == user.id)
        )
        if granted.scalar_one_or_none() is None:
            db.add(ConnectedAppGrant(app_id=app.id, user_id=user.id))

    # Caps a login token minted from this code (point 5 of #3293)
    limits = minting_session_limits()
    auth_time, session_expires_at = limits if limits is not None else (None, None)

    code = secrets.token_urlsafe(32)
    # Read before the commit: a rollback below expires what this session loaded,
    # and reading it then raises in async SQLAlchemy.
    username, user_id, app_id, redirect_uri = user.username, user.id, app.id, app.redirect_uri

    def new_code() -> AuthEphemeralToken:
        return AuthEphemeralToken.new_connect_code(
            code_hash=_hash_code(code),
            username=username,
            app_id=app_id,
            code_challenge=data.code_challenge,
            expires_at=now + CODE_TTL,
            auth_time=auth_time,
            session_expires_at=session_expires_at,
            # When the session that consents began (core/auth.session_dated)
            **session_dated(username),
        )

    db.add(new_code())
    try:
        await db.commit()
    except IntegrityError:
        # Two tabs consenting at once both inserted the grant; the other one won.
        await db.rollback()
        db.add(new_code())
        await db.commit()

    logger.info("Connected app %s: code issued for user %s", app_id, user_id)
    return ConnectAuthorizeResponse(code=code, redirect_uri=redirect_uri)


# --------------------------------------------------------------------------
# The signed-in user's own apps: which they let in, and taking that back
# --------------------------------------------------------------------------


@router.get("/grants", response_model=list[ConnectedAppGrantResponse])
async def list_my_connected_apps(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(require_signed_in_user),
):
    """The apps the signed-in user let in: a server app they allowed, and any
    app that holds a login token for them. Only their own; an admin sees
    other users' apps nowhere here either."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    grant_rows = await db.execute(
        select(ConnectedAppGrant.app_id, ConnectedAppGrant.granted_at).where(ConnectedAppGrant.user_id == user.id)
    )
    granted = dict(grant_rows.all())
    signed_in = {
        app_id: (last_sign_in, until)
        for app_id, last_sign_in, until in (
            await db.execute(
                select(
                    AuthEphemeralToken.provider_id,
                    func.max(AuthEphemeralToken.created_at),
                    func.max(AuthEphemeralToken.expires_at),
                )
                .where(
                    AuthEphemeralToken.token_type == TokenType.CONNECT_ACCESS,
                    AuthEphemeralToken.expires_at > now,
                    *_of_user(user.username),
                )
                .group_by(AuthEphemeralToken.provider_id)
            )
        ).all()
        if app_id is not None
    }
    app_ids = set(granted) | set(signed_in)
    if not app_ids:
        return []
    apps = (await db.execute(select(ConnectedApp).where(ConnectedApp.id.in_(app_ids)))).scalars().all()
    return [
        ConnectedAppGrantResponse(
            app_id=app.id,
            app_name=app.name,
            client_type="native" if app.is_native else "confidential",
            acts_as_user=app.acts_as_user,
            enabled=app.enabled,
            granted_at=granted.get(app.id),
            last_sign_in_at=signed_in.get(app.id, (None, None))[0],
            signed_in_until=signed_in.get(app.id, (None, None))[1],
        )
        for app in sorted(apps, key=lambda a: (a.name.lower(), a.id))
    ]


@router.delete("/grants/{app_id}", status_code=204)
async def revoke_my_connected_app(
    app_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(require_signed_in_user),
):
    """Take back what the signed-in user allowed an app, at once: their
    consent (the next sign-in asks again), their codes not yet redeemed, and
    the login tokens the app holds for them. Other users keep theirs.

    404 when the app has nothing of theirs, also when the app belongs to no
    one: a user can't learn anything about other users' grants here.
    """
    username, user_id = user.username, user.id
    removed_grant = (
        await db.execute(
            delete(ConnectedAppGrant)
            .where(ConnectedAppGrant.app_id == app_id, ConnectedAppGrant.user_id == user_id)
            .returning(ConnectedAppGrant.id)
        )
    ).first()
    pending_codes = (
        await db.execute(
            delete(AuthEphemeralToken)
            .where(
                AuthEphemeralToken.token_type == TokenType.CONNECT_CODE,
                AuthEphemeralToken.provider_id == app_id,
                AuthEphemeralToken.expires_at > datetime.now(timezone.utc),
                *_of_user(username),
            )
            .returning(AuthEphemeralToken.id)
        )
    ).all()
    revoked = await _revoke_app_tokens(db, app_id, username)
    if removed_grant is None and not pending_codes and not revoked:
        await db.rollback()
        raise HTTPException(404, "This app has no access to your account")
    await db.commit()
    await _close_app_sockets(app_id, user_id)
    logger.info("Connected app %s: user %s revoked its access (%d login tokens)", app_id, user_id, revoked)
    return Response(status_code=204)


# --------------------------------------------------------------------------
# Token: called by the app's server, authenticated by its client secret
# --------------------------------------------------------------------------


def _token_error(status_code: int, error: str) -> HTTPException:
    return HTTPException(status_code, {"error": error})


async def _mint_login_token(
    db: AsyncSession, app: ConnectedApp, username: str, jti: str, auth_time: datetime, session_expires_at: datetime
) -> tuple[str, datetime] | None:
    """The login token recorded as ``jti`` (exchange_code), capped by the
    session that consented.

    exp = min(now + the session lifetime setting, that session's exp), and
    auth_time is that session's, so a token minted from a token is never worth
    more than the one it came from. None if that session has already ended.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    expires_at = min(now + timedelta(minutes=await resolve_session_max_minutes(db)), session_expires_at)
    if expires_at <= now:
        return None
    token = create_access_token(
        data={
            "sub": username,
            "jti": jti,
            "auth_time": int(auth_time.replace(tzinfo=timezone.utc).timestamp()),
            # Which app holds it, for whoever reads the token, and its id for
            # the tokens it mints with it (auth.app_bound)
            "azp": app.client_id,
            "app_id": app.id,
        },
        expires_delta=expires_at - now,
    )
    claims = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    expires_at = datetime.fromtimestamp(claims["exp"], tz=timezone.utc).replace(tzinfo=None)
    # Expired records are junk: their tokens fail on their own.
    await db.execute(
        delete(AuthEphemeralToken).where(
            AuthEphemeralToken.token_type == TokenType.CONNECT_ACCESS,
            AuthEphemeralToken.expires_at < now,
        )
    )
    await db.execute(
        update(AuthEphemeralToken).where(AuthEphemeralToken.token == f"ca_{jti}").values(expires_at=expires_at)
    )
    return token, expires_at


@router.post("/token", response_model=ConnectTokenResponse, response_model_exclude_unset=True)
async def exchange_code(
    request: Request,
    data: ConnectTokenRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Swap a code for the user's identity and permissions, and for an app
    that acts as the user, a login token.

    Every failure after the rate-limit checks counts against the caller's IP,
    and for a server app also against the app, which guards its secret from
    guesses spread over many addresses. A mobile or desktop app has no secret
    and a public client ID: a count per app would let anyone lock every user
    of it out, so it has only the count per IP. The response says only
    ``invalid_client`` (who is asking is wrong) or ``invalid_grant`` (the code
    is), never which check failed.
    """
    from backend.app.api.routes.auth import _get_client_ip
    from backend.app.api.routes.mfa import check_rate_limit, clear_failed_attempts, record_failed_attempt

    client_ip = _get_client_ip(request)
    await check_rate_limit(
        db, client_ip, event_type=EventType.CONNECT_TOKEN_IP, max_attempts=MAX_FAILED_TOKEN_EXCHANGES
    )
    app = (await db.execute(select(ConnectedApp).where(ConnectedApp.client_id == data.client_id))).scalar_one_or_none()
    count_client = app is None or not app.is_native
    if count_client:
        await check_rate_limit(
            db, data.client_id, event_type=EventType.CONNECT_TOKEN_CLIENT, max_attempts=MAX_FAILED_TOKEN_EXCHANGES
        )

    # The jti of the login token recorded for this exchange, if any.
    jti: str | None = None

    async def fail(status_code: int, error: str, reason: str) -> HTTPException:
        if jti is not None:
            await db.execute(delete(AuthEphemeralToken).where(AuthEphemeralToken.token == f"ca_{jti}"))
            await db.commit()
        if count_client:
            await record_failed_attempt(db, data.client_id, event_type=EventType.CONNECT_TOKEN_CLIENT)
        await record_failed_attempt(db, client_ip, event_type=EventType.CONNECT_TOKEN_IP)
        logger.warning("Connected app token exchange refused for client %s: %s", data.client_id, reason)
        return _token_error(status_code, error)

    if not await is_auth_enabled(db):
        raise _token_error(400, AUTH_DISABLED)

    if app is not None and app.is_native:
        # No secret to check, and one that is sent means the caller is confused
        # about what it is talking to.
        if data.client_secret is not None:
            raise await fail(401, "invalid_client", "secret sent for a native app")
    else:
        secret_ok = data.client_secret is not None and verify_password(
            data.client_secret, app.client_secret_hash if app else _dummy_secret_hash()
        )
        if data.client_secret is None:
            # The same bcrypt round as a wrong secret, so the two look alike.
            verify_password("", _dummy_secret_hash())
        if app is None or not secret_ok:
            raise await fail(401, "invalid_client", "unknown client or wrong secret")
    if not app.enabled:
        raise await fail(401, "invalid_client", "app disabled")

    # Consume first, then check: DELETE ... RETURNING makes the code single-use
    # even under concurrent exchanges, and a code that fails a later check is
    # spent all the same.
    now = datetime.now(timezone.utc)
    consumed = await db.execute(
        delete(AuthEphemeralToken)
        .where(
            AuthEphemeralToken.token == _hash_code(data.code),
            AuthEphemeralToken.token_type == TokenType.CONNECT_CODE,
            AuthEphemeralToken.provider_id == app.id,
            AuthEphemeralToken.expires_at > now,
        )
        .returning(
            AuthEphemeralToken.username,
            AuthEphemeralToken.nonce,
            AuthEphemeralToken.created_at,
            AuthEphemeralToken.auth_time,
            AuthEphemeralToken.session_expires_at,
        )
    )
    row = consumed.one_or_none()
    if row is not None and app.acts_as_user:
        # The login token is on record in the same commit that spends its
        # code. A revoke that commits after it deletes the record (the token
        # dies, auth.app_access_live); one that commits before it has already
        # spent the code, and this exchange finds none. Either way no token
        # outlives a revoke (#3293).
        jti = secrets.token_hex(16)
        db.add(
            AuthEphemeralToken.new_connect_access(
                jti, row.username, app.id, row.session_expires_at or now.replace(tzinfo=None)
            )
        )
    await db.commit()
    if row is None:
        raise await fail(400, "invalid_grant", "unknown, expired, reused or foreign code")
    username, code_challenge, minted_at, auth_time, session_expires_at = row
    if await token_outlived_its_session(db, username, minted_at):
        raise await fail(400, "invalid_grant", "code from before the user's current session")

    if not hmac.compare_digest(app.redirect_uri, data.redirect_uri):
        raise await fail(400, "invalid_grant", "callback URL mismatch")
    if not code_challenge or not hmac.compare_digest(_s256(data.code_verifier), code_challenge):
        raise await fail(400, "invalid_grant", "PKCE verifier mismatch")

    user = await get_user_by_username(db, username)
    if user is None or not user.is_active:
        raise await fail(400, "invalid_grant", "user gone or disabled")

    login = None
    if app.acts_as_user:
        if auth_time is None or session_expires_at is None:
            raise await fail(400, "invalid_grant", "code without a session to cap a login token")
        assert jti is not None  # recorded with the code above, since the app acts as the user
        login = await _mint_login_token(db, app, user.username, jti, auth_time, session_expires_at)
        if login is None:
            raise await fail(400, "invalid_grant", "the consenting session has ended")

    app.last_used_at = now.replace(tzinfo=None)
    if count_client:
        await clear_failed_attempts(db, data.client_id, event_type=EventType.CONNECT_TOKEN_CLIENT)
    await db.commit()

    logger.info("Connected app %s: user %s signed in%s", app.id, user.id, " with a login token" if login else "")
    extra = {}
    if login is not None:
        access_token, expires_at = login
        extra = {
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": max(0, int((expires_at - now.replace(tzinfo=None)).total_seconds())),
            "expires_at": expires_at.replace(tzinfo=timezone.utc),
        }
    return ConnectTokenResponse(
        **extra,
        user=ConnectedUser(
            id=user.id,
            username=user.username,
            email=user.email,
            is_admin=user.is_admin,
            groups=sorted(g.name for g in user.groups),
            permissions=sorted(user.get_permissions()),
        ),
        issued_at=now,
    )
