import re
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, model_validator

from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.schemas.print_queue import UTCDatetime

# RFC 7636: 43-128 chars from the unreserved set. The challenge is the
# base64url SHA-256 of the verifier, so it is always exactly 43 chars.
_PKCE_VERIFIER_PATTERN = r"^[A-Za-z0-9\-._~]{43,128}$"
_PKCE_CHALLENGE_PATTERN = r"^[A-Za-z0-9\-_]{43}$"


def _validate_redirect_uri(value: str) -> str:
    """Accept only an absolute http(s) URL without a fragment.

    Plain http is allowed: connected apps typically run on the same LAN as
    Bambuddy, often without TLS. What matters is that codes can only ever be
    delivered to the one URL an admin registered, and that is enforced by an
    exact match at authorize and token time.
    """
    value = value.strip()
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("Callback URL must be an absolute http:// or https:// URL")
    if parts.fragment:
        raise ValueError("Callback URL must not contain a #fragment")
    if parts.username or parts.password:
        raise ValueError("Callback URL must not contain credentials")
    return value


# A native app's callback: a private-use scheme (RFC 8252 section 7.1), such as
# bambuddy://oauth or com.example.app:/callback. Matched on the whole string:
# a lowercase scheme, then printable ASCII without spaces, a backslash or a
# #fragment. Browsers drop tabs and newlines from a URL and fold the scheme's
# case, so "java\nscript:" or "JavaScript:" must not get past the denylist.
_NATIVE_REDIRECT_CHARS = re.compile(r"[\x21-\x7e]*")

# Schemes a browser handles itself instead of handing to an app. The consent
# page ends with window.location.replace(redirect_uri), so one of these would
# run script, load a page or open a file there.
_DENIED_NATIVE_SCHEMES = frozenset(
    {
        "about",
        "blob",
        "chrome",
        "chrome-extension",
        "content",
        "data",
        "file",
        "filesystem",
        "ftp",
        "http",
        "https",
        "intent",
        "jar",
        "javascript",
        "livescript",
        "mailto",
        "moz-extension",
        "ms-browser-extension",
        "resource",
        "safari-extension",
        "sms",
        "tel",
        "view-source",
        "vbscript",
        "ws",
        "wss",
    }
)


def _validate_native_redirect_uri(value: str) -> str:
    """Accept only a private-use scheme callback for a native app.

    Checked on the whole string, never by a URL parser: Python and browsers
    parse odd URLs differently, and what counts is what the browser does.
    """
    value = value.strip()
    if not _NATIVE_REDIRECT_CHARS.fullmatch(value) or "\\" in value or "#" in value:
        raise ValueError("Callback URL must be printable ASCII without spaces, backslashes or a #fragment")
    scheme, sep, rest = value.partition(":")
    if not sep or not rest or not re.fullmatch(r"[a-z][a-z0-9+.\-]*", scheme):
        raise ValueError("Callback URL must start with a lowercase scheme, such as bambuddy://oauth")
    if scheme in _DENIED_NATIVE_SCHEMES:
        raise ValueError(f"A native app's callback URL can't use the {scheme}: scheme")
    return value


def validate_redirect_uri_for(client_type: str, value: str) -> str:
    if client_type == "native":
        return _validate_native_redirect_uri(value)
    return _validate_redirect_uri(value)


ClientType = Literal["confidential", "native"]


class ConnectedAppCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    redirect_uri: str = Field(min_length=1, max_length=500)
    client_type: ClientType = "confidential"
    # Confidential apps only: also hand the app a login token for the user.
    can_act_as_user: bool = False

    @model_validator(mode="after")
    def _check_redirect(self) -> "ConnectedAppCreate":
        self.redirect_uri = validate_redirect_uri_for(self.client_type, self.redirect_uri)
        if self.client_type == "native" and self.can_act_as_user:
            raise ValueError("can_act_as_user is for confidential apps; native apps always act as the user")
        return self


class ConnectedAppUpdate(IgnoresNullForRequiredColumns):
    """The callback URL is checked by the route, against the app's type."""

    __orm_table__ = "connected_apps"
    name: str | None = Field(default=None, min_length=1, max_length=100)
    redirect_uri: str | None = Field(default=None, min_length=1, max_length=500)
    enabled: bool | None = None
    can_act_as_user: bool | None = None


class ConnectedAppResponse(BaseModel):
    id: int
    name: str
    client_id: str
    redirect_uri: str
    enabled: bool
    client_type: ClientType
    can_act_as_user: bool
    builtin: bool
    created_at: UTCDatetime
    last_used_at: UTCDatetime | None = None

    class Config:
        from_attributes = True


class ConnectedAppSecretResponse(ConnectedAppResponse):
    """Returned by create and rotate only: the one time the secret is shown.
    None for a native app, which has no secret."""

    client_secret: str | None


class ConnectedClientInfo(BaseModel):
    """What anyone may know about a native app, before signing in: whether to
    offer "Sign in in browser"."""

    client_id: str
    name: str
    enabled: bool


class ConnectAuthorizeInfo(BaseModel):
    app_name: str
    username: str
    already_granted: bool
    client_type: ClientType
    # The app gets a login token for the user, not only who they are.
    acts_as_user: bool


class ConnectedAppGrantResponse(BaseModel):
    """An app the signed-in user let in, as they see it in their account.

    ``granted_at`` is when they allowed a server app (a native app asks every
    time and has none). ``last_sign_in_at`` and ``signed_in_until`` describe
    the login tokens the app holds for them: the newest one's issue time and
    the latest expiry; both None when it holds none.
    """

    app_id: int
    app_name: str
    client_type: ClientType
    # The app gets a login token for the user, not only who they are.
    acts_as_user: bool
    enabled: bool
    granted_at: UTCDatetime | None = None
    last_sign_in_at: UTCDatetime | None = None
    signed_in_until: UTCDatetime | None = None


class ConnectAuthorizeRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=64)
    redirect_uri: str = Field(min_length=1, max_length=500)
    code_challenge: str = Field(pattern=_PKCE_CHALLENGE_PATTERN)
    code_challenge_method: Literal["S256"]


class ConnectAuthorizeResponse(BaseModel):
    code: str
    redirect_uri: str


class ConnectTokenRequest(BaseModel):
    grant_type: Literal["authorization_code"]
    code: str = Field(min_length=1, max_length=128)
    redirect_uri: str = Field(min_length=1, max_length=500)
    client_id: str = Field(min_length=1, max_length=64)
    # Required for a confidential app; a native app has none and must send none.
    client_secret: str | None = Field(default=None, min_length=1, max_length=128)
    code_verifier: str = Field(pattern=_PKCE_VERIFIER_PATTERN)


class ConnectedUser(BaseModel):
    id: int
    username: str
    email: str | None = None
    is_admin: bool
    groups: list[str]
    permissions: list[str]


class ConnectTokenResponse(BaseModel):
    """The access_token fields are present only for an app that acts as the
    user (a native app, or a confidential one allowed to); the route leaves
    them out otherwise, so such apps see exactly what they always did."""

    user: ConnectedUser
    issued_at: datetime
    access_token: str | None = None
    token_type: Literal["bearer"] | None = None
    expires_in: int | None = None
    expires_at: datetime | None = None
