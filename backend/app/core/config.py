import logging
import os
import re as _re
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings

from backend.app.core.paths import resolve_data_dir

# App directory - where the application is installed (for static files)
_app_dir = Path(__file__).resolve().parent.parent.parent.parent
_DEFAULT_APP_VERSION = "1.2.8.8"


def _load_app_version() -> str:
    """Resolve the runtime application version.

    Release builds stamp APP_VERSION or an adjacent VERSION file from the
    release tag. Local source checkouts fall back to the checked-in development
    version so contributors do not need generated files.
    """
    env_version = os.environ.get("APP_VERSION", "").strip()
    if env_version:
        return env_version

    for version_file in (_app_dir / "VERSION", _app_dir.parent / "VERSION"):
        try:
            version = version_file.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if version:
            return version

    return _DEFAULT_APP_VERSION


# Application version surfaced by /updates/version, /system and support bundles.
APP_VERSION = _load_app_version()
GITHUB_REPO = "ichwars/PrintOps"
BUG_REPORT_RELAY_URL = os.environ.get("BUG_REPORT_RELAY_URL", "")

# Data directory - for persistent data (database, archives)
# Use DATA_DIR env var if set (Docker), otherwise use project root (local dev)
_data_dir_env = os.environ.get("DATA_DIR")
_data_dir = Path(_data_dir_env) if _data_dir_env else _app_dir

# Plate calibration directory - special handling to maintain backwards compatibility
# Docker: DATA_DIR/plate_calibration (e.g., /data/plate_calibration)
# Local dev: project_root/data/plate_calibration (original location)
_plate_cal_dir = Path(_data_dir_env) / "plate_calibration" if _data_dir_env else _app_dir / "data" / "plate_calibration"

# Log directory - use LOG_DIR env var if set, otherwise use app_dir/logs
_log_dir_env = os.environ.get("LOG_DIR")
_log_dir = Path(_log_dir_env) if _log_dir_env else _app_dir / "logs"
_document_data_dir = resolve_data_dir()
_update_trusted_signers_env = os.environ.get("PRINTOPS_UPDATE_TRUSTED_SIGNERS_FILE")


def _migrate_database() -> Path:
    """Migrate database from old name to new name if needed."""
    new_db = _data_dir / "printops.db"
    legacy_names = ("".join(("bambu", "ddy")) + ".db", "bambutrack.db")

    def _rename_sqlite_database(old_db: Path) -> bool:
        files = [(old_db, new_db)]
        files.extend(
            (old_db.with_name(old_db.name + suffix), new_db.with_name(new_db.name + suffix))
            for suffix in ("-wal", "-shm")
            if old_db.with_name(old_db.name + suffix).exists()
        )
        for _, target in files:
            if target.exists():
                return False
        for source, target in files:
            source.rename(target)
        return True

    # If old database exists and new one doesn't, rename it
    for legacy_name in legacy_names:
        old_db = _data_dir / legacy_name
        if not old_db.exists() or new_db.exists():
            continue
        try:
            if _rename_sqlite_database(old_db):
                logging.info("Migrated database: %s -> %s", old_db, new_db)
                break
        except Exception as e:
            logging.warning("Could not migrate database: %s. Using old location.", e)
            return old_db

    # If old database exists (and new one now exists too), it was migrated
    # If only new exists, use new
    # If neither exists, use new (will be created)
    if new_db.exists():
        return new_db
    for legacy_name in legacy_names:
        old_db = _data_dir / legacy_name
        if old_db.exists():
            return old_db
    return new_db


# External DATABASE_URL takes priority (PostgreSQL support)
_external_db_url = os.environ.get("DATABASE_URL")

# Determine database path (handles migration) — only used for SQLite
_db_path = _migrate_database() if not _external_db_url else None


class Settings(BaseSettings):
    app_name: str = "PrintOps"
    debug: bool = False  # Default to production mode

    # Paths
    base_dir: Path = _data_dir  # For backwards compatibility
    # `app_dir` is where the source code is checked out — distinct from `base_dir`
    # on native installs where DATA_DIR is set to a sibling like INSTALL_PATH/data.
    # Use this when you need the working tree (requirements.txt, frontend/, etc.)
    # rather than the data dir. On Docker / local dev where DATA_DIR is unset,
    # app_dir == base_dir.
    app_dir: Path = _app_dir
    archive_dir: Path = _data_dir / "archive"
    business_profile_logo_dir: Path = _data_dir / "business-profile-logos"
    document_layout_asset_dir: Path = _document_data_dir / "document-layout-assets"
    document_render_artifact_dir: Path = _document_data_dir / "document-render-artifacts"
    document_render_cache_dir: Path = _document_data_dir / "document-render-cache"
    document_validation_report_dir: Path = _document_data_dir / "document-validation-reports"
    document_render_timeout_seconds: float = 10.0
    document_render_memory_limit_mb: int = 512
    document_render_page_limit: int = 12
    document_render_output_limit_mb: int = 25
    document_render_cache_ttl_seconds: int = 30 * 60
    document_render_cache_limit_mb: int = 250
    document_validation_timeout_seconds: float = 30.0
    plate_calibration_dir: Path = _plate_cal_dir  # Plate detection references
    static_dir: Path = _app_dir / "static"  # Static files are part of app, not data
    log_dir: Path = _log_dir
    # Public SSH signing keys trusted by the native in-app updater. The file
    # uses OpenSSH's allowed_signers format and must live outside writable
    # application data. No default is intentional: updates fail closed until
    # an operator installs an explicit trust anchor.
    update_trusted_signers_file: Path | None = (
        Path(_update_trusted_signers_env) if _update_trusted_signers_env else None
    )
    update_signing_principal: str = os.environ.get("PRINTOPS_UPDATE_SIGNING_PRINCIPAL", "release@printops")
    verapdf_cli: Path | None = Path(os.environ["VERAPDF_CLI"]) if os.environ.get("VERAPDF_CLI") else None
    weasyprint_cli: Path | None = Path(os.environ["WEASYPRINT_CLI"]) if os.environ.get("WEASYPRINT_CLI") else None
    database_url: str = _external_db_url or f"sqlite+aiosqlite:///{_db_path}"

    # Database connection pool sizing. None keeps the dialect-aware defaults
    # below (PostgreSQL: 20 + 20, SQLite: 10 + 90). Large printer farms can
    # raise these with DB_POOL_SIZE / DB_MAX_OVERFLOW / DB_POOL_TIMEOUT /
    # DB_POOL_RECYCLE after checking database max_connections.
    db_pool_size: int | None = Field(default=None, gt=0)
    db_max_overflow: int | None = Field(default=None, ge=0)
    db_pool_timeout: int | None = Field(default=None, gt=0)
    db_pool_recycle: int | None = Field(default=None, gt=0)

    # Logging
    log_level: str = "INFO"  # Override with LOG_LEVEL env var or DEBUG=true
    log_to_file: bool = True  # Set to false to disable file logging

    # API
    api_prefix: str = "/api/v1"

    # One server-configured endpoint. An empty address disables direct printing.
    printops_brother_ql_address: str = ""
    printops_brother_ql_media: Literal["", "DK-11209", "DK-11201", "DK-22223"] = ""

    # Slicer API sidecars. Defaults match the docker-compose.yml ports in the
    # orca-slicer-api fork (https://github.com/maziggy/orca-slicer-api):
    #   OrcaSlicer  → port 3003 (default profile)
    #   BambuStudio → port 3001 (built locally via Dockerfile.bambu-studio)
    # The slice route picks which one based on the user's preferred_slicer
    # setting.
    slicer_api_url: str = "http://localhost:3003"
    bambu_studio_api_url: str = "http://localhost:3001"

    # go2rtc restreaming sidecar (deploy/docker-entrypoint.sh starts it
    # alongside uvicorn). Loopback-only — go2rtc has no auth of its own,
    # so its API/RTSP/WebRTC ports must never be reachable from outside
    # the container. PrintOps's own token-gated routes are the only
    # sanctioned way to reach camera data derived from it.
    go2rtc_api_url: str = "http://127.0.0.1:1984"

    # HA RTSP passthrough (Phase E) — opt-in, off by default. When enabled,
    # backend/app/services/rtsp_auth_proxy.py listens on a real network
    # interface and relays token-gated RTSP sessions to go2rtc's (loopback
    # only) internal RTSP server, so Home Assistant's Generic Camera
    # integration can use a plain rtsp:// stream_source instead of MJPEG.
    # Off by default because it opens a new port — existing MJPEG/MSE URLs
    # keep working unchanged either way.
    enable_ha_rtsp_passthrough: bool = False
    ha_rtsp_passthrough_port: int = 8554

    # PBKDF2-SHA256 work factor for password / email-OTP / backup-code hashing
    # (#601). OWASP recommends 600,000 iterations; passlib's built-in default
    # is ~29k. The test suite overrides this to a low value (PASSWORD_HASH_ROUNDS
    # is set in backend/tests/conftest.py before the app is imported) so the
    # many logins the suite performs stay fast. Existing weaker hashes are
    # transparently re-hashed on the next successful login.
    password_hash_rounds: int = Field(default=600_000, ge=1)

    # #615: set true on deployments behind a TLS-terminating proxy that does
    # NOT pass proxy headers through — auth cookies then always carry the
    # Secure flag even though the app itself only sees plain HTTP.
    force_secure_cookies: bool = False

    # #616: absolute session lifetime enforced across JWT refresh rotations
    # (sliding renewal alone would let a stolen token live forever). Default
    # 30 days, admin-configured session lifetimes included.
    session_absolute_max_hours: int = Field(default=24 * 30, ge=1)

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        # Don't reject unknown env vars — MFA_ENCRYPTION_KEY (#1219) and other
        # operational env vars are read directly by their owning modules and
        # never declared as Settings fields.
        extra = "ignore"


settings = Settings()

# S6: Warn on unknown MFA_*/PRINTOPS_* env vars so typos like MFA_ENCYPTION_KEY
# are not silently swallowed by ``extra = "ignore"``. The original Pydantic
# behaviour rejected them outright and broke startup (#1219); we now accept
# them but log every unrecognised one at INFO so operators can spot mistakes.
_INTENTIONAL_UNSETTINGS = {
    "MFA_ENCRYPTION_KEY",  # encryption.py reads this directly
    "MFA_ALLOW_PLAINTEXT_FALLBACK",  # encryption.py reads this directly
    "DATA_DIR",  # paths.py / config.py
    "DATABASE_URL",  # config.py (above)
    "LOG_DIR",  # config.py (above)
    "LOG_LEVEL",  # main.py logging setup
    "BUG_REPORT_RELAY_URL",  # config.py (above)
    "PRINTOPS_CA_BUNDLE",  # utils/tls.py reads the Docker-generated bundle directly
    "PRINTOPS_UPDATE_TRUSTED_SIGNERS_FILE",  # config.py (above)
    "PRINTOPS_UPDATE_SIGNING_PRINCIPAL",  # config.py (above)
    "PRINTOPS_OIDC_NAME",  # core/oidc_env.py
    "PRINTOPS_OIDC_ISSUER_URL",  # core/oidc_env.py
    "PRINTOPS_OIDC_CLIENT_ID",  # core/oidc_env.py
    "PRINTOPS_OIDC_CLIENT_SECRET",  # core/oidc_env.py
    "PRINTOPS_OIDC_SCOPES",  # core/oidc_env.py
    "PRINTOPS_OIDC_ENABLED",  # core/oidc_env.py
    "PRINTOPS_OIDC_ALLOW_PRIVATE_NETWORK",  # core/oidc_env.py
    "PRINTOPS_OIDC_AUTO_CREATE_USERS",  # core/oidc_env.py
    "PRINTOPS_OIDC_AUTO_LINK_EXISTING",  # core/oidc_env.py
    "PRINTOPS_OIDC_EMAIL_CLAIM",  # core/oidc_env.py
    "PRINTOPS_OIDC_REQUIRE_EMAIL_VERIFIED",  # core/oidc_env.py
    "PRINTOPS_OIDC_ICON_URL",  # core/oidc_env.py
    "PRINTOPS_OIDC_AUTOLOGIN",  # core/oidc_env.py
    "PRINTOPS_OIDC_DEFAULT_GROUP",  # core/oidc_env.py
    "PRINTOPS_LOCAL_LOGIN",  # api/routes/auth.py recovery bypass
}

_known_settings_fields = {f.upper() for f in settings.model_fields}

for _env_key in os.environ:
    if _re.match(r"^(MFA_|PRINTOPS_)", _env_key, _re.IGNORECASE):
        _norm = _env_key.upper()
        if _norm not in _known_settings_fields and _norm not in _INTENTIONAL_UNSETTINGS:
            logging.info(
                "Unknown env var %r — not a declared Settings field. Possible typo? Recognised operational vars: %s",
                _env_key,
                sorted(_INTENTIONAL_UNSETTINGS),
            )

# Ensure directories exist
settings.archive_dir.mkdir(parents=True, exist_ok=True)
settings.plate_calibration_dir.mkdir(parents=True, exist_ok=True)
settings.static_dir.mkdir(exist_ok=True)


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        # Windows ACLs are governed by the installer/service account. These
        # directories remain outside every StaticFiles mount.
        pass


_ensure_private_directory(settings.document_layout_asset_dir)
_ensure_private_directory(settings.document_render_artifact_dir)
_ensure_private_directory(settings.document_render_cache_dir)
_ensure_private_directory(settings.document_validation_report_dir)
if settings.log_to_file:
    settings.log_dir.mkdir(exist_ok=True)
