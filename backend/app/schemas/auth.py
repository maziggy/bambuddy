import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.app.schemas.group import FilamentRuleSchema
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns


def _validate_password_complexity(v: str) -> str:
    """Enforce minimum password complexity (M-C).

    Requires at least one uppercase letter, one lowercase letter, one digit,
    and one special character in addition to the min_length=8 Field constraint.
    """
    if not re.search(r"[A-Z]", v):
        raise ValueError("Password must contain at least one uppercase letter")
    if not re.search(r"[a-z]", v):
        raise ValueError("Password must contain at least one lowercase letter")
    if not re.search(r"\d", v):
        raise ValueError("Password must contain at least one digit")
    if not re.search(r"[^A-Za-z0-9]", v):
        raise ValueError("Password must contain at least one special character")
    return v


class GroupBrief(BaseModel):
    """Brief group info for embedding in user responses."""

    id: int
    name: str

    class Config:
        from_attributes = True


class LoginRequest(BaseModel):
    username: str = Field(..., max_length=150)
    password: str = Field(..., max_length=256)


class LoginResponse(BaseModel):
    access_token: str | None = None
    token_type: str = "bearer"
    user: "UserResponse | None" = None
    # Set when 2FA is required; the frontend must call /auth/2fa/verify
    requires_2fa: bool = False
    pre_auth_token: str | None = None
    two_fa_methods: list[str] = []


class UserCreate(BaseModel):
    username: str = Field(..., max_length=150)
    password: str | None = Field(default=None, max_length=256)  # M-NEW-4: cap before pbkdf2
    email: str | None = Field(default=None, max_length=254)  # L-NEW-5: RFC 5321 max
    role: str = "user"
    group_ids: list[int] | None = None

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str | None) -> str | None:
        if v is not None:
            _validate_password_complexity(v)
        return v


class UserUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "users"
    username: str | None = Field(default=None, max_length=150)
    password: str | None = Field(default=None, max_length=256)  # M-NEW-4: cap before pbkdf2
    email: str | None = Field(default=None, max_length=254)  # L-NEW-5: RFC 5321 max
    role: str | None = None
    is_active: bool | None = None
    group_ids: list[int] | None = None

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str | None) -> str | None:
        if v is not None:
            _validate_password_complexity(v)
        return v


class FilamentPolicyBrief(BaseModel):
    """One restricted group's filament rules, as the print dialog applies them (#3522)."""

    group: str
    mode: Literal["allow", "block"]
    rules: list[FilamentRuleSchema] = []


class UserResponse(BaseModel):
    id: int
    username: str
    email: str | None = None
    role: str  # Deprecated, kept for backward compatibility
    is_active: bool
    is_admin: bool  # Computed from role and group membership
    auth_source: str = "local"  # "local" or "ldap"
    groups: list[GroupBrief] = []
    permissions: list[str] = []  # All permissions from groups
    # None: may print with every filament. Otherwise a filament is allowed when
    # any of these policies allows it (#3522); the server enforces the same.
    filament_policies: list[FilamentPolicyBrief] | None = None
    created_at: str

    class Config:
        from_attributes = True


class UserSlim(BaseModel):
    """Just enough to resolve a user id to a display name (#1894).

    Deliberately narrower than ``UserResponse``: no email, role, auth source,
    group membership or permission set. Adding a field here widens what every
    ``can_read_status`` API key can read about every account, so treat this
    shape as the contract rather than a starting point.
    """

    id: int
    username: str

    class Config:
        from_attributes = True


class LDAPSearchResultResponse(BaseModel):
    """One match from GET /auth/ldap/search — surfaced in the admin UI."""

    username: str
    email: str | None = None
    display_name: str | None = None
    dn: str
    already_provisioned: bool = False  # True if this username already exists as a BamBuddy user


class LDAPTestRequest(BaseModel):
    """The LDAP settings in the form, tested before they are saved.

    A field left out uses the saved value; an empty bind password keeps the
    saved one.
    """

    ldap_server_url: str | None = None
    ldap_bind_dn: str | None = None
    ldap_bind_password: str | None = None
    ldap_search_base: str | None = None
    ldap_user_filter: str | None = None
    ldap_security: str | None = None


class LDAPProvisionRequest(BaseModel):
    """Body for POST /auth/ldap/provision. Username is re-resolved via the
    service-account bind, so the request only carries the directory username
    the admin picked from the search results."""

    username: str = Field(..., max_length=150)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., max_length=256)  # M-NEW-3: cap before pbkdf2
    new_password: str = Field(..., min_length=8, max_length=256)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        return _validate_password_complexity(v)


class SetupRequest(BaseModel):
    auth_enabled: bool
    admin_username: str | None = Field(default=None, max_length=150)
    admin_password: str | None = Field(default=None, max_length=256)

    # Password complexity is NOT validated at the schema layer. When re-enabling auth
    # with an existing admin user (or when LDAP is the auth backend), the frontend
    # still sends whatever is in the password field but the route ignores it.
    # Enforcing complexity here would reject those legitimate flows. The route body
    # applies the check only when a brand-new local admin is actually being created.


class SetupResponse(BaseModel):
    auth_enabled: bool
    admin_created: bool | None = None


class ForgotPasswordRequest(BaseModel):
    email: str = Field(..., max_length=254)  # L-NEW-1: RFC 5321 max; caps memory/CPU before lookup


class ForgotPasswordConfirmRequest(BaseModel):
    token: str = Field(..., max_length=128)
    new_password: str = Field(..., min_length=8, max_length=256)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        return _validate_password_complexity(v)


class ForgotPasswordResponse(BaseModel):
    message: str


class ResetPasswordRequest(BaseModel):
    user_id: int


class ResetPasswordResponse(BaseModel):
    message: str


class SMTPSettings(BaseModel):
    smtp_host: str
    smtp_port: int
    smtp_username: str | None = None  # Optional when auth is disabled
    smtp_password: str | None = None  # Optional for read operations or when auth is disabled
    smtp_security: str = "starttls"  # 'starttls', 'ssl', 'none'
    smtp_auth_enabled: bool = True
    smtp_from_email: str
    smtp_from_name: str = "BamBuddy"
    # Deprecated field for backward compatibility
    smtp_use_tls: bool | None = None


class TestSMTPRequest(BaseModel):
    test_recipient: str
    # The settings in the form, tested before they are saved; left out, the
    # saved ones. An empty password keeps the saved one.
    smtp: SMTPSettings | None = None


class TestSMTPResponse(BaseModel):
    success: bool
    message: str


# ---------------------------------------------------------------------------
# 2FA / MFA schemas
# ---------------------------------------------------------------------------


class TwoFAStatusResponse(BaseModel):
    totp_enabled: bool
    email_otp_enabled: bool
    backup_codes_remaining: int


class TOTPSetupResponse(BaseModel):
    """Returned when a user initiates TOTP setup.  The frontend should display
    the QR code image (base64 PNG) and ask the user to scan it, then call
    /auth/2fa/totp/enable with a valid code to confirm."""

    secret: str  # base32 secret (shown as fallback text)
    qr_code_b64: str  # base64-encoded PNG of the QR code
    issuer: str


class TOTPSetupRequest(BaseModel):
    """Optional body for POST /auth/2fa/totp/setup.

    Only required when re-initialising setup while an active TOTP record exists.
    Provide the current TOTP code (from the existing authenticator app) to
    confirm intent — mirrors the verification requirement in disable_totp.
    """

    code: str | None = Field(default=None, max_length=8)  # L-NEW-2: bound before pyotp


class TOTPEnableRequest(BaseModel):
    code: str  # 6-digit TOTP code from the authenticator app

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit() or len(v) != 6:
            raise ValueError("TOTP code must be exactly 6 digits")
        return v


class TOTPEnableResponse(BaseModel):
    message: str
    backup_codes: list[str]  # plain-text codes shown once; user must save them


class TOTPDisableRequest(BaseModel):
    """Requires a valid TOTP code OR a backup code to disable TOTP."""

    code: str = Field(..., max_length=128)


class BackupCodesResponse(BaseModel):
    backup_codes: list[str]
    message: str


class TwoFAVerifyRequest(BaseModel):
    pre_auth_token: str = Field(..., max_length=128)
    # TOTP/email codes are 6 digits; backup codes are 8 uppercase alphanumeric chars.
    # max_length=8 prevents excessively long inputs from reaching pbkdf2/pyotp.
    code: str = Field(..., min_length=6, max_length=8)
    method: Literal["totp", "email", "backup"] = "totp"

    @field_validator("code")
    @classmethod
    def validate_code_format(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^[A-Za-z0-9]{6,8}$", v):
            raise ValueError("Code must be 6–8 alphanumeric characters")
        return v.upper()  # normalise backup codes to uppercase


class TwoFAVerifyResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: "UserResponse"


class EmailOTPSendRequest(BaseModel):
    pre_auth_token: str = Field(..., max_length=128)


class EmailOTPEnableConfirmRequest(BaseModel):
    """Body for the second step of email OTP enable: verify the proof-of-possession code."""

    setup_token: str = Field(..., max_length=128)
    # L-NEW-3: email OTP setup codes are always exactly 6 digits; reject anything else.
    code: str = Field(..., min_length=6, max_length=6)

    @field_validator("code")
    @classmethod
    def validate_code_digits(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit() or len(v) != 6:
            raise ValueError("Email OTP setup code must be exactly 6 digits")
        return v


class EmailOTPDisableRequest(BaseModel):
    """Requires the account password to disable email OTP."""

    password: str = Field(..., max_length=256)


class AdminDisable2FARequest(BaseModel):
    """Admin must supply their own password as re-auth before disabling 2FA for another user.

    OIDC/LDAP-only admins (no local password_hash) are exempt from this check.
    """

    admin_password: str | None = Field(default=None, max_length=256)


# ---------------------------------------------------------------------------
# OIDC schemas
# ---------------------------------------------------------------------------


AUTO_LINK_REQUIREMENTS_ERROR = (
    "auto_link_existing_accounts requires require_email_verified=True when email_claim='email'"
)


def _validate_email_claim_name(v: str) -> str:
    # Accepts only alphanumeric/underscore/hyphen claim names starting with a letter —
    # prevents log injection and limits the attack surface of operator-supplied claim names.
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_\-]{0,63}", v):
        raise ValueError("Invalid claim name")
    return v


def _validate_group_claim_name(v: str) -> str:
    """#3107 — like _validate_email_claim_name, but also allows one slash.

    Auth0 (and Auth0-compatible providers) only expose custom claims under a
    non-reserved namespace, e.g. ``https://example.com/roles`` or ``app/roles``,
    so the email-claim charset would refuse every valid Auth0 group claim.
    The slash is structurally safe here: the value never reaches a URL, a
    path or SQL — it is only a JWT claim lookup key inside ``claims.get`` —
    so the wider charset does not widen any injection surface. The 64-char
    cap and the "starts with a letter" rule are kept. The full-URL form of
    an Auth0 namespace exceeds 64 chars, but that is Auth0's documented
    short-namespace territory; the limit matches email_claim and keeps the
    column bound meaningful.
    """
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_\-/]{0,63}", v):
        raise ValueError("Invalid claim name")
    return v


def _validate_group_mapping(v: dict[str, str]) -> dict[str, str]:
    """#3107 — normalise and bound an IdP-group -> Bambuddy-group mapping.

    Values must reference Bambuddy group names; existence is checked against
    the database in the route handlers (same split as default_group_id), since
    the schema layer has no session. Keys are left as-is apart from stripping:
    IdP group values are opaque strings (DNs, UUIDs, names) and must match the
    claim byte-for-byte, so any normalisation beyond whitespace would silently
    break the lookup.

    Keys colliding case-insensitively are rejected: the sync matches the IdP
    side case-insensitively, so {"Admins": "Administrators", "admins":
    "Viewers"} would silently collapse to whichever entry the dict happens to
    keep last — a member of "Admins" could end up in Viewers. Rejecting the
    pair at save time (here, so the env path gets the same answer) turns an
    undiagnosable runtime behaviour into a form error. Two keys differing only
    by case and mapping to the SAME group are pointless but harmless, and are
    rejected too for the same reason: they read as a mistake.
    """
    if not isinstance(v, dict):
        raise ValueError("group_mapping must be a JSON object")
    if len(v) > 100:
        raise ValueError("group_mapping must have at most 100 entries")
    cleaned: dict[str, str] = {}
    seen_ci: dict[str, str] = {}
    for key, value in v.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("group_mapping keys must be non-empty strings")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("group_mapping values must be non-empty group names")
        k = key.strip()
        ci = k.lower()
        if ci in seen_ci:
            raise ValueError(
                f"group_mapping has two IdP groups differing only by case: "
                f"'{seen_ci[ci]}' and '{k}' — the sync matches case-insensitively, "
                f"so both cannot be honored"
            )
        seen_ci[ci] = k
        cleaned[k] = value.strip()
    return cleaned


def _validate_icon_url(v: str | None) -> str | None:
    """Reject non-HTTPS icon URLs and SSRF-unsafe hosts.

    Delegates to the runtime SSRF guard ``assert_safe_public_https_url``
    so the Pydantic layer enforces the same allowlist as the fetcher —
    no policy drift between schema validation and SSRF check. Without
    this delegation the validator covered only ``is_private | is_loopback
    | is_link_local`` while the runtime additionally rejected numeric-
    encoded IPs, cloud-metadata endpoints, multicast, unspecified, and
    IPv4-mapped IPv6.

    Lazy-imported because ``_oidc_helpers`` lives under ``api/routes/``
    and schemas avoid top-level imports from that layer (matches the
    existing pattern in ``_validate_issuer_url`` which lazy-imports
    ``ipaddress``).
    """
    if v is None:
        return v
    if not v.startswith("https://"):
        # Surface the same wording the runtime guard would use, but pre-
        # checked here so the user-facing error doesn't depend on the
        # runtime call path.
        raise ValueError("icon_url must start with https://")
    from backend.app.api.routes._oidc_helpers import assert_safe_public_https_url

    try:
        assert_safe_public_https_url(v)
    except ValueError as exc:
        raise ValueError(f"icon_url: {exc}") from exc
    return v


def _validate_issuer_url(v: str | None) -> str | None:
    """Reject non-HTTPS issuer URLs and SSRF-unsafe hosts.

    An OIDC provider must be reachable over TLS on the public internet, so
    this uses the public-internet policy: private, loopback and link-local
    addresses are all rejected.

    Delegates to the runtime guard ``assert_safe_public_https_url`` for the
    same reason ``_validate_icon_url`` does — no policy drift between the
    schema layer and the fetcher. The hand-rolled version this replaced
    checked only ``is_private | is_loopback | is_link_local``, which left
    numeric-encoded IPs (``https://2130706433/``), IPv4-mapped IPv6
    (``https://[::ffff:127.0.0.1]/``), multicast and unspecified addresses
    able to express a target the policy meant to forbid. The guard's
    docstring already claimed the two were consistent; now they are.

    Lazy-imported because ``_oidc_helpers`` lives under ``api/routes/`` and
    schemas avoid top-level imports from that layer.
    """
    if v is None:
        return v
    if not v.startswith("https://"):
        raise ValueError("issuer_url must start with https://")
    from backend.app.api.routes._oidc_helpers import assert_safe_public_https_url

    try:
        assert_safe_public_https_url(v)
    except ValueError as exc:
        # The guard's messages say "icon URL" — rewrite for this field so the
        # user sees the setting they actually submitted.
        detail = str(exc).replace("icon URL", "issuer_url")
        raise ValueError(detail) from exc
    return v


def _validate_scopes(v: str | None) -> str | None:
    """Nit5: Require that the 'openid' scope is present.

    The OpenID Connect spec mandates the 'openid' scope; without it the
    response is plain OAuth2, not OIDC, and claims like sub/email are not
    guaranteed.
    """
    if v is None:
        return v
    scope_list = v.split()
    if "openid" not in scope_list:
        raise ValueError("scopes must include 'openid'")
    return v


class OIDCProviderCreate(BaseModel):
    name: str = Field(..., max_length=100)  # L-NEW-4
    issuer_url: str
    client_id: str = Field(..., max_length=256)  # L-NEW-4
    client_secret: str = Field(..., max_length=512)  # L-NEW-4: Fernet input bounded
    scopes: str = Field(default="openid email profile", max_length=256)  # L-NEW-4
    is_enabled: bool = True
    auto_create_users: bool = False
    auto_link_existing_accounts: bool = False  # M-2: conservative default, opt-in only
    email_claim: str = Field(default="email", max_length=64)
    require_email_verified: bool = True
    # #3107 — group sync config. group_mapping empty (default) = no sync.
    group_claim: str = Field(default="groups", max_length=64)
    group_mapping: dict[str, str] = Field(default_factory=dict)
    icon_url: str | None = None
    default_group_id: int | None = None
    is_autologin: bool = False  # #1589 — at most one provider may carry this
    autologin_remember: bool = False  # #4082

    @field_validator("issuer_url")
    @classmethod
    def validate_issuer_url(cls, v: str) -> str:
        result = _validate_issuer_url(v)
        if result is None:
            raise ValueError("issuer_url is required")
        return result

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, v: str) -> str:
        result = _validate_scopes(v)
        if result is None:
            raise ValueError("scopes is required")
        return result

    @field_validator("email_claim")
    @classmethod
    def validate_email_claim(cls, v: str) -> str:
        return _validate_email_claim_name(v)

    @field_validator("group_claim")
    @classmethod
    def validate_group_claim(cls, v: str) -> str:
        # Namespaced claims allowed here (Auth0 et al) — see _validate_group_claim_name.
        return _validate_group_claim_name(v)

    @field_validator("group_mapping")
    @classmethod
    def validate_group_mapping(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_group_mapping(v)

    @field_validator("icon_url")
    @classmethod
    def validate_icon_url(cls, v: str | None) -> str | None:
        return _validate_icon_url(v)

    # SEC-1: auto_link with email_claim='email' requires require_email_verified=True.
    # Fall B (require_email_verified=False + email_claim='email') accepts absent email_verified → account-takeover risk.
    # Fall C (custom claim != 'email') is safe: no email_verified gate on that path regardless of require_email_verified.
    @model_validator(mode="after")
    def check_auto_link_requires_verified(self) -> "OIDCProviderCreate":
        if self.auto_link_existing_accounts and self.email_claim == "email" and not self.require_email_verified:
            raise ValueError(AUTO_LINK_REQUIREMENTS_ERROR)
        return self


class OIDCProviderUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "oidc_providers"
    name: str | None = Field(default=None, max_length=100)
    issuer_url: str | None = None

    @field_validator("issuer_url")
    @classmethod
    def validate_issuer_url(cls, v: str | None) -> str | None:
        return _validate_issuer_url(v)

    client_id: str | None = Field(default=None, max_length=256)
    client_secret: str | None = Field(default=None, max_length=512)
    scopes: str | None = Field(default=None, max_length=256)
    is_enabled: bool | None = None
    auto_create_users: bool | None = None
    auto_link_existing_accounts: bool | None = None
    email_claim: str | None = Field(default=None, max_length=64)
    require_email_verified: bool | None = None
    # #3107 — group sync config. None = leave unchanged, same as every other
    # optional field here; an explicit {} clears the mapping and disables sync.
    group_claim: str | None = Field(default=None, max_length=64)
    group_mapping: dict[str, str] | None = None
    icon_url: str | None = None
    default_group_id: int | None = None
    is_autologin: bool | None = None  # #1589
    autologin_remember: bool | None = None  # #4082

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, v: str | None) -> str | None:
        return _validate_scopes(v)

    @field_validator("email_claim")
    @classmethod
    def validate_email_claim(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_email_claim_name(v)

    @field_validator("group_claim")
    @classmethod
    def validate_group_claim(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_group_claim_name(v)

    @field_validator("group_mapping")
    @classmethod
    def validate_group_mapping(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return None
        return _validate_group_mapping(v)

    @field_validator("icon_url")
    @classmethod
    def validate_icon_url(cls, v: str | None) -> str | None:
        return _validate_icon_url(v)

    # SEC-1 (schema-level): blocks only when auto_link=True + email_claim='email' + require_email_verified=False
    # arrive in the same request. email_claim=None means the request leaves it unchanged (still 'email' by default),
    # so that is also treated as 'email'. Partial updates spanning two requests are caught by the
    # Combined-State-Guard in the route handler after the setattr loop.
    @model_validator(mode="after")
    def check_auto_link_requires_verified(self) -> "OIDCProviderUpdate":
        if (
            self.auto_link_existing_accounts is True
            and self.require_email_verified is False
            and (self.email_claim is None or self.email_claim == "email")
        ):
            raise ValueError(AUTO_LINK_REQUIREMENTS_ERROR)
        return self


class OIDCProviderResponse(BaseModel):
    id: int
    name: str
    issuer_url: str
    client_id: str
    scopes: str
    is_enabled: bool
    auto_create_users: bool
    auto_link_existing_accounts: bool = False
    email_claim: str = "email"
    require_email_verified: bool = True
    # #3107 — group sync config, echoed back so the settings UI can render it.
    group_claim: str = "groups"
    group_mapping: dict[str, str] = {}
    icon_url: str | None = None
    default_group_id: int | None = None
    is_autologin: bool = False  # #1589
    autologin_remember: bool = False  # #4082
    # #2593 — the UI renders this provider read-only; without the flag it would
    # offer editable fields whose writes the API then refuses with 409.
    is_env_managed: bool = False
    # Set explicitly in the route handler from `icon_content_type is not None`
    # rather than `@computed_field` (project policy) or `icon_data is not None`
    # (would trigger an async lazy-load on the deferred BLOB column).
    # Required (no default) so Pydantic fails loudly if any code path skips
    # `_build_provider_response` and tries `model_validate(provider)` directly.
    has_icon: bool

    class Config:
        from_attributes = True


class OIDCProviderPublicResponse(BaseModel):
    """#3107 — what the unauthenticated login page is allowed to see.

    GET /oidc/providers is public so the login page can render the SSO
    buttons, and it needs exactly four fields: id + name for the button,
    has_icon for the avatar, is_autologin for the redirect-on-mount (#1589).
    The full OIDCProviderResponse carries group_claim / group_mapping —
    which IdP group name maps to which Bambuddy group, including
    Administrators — and leaking that to anonymous visitors would tell
    anyone who can reach the login page exactly which IdP group to aim for.
    """

    id: int
    name: str
    has_icon: bool
    is_autologin: bool = False

    class Config:
        from_attributes = True


class OIDCAuthorizeResponse(BaseModel):
    auth_url: str


class OIDCExchangeRequest(BaseModel):
    oidc_token: str = Field(..., max_length=128)


class OIDCLinkResponse(BaseModel):
    id: int
    provider_id: int
    provider_name: str
    provider_email: str | None = None
    created_at: str


class EncryptionRowCounts(BaseModel):
    oidc_providers: int
    user_totp: int


class EncryptionStatusResponse(BaseModel):
    key_configured: bool
    key_source: Literal["env", "file", "generated", "none"]
    legacy_plaintext_rows: EncryptionRowCounts
    encrypted_rows: EncryptionRowCounts
    # B4: filled by the endpoint after a sample-decrypt of one encrypted row,
    # so a wrong-key state (where key_configured=True but rows decrypt to junk)
    # is detected, not just the no-key case.
    decryption_broken: bool = False
    # B2: number of rows skipped during the last legacy re-encryption migration.
    # Filled from backend.app.core.database.get_migration_error_count().
    migration_error_count: int = 0
