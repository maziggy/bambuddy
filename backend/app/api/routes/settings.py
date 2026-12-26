import json
import logging
import os
from contextlib import AsyncExitStack
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import get_args

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from backend.app.core.auth import (
    OwnershipAccess,
    RequireAdminIfAuthEnabled,
    RequirePermissionIfAuthEnabled,
    allowed_printer_ids_for_user,
    caller_is_api_key,
    is_auth_enabled,
    require_energy_cost_update,
    require_permission_with_key,
    resolve_optional_api_key,
)
from backend.app.core.config import settings as app_settings
from backend.app.core.database import DB_SESSION, H3C_QUEUE_TRAY_MIGRATION_KEY
from backend.app.core.group_permission_backfills import GROUP_PERMISSION_BACKFILL_KEYS
from backend.app.core.permissions import Permission
from backend.app.core.printer_associations import OBICO_PRINTERS_KEY, VIRTUAL_PRINTER_MIGRATION_KEY
from backend.app.core.setup_credential import require_completed_setup_for_restore
from backend.app.core.user_printer_scope import (
    USER_PRINTER_SCOPE_MIGRATION_KEY,
    prepare_printer_scope_write,
    validate_printer_grants,
)
from backend.app.models.api_key import APIKey
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.app.schemas.settings import ADMIN_ONLY_SETTING_KEYS, AppSettings, AppSettingsUpdate
from backend.app.services import portable_sqlite_schema
from backend.app.services.brother_ql import configured_printer
from backend.app.services.secret_fields import (
    SECRET_PLACEHOLDER,
    SETTINGS_CREDENTIAL_FIELDS,
    SETTINGS_SECRETS,
    SecretConfigError,
    decrypt_setting_value,
    encrypt_setting_value,
    lock_settings_credentials,
    merge_secret_update,
    same_value,
    secret_is_set,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])

DEFAULT_SETTINGS = AppSettings()

# Derive storage parsing and null refusals from our own response schema. This
# also covers domain fields (including Decimal stock defaults) and preserves
# nullable choices such as default_printer_id.
_SETTING_SCALAR_TYPES = (bool, int, float, Decimal)
_TYPED_SETTING_ADAPTERS = {
    key: TypeAdapter(field.rebuild_annotation(), config=ConfigDict(allow_inf_nan=False))
    for key, field in AppSettings.model_fields.items()
    if field.annotation in _SETTING_SCALAR_TYPES
    or any(annotation in _SETTING_SCALAR_TYPES for annotation in get_args(field.annotation))
}
_NULLABLE_TYPED_SETTING_KEYS = frozenset(
    key for key in _TYPED_SETTING_ADAPTERS if type(None) in get_args(AppSettings.model_fields[key].annotation)
)
_NON_NULL_TYPED_SETTING_KEYS = _TYPED_SETTING_ADAPTERS.keys() - _NULLABLE_TYPED_SETTING_KEYS


# The portable export builds its statements in a service, so the type mapping and
# the DDL builders are unit-testable without the FastAPI app (#628). The name is
# kept here because existing tests import it from this module.
_sqlalchemy_type_to_sqlite_type = portable_sqlite_schema.sqlite_type_for


async def get_setting(db: AsyncSession, key: str) -> str | None:
    """Get a single setting value by key.

    Secret setting keys (see ``ENCRYPTED_SETTING_KEYS``) are decrypted —
    legacy plaintext rows pass through unchanged.
    """
    result = await db.execute(select(Settings).where(Settings.key == key))
    setting = result.scalar_one_or_none()
    if setting is None:
        return None
    return decrypt_setting_value(key, setting.value)


async def get_external_login_url(db: AsyncSession) -> str:
    """Get the external URL for the login page.

    Uses external_url from settings if available, otherwise falls back to APP_URL env var.

    Args:
        db: Database session

    Returns:
        Full URL to the login page
    """
    import os

    external_url = await get_setting(db, "external_url")
    if external_url:
        external_url = external_url.rstrip("/")
    else:
        external_url = os.environ.get("APP_URL", "http://localhost:5173")
    return external_url + "/login"


async def set_setting(db: AsyncSession, key: str, value: str) -> None:
    """Set a single setting value. Secret keys are encrypted at rest."""
    from backend.app.core.db_dialect import upsert_setting

    await upsert_setting(db, Settings, key, encrypt_setting_value(key, value))


async def _build_settings_response(
    db: AsyncSession,
    is_api_key: bool = False,
    *,
    validate_stored_values: bool = False,
    fields: tuple[str, ...] | None = None,
) -> AppSettings:
    """Build settings for a caller or compare typed database values during an edit."""
    settings_dict = DEFAULT_SETTINGS.model_dump()

    query = select(Settings)
    if fields is not None:
        query = query.where(Settings.key.in_(fields))
    result = await db.execute(query)
    for setting in result.scalars().all():
        if setting.key not in settings_dict:
            continue
        if setting.key in _TYPED_SETTING_ADAPTERS:
            if setting.key in _NULLABLE_TYPED_SETTING_KEYS and setting.value in ("", "None", None):
                settings_dict[setting.key] = None
                continue
            try:
                settings_dict[setting.key] = _TYPED_SETTING_ADAPTERS[setting.key].validate_python(setting.value)
            except (TypeError, ValueError, ValidationError):
                logger.warning("Setting %s has an invalid stored value; using its default", setting.key)
        elif setting.key == "open_in_slicer":
            # None means "inherit from preferred_slicer" (#1329). The PUT path
            # serializes None as the literal string "None"; strip it back so
            # the frontend sees a true null and falls back as intended.
            settings_dict[setting.key] = setting.value if setting.value and setting.value != "None" else None
        else:
            settings_dict[setting.key] = decrypt_setting_value(setting.key, setting.value)

    if validate_stored_values or fields is not None:
        return AppSettings(**settings_dict)

    settings_dict.update(await get_homeassistant_settings(db))
    for field in SETTINGS_SECRETS:
        if is_api_key or field == "ldap_bind_password":
            settings_dict[field] = ""
        elif secret_is_set(settings_dict.get(field)):
            settings_dict[field] = SECRET_PLACEHOLDER
    return AppSettings(**settings_dict)


@router.get("", response_model=AppSettings)
@router.get("/", response_model=AppSettings)
async def get_settings(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
    _is_api_key: bool = Depends(caller_is_api_key),
):
    """Get all application settings."""
    return await _build_settings_response(db, is_api_key=_is_api_key)


def _serialize_setting(value: object) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


class PrinterBetaUpdate(BaseModel):
    enabled: bool


async def _set_printer_beta(
    db: AsyncSession, admin: User | None, provider: str, data: PrinterBetaUpdate
) -> PrinterBetaUpdate:
    from backend.app.services.printer_providers.beta import BETA_SETTING_KEYS
    from backend.app.services.printer_providers.monitor import printer_preview_monitor

    if admin is None or not admin.is_admin:
        raise HTTPException(403, detail={"code": "preview_disabled"})
    async with printer_preview_monitor.activation_lock:
        await set_setting(db, BETA_SETTING_KEYS[provider], _serialize_setting(data.enabled))
        await db.commit()
        if not data.enabled:
            await printer_preview_monitor.disable(provider)
    return data


@router.put("/moonraker-beta", response_model=PrinterBetaUpdate)
async def set_moonraker_beta(
    data: PrinterBetaUpdate,
    admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
    db: AsyncSession = DB_SESSION,
) -> PrinterBetaUpdate:
    return await _set_printer_beta(db, admin, "moonraker", data)


@router.put("/prusalink-beta", response_model=PrinterBetaUpdate)
async def set_prusalink_beta(
    data: PrinterBetaUpdate,
    admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
    db: AsyncSession = DB_SESSION,
) -> PrinterBetaUpdate:
    return await _set_printer_beta(db, admin, "prusalink", data)


@router.put("/octoprint-beta", response_model=PrinterBetaUpdate)
async def set_octoprint_beta(
    data: PrinterBetaUpdate,
    admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
    db: AsyncSession = DB_SESSION,
) -> PrinterBetaUpdate:
    return await _set_printer_beta(db, admin, "octoprint", data)


@router.put("/", response_model=AppSettings)
async def update_settings(
    settings_update: AppSettingsUpdate,
    db: AsyncSession = DB_SESSION,
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Update application settings."""
    update_data = settings_update.model_dump(exclude_unset=True)

    # Refuse the whole request before any writes or integration side effects.
    # Missing fields remain untouched; only explicitly supplied nulls are invalid.
    null_keys = sorted(
        key for key, value in update_data.items() if value is None and key in _NON_NULL_TYPED_SETTING_KEYS
    )
    if null_keys:
        raise HTTPException(422, detail=f"These settings cannot be null: {', '.join(null_keys)}")

    validate_obico_printers = bool(update_data.get(OBICO_PRINTERS_KEY))
    if validate_obico_printers:
        await prepare_printer_scope_write(db)
    if update_data.keys() & SETTINGS_CREDENTIAL_FIELDS:
        await lock_settings_credentials(db)

    protected_keys = update_data.keys() & ADMIN_ONLY_SETTING_KEYS
    if protected_keys and current_user is not None and not current_user.is_admin:
        rows = await db.execute(select(Settings.key, Settings.value).where(Settings.key.in_(protected_keys)))
        stored = dict(rows.all())
        changed = sorted(
            key
            for key in protected_keys
            if _serialize_setting(update_data[key])
            != stored.get(key, _serialize_setting(getattr(DEFAULT_SETTINGS, key)))
        )
        if changed:
            raise HTTPException(403, f"Only an administrator can change these settings: {', '.join(changed)}")
        for key in protected_keys:
            del update_data[key]

    if update_data.keys() & SETTINGS_CREDENTIAL_FIELDS:
        stored_values = (await _build_settings_response(db, validate_stored_values=True)).model_dump()
        ha_url_env = os.environ.get("HA_URL")
        if ha_url_env and update_data.get("ha_url") == ha_url_env:
            del update_data["ha_url"]
        if os.environ.get("HA_TOKEN"):
            if (
                not ha_url_env
                and "ha_url" in update_data
                and not same_value(update_data["ha_url"], stored_values["ha_url"])
            ):
                raise HTTPException(400, "Set HA_URL in the environment when changing the URL for HA_TOKEN")
            if update_data.get("ha_token") == SECRET_PLACEHOLDER:
                del update_data["ha_token"]
        try:
            update_data = merge_secret_update(stored_values, update_data, SETTINGS_SECRETS)
        except SecretConfigError as exc:
            raise HTTPException(400, str(exc)) from None

    caller_id = current_user.id if current_user else None
    if validate_obico_printers:
        await validate_printer_grants(db, json.loads(update_data[OBICO_PRINTERS_KEY]))

    # Safety refusals on disabling local login (#1589). Two failure modes
    # would otherwise lock everyone out of the install:
    #   1. No enabled OIDC provider exists — nobody could authenticate.
    #   2. The caller has no UserOIDCLink — they would lock themselves out
    #      even if other admins are linked.
    # Either case returns HTTP 400 instead of silently saving. The
    # ``PRINTOPS_LOCAL_LOGIN=true`` env-var bypass on /auth/login is a
    # separate recovery path; the refusals here protect the *default*
    # configuration where the env var is absent.
    if update_data.get("local_login_enabled") is False:
        from backend.app.models.oidc_provider import OIDCProvider, UserOIDCLink

        enabled_count = await db.scalar(select(func.count(OIDCProvider.id)).where(OIDCProvider.is_enabled.is_(True)))
        if not enabled_count:
            raise HTTPException(
                status_code=400,
                detail="Cannot disable local login: no OIDC provider is enabled.",
            )
        if caller_id is not None:
            caller_links = await db.scalar(select(func.count(UserOIDCLink.id)).where(UserOIDCLink.user_id == caller_id))
            if not caller_links:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot disable local login: your account has no OIDC link, so you would lock yourself out.",
                )

    # Check if any MQTT settings are being updated
    mqtt_keys = {
        "mqtt_enabled",
        "mqtt_broker",
        "mqtt_port",
        "mqtt_username",
        "mqtt_password",
        "mqtt_topic_prefix",
        "mqtt_use_tls",
        "ha_discovery_enabled",
        "ha_discovery_prefix",
    }
    mqtt_updated = bool(mqtt_keys & set(update_data.keys()))

    # HA discovery prefix must differ from the relay topic prefix and must not
    # contain MQTT wildcards (checked here so the settings save fails loudly).
    if update_data.keys() & {"ha_discovery_enabled", "ha_discovery_prefix", "mqtt_topic_prefix"}:
        from backend.app.services.mqtt_discovery import validate_discovery_prefix

        new_prefix = update_data.get("ha_discovery_prefix")
        if new_prefix is None:
            new_prefix = await get_setting(db, "ha_discovery_prefix")
            if new_prefix is None:
                new_prefix = "homeassistant"
        new_topic = update_data.get("mqtt_topic_prefix")
        if new_topic is None:
            new_topic = await get_setting(db, "mqtt_topic_prefix") or "printops"
        discovery_on = update_data.get("ha_discovery_enabled")
        if discovery_on is None:
            discovery_on = (await get_setting(db, "ha_discovery_enabled") or "false") == "true"
        if discovery_on:
            prefix_error = validate_discovery_prefix(str(new_prefix), str(new_topic))
            if prefix_error:
                raise HTTPException(status_code=400, detail=prefix_error)

    for key, value in update_data.items():
        await set_setting(db, key, "" if key in SETTINGS_SECRETS and value is None else _serialize_setting(value))

    await db.commit()
    # Expire all objects to ensure fresh reads after commit
    db.expire_all()

    if "require_plate_clear" in update_data:
        from backend.app.services.wled import wled_manager

        wled_manager.require_plate_clear = bool(update_data["require_plate_clear"])

    # Reconfigure MQTT relay if any MQTT settings changed
    if mqtt_updated:
        try:
            from backend.app.services.mqtt_relay import mqtt_relay

            rows = await db.execute(select(Settings.key, Settings.value).where(Settings.key.in_(mqtt_keys)))
            mqtt = {key: decrypt_setting_value(key, value) for key, value in rows.tuples().all()}
            mqtt_settings = {
                "mqtt_enabled": mqtt.get("mqtt_enabled") == "true",
                "mqtt_broker": mqtt.get("mqtt_broker") or "",
                "mqtt_port": int(mqtt.get("mqtt_port") or "1883"),
                "mqtt_username": mqtt.get("mqtt_username") or "",
                "mqtt_password": mqtt.get("mqtt_password") or "",
                "mqtt_topic_prefix": mqtt.get("mqtt_topic_prefix") or "printops",
                "mqtt_use_tls": mqtt.get("mqtt_use_tls") == "true",
                "ha_discovery_enabled": mqtt.get("ha_discovery_enabled") == "true",
                "ha_discovery_prefix": mqtt.get("ha_discovery_prefix") or "homeassistant",
                "external_url": await get_setting(db, "external_url"),
            }
            await mqtt_relay.configure(mqtt_settings)
        except Exception:
            logger.warning("Could not reconfigure the MQTT relay after saving settings")

    from backend.app.services.camera_light import CAMERA_LIGHT_SETTINGS, invalidate_settings

    if update_data.keys() & set(CAMERA_LIGHT_SETTINGS):
        invalidate_settings()

    # Return the same write-only credential representation as the read endpoint.
    return await _build_settings_response(db, is_api_key=False)


@router.patch("/", response_model=AppSettings)
@router.patch("", response_model=AppSettings)
async def patch_settings(
    settings_update: AppSettingsUpdate,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Partially update application settings (same as PUT, for REST compatibility)."""
    return await update_settings(settings_update, db, _)


class ElectricityPriceUpdate(BaseModel):
    """Payload for ``POST /settings/electricity-price`` (#1356).

    Mirrors the field name documented in ``wiki/features/energy.md`` so the
    Home Assistant ``rest_command`` example needs only a URL change, not a
    payload change. Plain non-negative float; tariffs can go as low as 0.0 in
    some markets (e.g. free hours).
    """

    energy_cost_per_kwh: float = Field(ge=0)


@router.post("/electricity-price", response_model=AppSettings)
async def update_electricity_price(
    payload: ElectricityPriceUpdate,
    db: AsyncSession = DB_SESSION,
    _: User | None = Depends(require_energy_cost_update()),
    _is_api_key: bool = Depends(caller_is_api_key),
):
    """Update the per-kWh electricity cost used by the energy-tracking pipeline.

    This is the only settings field writable via API key, gated by the
    ``can_update_energy_cost`` toggle on the key. JWT users still need the
    standard ``SETTINGS_UPDATE`` permission. See #1356 for the rationale —
    the general ``PATCH /settings`` route remains denied for API keys because
    it can rewrite SMTP/LDAP/MQTT credentials, which is a much wider surface
    than the documented dynamic-tariff use case requires.
    """
    await set_setting(db, "energy_cost_per_kwh", str(payload.energy_cost_per_kwh))
    await db.commit()
    db.expire_all()
    return await _build_settings_response(db, is_api_key=_is_api_key)


@router.post("/reset", response_model=AppSettings)
async def reset_settings(
    db: AsyncSession = DB_SESSION,
    _admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Reset all settings to defaults."""
    # Reset public settings while preserving one-time authorization history.
    preserved = (
        USER_PRINTER_SCOPE_MIGRATION_KEY,
        VIRTUAL_PRINTER_MIGRATION_KEY,
        H3C_QUEUE_TRAY_MIGRATION_KEY,
        *GROUP_PERMISSION_BACKFILL_KEYS,
    )
    result = await db.execute(select(Settings).where(Settings.key.not_in(preserved)))
    for setting in result.scalars().all():
        await db.delete(setting)

    await db.commit()

    from backend.app.services.camera_light import invalidate_settings
    from backend.app.services.wled import wled_manager

    wled_manager.require_plate_clear = DEFAULT_SETTINGS.require_plate_clear
    invalidate_settings()
    return DEFAULT_SETTINGS


@router.get("/default-sidebar-order")
async def get_default_sidebar_order(
    db: AsyncSession = DB_SESSION,
):
    """Get the admin-set default sidebar order.

    Intentionally unauthenticated: non-admin users need to read this value to apply
    the default sidebar order, but may lack SETTINGS_READ permission.
    The value is non-sensitive (sidebar item IDs only).
    """
    value = await get_setting(db, "default_sidebar_order")
    return {"default_sidebar_order": value or ""}


# Fields exposed via /ui-preferences without SETTINGS_READ. Each entry MUST be
# non-sensitive (no credentials, no PII, no secret tokens) — granting SETTINGS_READ
# also grants visibility of SMTP/LDAP/MQTT passwords and similar, so the goal of
# this endpoint is exactly to NOT require that permission for UI rendering hints.
# When adding a field here, confirm it doesn't carry anything sensitive.
_UI_PREFERENCE_FIELDS: tuple[str, ...] = (
    "require_plate_clear",
    "check_printer_firmware",
    "show_developer_lan_warning",
    "show_sponsor_prompts",
    "camera_view_mode",
    "time_format",
    "date_format",
    "drying_presets",
    "ams_humidity_thresholds",
    "ams_humidity_good",
    "ams_humidity_fair",
    "ams_temp_good",
    "ams_temp_fair",
    "bed_cooled_threshold",
    # Temperature / fan-speed presets for the printer-card popovers. Numbers
    # only; no PII / credentials.
    "nozzle_temp_presets",
    "bed_temp_presets",
    "chamber_temp_presets",
    "fan_speed_presets",
)


@router.get("/ui-preferences")
async def get_ui_preferences(db: AsyncSession = DB_SESSION):
    """Get the curated subset of settings that any page needs to render correctly.

    Intentionally not gated on SETTINGS_READ — every authenticated user (and
    every page that loads for them) needs these fields, but granting SETTINGS_READ
    would also grant visibility of secrets (SMTP/LDAP/MQTT credentials, etc.).
    Same pattern as /default-sidebar-order (#1293).

    Reuses _build_settings_response so the typed values match what /settings
    returns for fields with the same name — bool/int/float/str types stay in
    sync without a separate type-coercion path.
    """
    preferences = await _build_settings_response(db, fields=_UI_PREFERENCE_FIELDS)
    return preferences.model_dump(include=set(_UI_PREFERENCE_FIELDS))


_UI_FLAG_FIELDS: tuple[str, ...] = (
    "currency",
    "check_updates",
    "user_notifications_enabled",
    "queue_shortest_first",
    "use_slicer_api",
    "open_in_slicer",
    "preferred_slicer",
    "disable_filament_warnings",
    "prefer_lowest_filament",
    "per_printer_mapping_expanded",
    "default_filament_cost",
    "default_printer_id",
    "default_bed_levelling",
    "default_flow_cali",
    "default_vibration_cali",
    "default_layer_inspect",
    "default_timelapse",
    "default_nozzle_offset_cali",
    "stagger_group_size",
    "stagger_interval_minutes",
    "library_disk_warning_gb",
    "low_stock_threshold",
    "pipeline_max_copies",
    "language",
    "dark_style",
    "dark_background",
    "dark_accent",
    "light_style",
    "light_background",
    "light_accent",
    "spoolman_enabled",
    "forecast_global_lead_time_days",
    "time_format",
    "date_format",
    "ams_humidity_good",
    "ams_humidity_fair",
    "ams_temp_good",
    "ams_temp_fair",
)


@router.get("/ui-flags")
async def get_ui_flags(
    db: AsyncSession = DB_SESSION,
    user: User | None = RequirePermissionIfAuthEnabled(),
    api_key: APIKey | None = Depends(resolve_optional_api_key),
):
    """Return configuration needed by signed-in UI pages."""
    from backend.app.core.row_visibility import resolve_row_visibility

    values = await _build_settings_response(db, fields=_UI_FLAG_FIELDS)
    result = values.model_dump(include=set(_UI_FLAG_FIELDS))
    if values.default_printer_id is not None:
        visibility = await resolve_row_visibility(db, user, api_key)
        if not visibility.allows_printer(values.default_printer_id):
            result["default_printer_id"] = None
    result["has_gcode_snippets"] = (
        await db.scalar(
            select(Settings.key).where(
                Settings.key == "gcode_snippets",
                func.trim(Settings.value).not_in(("", "{}", "[]", "null")),
            )
        )
        is not None
    )
    printer = configured_printer()
    result["brother_ql"] = (
        printer.ui_options()
        if printer and user is not None and allowed_printer_ids_for_user(user) is None and await is_auth_enabled(db)
        else None
    )
    return result


@router.get("/check-ffmpeg")
async def check_ffmpeg(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
):
    """Check if ffmpeg is installed and available.

    Gated on ``SETTINGS_READ`` (audit finding I4 — the binary path was
    leaking the host filesystem layout to unauthenticated callers).
    ``require_permission_if_auth_enabled`` returns ``None`` only when
    auth is disabled (in which case there's no privacy boundary to
    enforce); otherwise it raises 401/403 before we get here.
    """
    from backend.app.services.camera import get_ffmpeg_path

    ffmpeg_path = get_ffmpeg_path()
    return {
        "installed": ffmpeg_path is not None,
        "path": ffmpeg_path,
    }


@router.get("/spoolman")
async def get_spoolman_settings(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
):
    """Get Spoolman integration settings."""
    spoolman_enabled = await get_setting(db, "spoolman_enabled") or "false"
    spoolman_url = await get_setting(db, "spoolman_url") or ""
    spoolman_sync_mode = await get_setting(db, "spoolman_sync_mode") or "auto"
    spoolman_disable_weight_sync = await get_setting(db, "spoolman_disable_weight_sync") or "false"
    spoolman_report_partial_usage = await get_setting(db, "spoolman_report_partial_usage") or "true"
    auto_add_unknown_rfid = await get_setting(db, "auto_add_unknown_rfid") or "true"

    return {
        "spoolman_enabled": spoolman_enabled,
        "spoolman_url": spoolman_url,
        "spoolman_sync_mode": spoolman_sync_mode,
        "spoolman_disable_weight_sync": spoolman_disable_weight_sync,
        "spoolman_report_partial_usage": spoolman_report_partial_usage,
        "auto_add_unknown_rfid": auto_add_unknown_rfid,
    }


@router.put("/spoolman")
async def update_spoolman_settings(
    settings: dict,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Update Spoolman integration settings."""
    if "spoolman_enabled" in settings:
        old_val = await get_setting(db, "spoolman_enabled") or "false"
        new_val = settings["spoolman_enabled"]
        await set_setting(db, "spoolman_enabled", new_val)

        if old_val.lower() != new_val.lower():
            logger.info(
                "Inventory mode switched to %s; kept both assignment ledgers",
                "Spoolman" if new_val.lower() == "true" else "built-in",
            )
    if "spoolman_url" in settings:
        await set_setting(db, "spoolman_url", settings["spoolman_url"])
    if "spoolman_sync_mode" in settings:
        await set_setting(db, "spoolman_sync_mode", settings["spoolman_sync_mode"])
    if "spoolman_disable_weight_sync" in settings:
        await set_setting(db, "spoolman_disable_weight_sync", settings["spoolman_disable_weight_sync"])
    if "spoolman_report_partial_usage" in settings:
        await set_setting(db, "spoolman_report_partial_usage", settings["spoolman_report_partial_usage"])
    if "auto_add_unknown_rfid" in settings:
        await set_setting(db, "auto_add_unknown_rfid", settings["auto_add_unknown_rfid"])

    spoolman_changed = "spoolman_enabled" in settings or "spoolman_url" in settings

    await db.commit()
    db.expire_all()

    if spoolman_changed:
        from backend.app.services.location_service import maybe_sync_spoolman_locations

        if await maybe_sync_spoolman_locations(db):
            await db.commit()

    # Return updated settings
    return await get_spoolman_settings(db)


async def get_homeassistant_settings(db: AsyncSession) -> dict:
    """
    Get Home Assistant integration settings.
    Environment variables (HA_URL, HA_TOKEN) take precedence over database settings.
    """
    ha_url_env = os.environ.get("HA_URL")
    ha_token_env = os.environ.get("HA_TOKEN")
    keys = ("ha_url", "ha_token", "ha_enabled")
    rows = await db.execute(select(Settings.key, Settings.value).where(Settings.key.in_(keys)))
    stored = {key: decrypt_setting_value(key, value) for key, value in rows.all()}
    ha_url = ha_url_env or stored.get("ha_url") or ""
    ha_token = ha_token_env or stored.get("ha_token") or ""
    ha_enabled_db = stored.get("ha_enabled") or "false"

    # Track which settings come from environment
    ha_url_from_env = bool(ha_url_env)
    ha_token_from_env = bool(ha_token_env)
    ha_env_managed = ha_url_from_env and ha_token_from_env

    # Auto-enable when both env vars are set, otherwise use database value
    if ha_url_env and ha_token_env:
        ha_enabled = True
    else:
        ha_enabled = ha_enabled_db.lower() == "true"

    return {
        "ha_enabled": ha_enabled,
        "ha_url": ha_url,
        "ha_token": ha_token,
        "ha_url_from_env": ha_url_from_env,
        "ha_token_from_env": ha_token_from_env,
        "ha_env_managed": ha_env_managed,
    }


async def create_backup_zip(output_path: Path | None = None) -> tuple[Path, str]:
    """Create a complete backup ZIP (database + all data directories).

    If output_path is given, the ZIP is written there.
    Otherwise a temporary file is created (caller must clean up).
    Returns (zip_path, filename).
    """
    import aiosqlite
    from sqlalchemy import Numeric, type_coerce
    from sqlalchemy.types import NullType

    from backend.app.core.database import Base, engine
    from backend.app.core.db_dialect import is_sqlite
    from backend.app.core.paths import resolve_data_dir
    from backend.app.services.full_backup_files import (
        backup_directories,
        full_backup_operation,
        temporary_backup_directory,
        write_backup_zip,
    )

    filename = f"printops-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"

    async with full_backup_operation(), temporary_backup_directory() as temp_path:
        if is_sqlite():
            # Snapshot through the active connection so SQLite includes the WAL.
            async with engine.connect() as connection, aiosqlite.connect(temp_path / "printops.db") as destination:
                source_connection = (await connection.get_raw_connection()).driver_connection
                if not isinstance(source_connection, aiosqlite.Connection):
                    raise RuntimeError("SQLite backup requires an active aiosqlite connection")
                await source_connection.backup(destination)
        else:
            # Export to a portable SQLite file that both database backends can restore.
            backup_db_path = temp_path / "printops.db"
            async with aiosqlite.connect(backup_db_path) as dst:
                metadata = Base.metadata

                # Create the tables the way the application declares them, so a
                # restore keeps NOT NULL, defaults, uniques, foreign keys and
                # indexes instead of only names and types (#628).
                for statement in portable_sqlite_schema.schema_statements(metadata):
                    await dst.execute(statement)

                def serialize_value(value, scale):
                    if isinstance(value, (list, dict)):
                        return json.dumps(value)
                    if isinstance(value, Decimal):
                        numeric = float(value)
                        if (
                            not value.is_finite()
                            or Decimal(str(numeric)) != value
                            or (scale is not None and Decimal(format(numeric, f".{scale}f")) != value)
                        ):
                            raise ValueError("A decimal value cannot be preserved in this portable SQLite backup")
                        return numeric
                    if isinstance(value, datetime):
                        if value.tzinfo is not None:
                            value = value.astimezone(timezone.utc).replace(tzinfo=None)
                        return value.isoformat(sep=" ", timespec="microseconds")
                    if isinstance(value, date):
                        return value.isoformat()
                    return value

                # Keep one consistent PostgreSQL snapshot and bound memory by batch size.
                async with engine.connect() as conn:
                    await conn.execution_options(isolation_level="REPEATABLE READ")
                    async with conn.begin():
                        for table in metadata.tables.values():
                            columns = ", ".join(column.name for column in table.columns)
                            placeholders = ", ".join("?" for _ in table.columns)
                            # Identifiers come from ORM metadata; executemany binds every value.
                            insert_sql = f"INSERT INTO {table.name} ({columns}) VALUES ({placeholders})"  # nosec B608  # noqa: S608
                            # Preserve persisted values from TypeDecorator columns such as scaled warehouse quantities.
                            stored_values = select(*(type_coerce(column, NullType()) for column in table.columns))
                            scales = [
                                column.type.scale if isinstance(column.type, Numeric) else None
                                for column in table.columns
                            ]
                            async with conn.stream(stored_values) as result:
                                async for rows in result.partitions(512):
                                    await dst.executemany(
                                        insert_sql,
                                        [
                                            tuple(
                                                serialize_value(value, scale)
                                                for value, scale in zip(row, scales, strict=True)
                                            )
                                            for row in rows
                                        ],
                                    )

                await dst.commit()
                logger.info("PostgreSQL backup exported to portable SQLite format")

        zip_file = await run_in_threadpool(
            write_backup_zip, temp_path, resolve_data_dir(), backup_directories(), output_path, filename
        )

    return zip_file, filename


@router.get("/backup")
async def create_backup(
    db: AsyncSession = DB_SESSION,
    _admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_BACKUP),
):
    """Create a complete backup (database + all files) as a ZIP download."""
    from starlette.background import BackgroundTask

    try:
        zip_file, filename = await create_backup_zip()
        return FileResponse(
            path=zip_file,
            filename=filename,
            media_type="application/zip",
            background=BackgroundTask(lambda: zip_file.unlink(missing_ok=True)),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Backup failed: %s", e, exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"success": False, "message": "Backup failed. Check server logs for details."},
        )


async def _import_sqlite_to_postgres(sqlite_path: Path, postgres_url: str):
    """Import data from a SQLite database file into the current PostgreSQL database.

    Used for cross-database restore (SQLite backup → PostgreSQL).
    Reads all tables from the SQLite file and bulk-inserts into Postgres.
    """
    import aiosqlite
    from sqlalchemy import DateTime, MetaData, Numeric, text
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.schema import AddConstraint, ColumnDefault, DefaultClause

    from backend.app.core.database import Base, _create_engine
    from backend.app.core.identity_sequence_migration import IDENTITY_TABLES, raise_postgres_identity_sequences
    from backend.app.core.print_log_legacy_migration import backfill_legacy_print_log
    from backend.app.models.project import normalize_project_priority, normalize_project_status
    from backend.app.services.full_backup_files import validate_sqlite_restore_contexts

    project_fields = {
        "priority": normalize_project_priority,
        "status": normalize_project_status,
    }

    # Create a temporary engine for the import (current engine was disposed)
    pg_engine = _create_engine(postgres_url)
    src = None

    try:
        await run_in_threadpool(validate_sqlite_restore_contexts, sqlite_path)
        src = await aiosqlite.connect(sqlite_path)
        src.row_factory = aiosqlite.Row

        # Skip SQLite-internal and FTS tables.
        tables = await src.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'archive_fts%'"
        )
        src_tables = {row["name"] for row in tables}
        log_columns = await src.execute_fetchall("PRAGMA table_info(print_log_entries)")
        legacy_print_log = bool(log_columns) and all(row["name"] != "archive_id" for row in log_columns)
        source_floors = {}
        if await src.execute_fetchall("SELECT 1 FROM sqlite_schema WHERE name = 'sqlite_sequence'"):
            sequences = await src.execute_fetchall("SELECT name, seq FROM sqlite_sequence")
            source_floors = {row["name"]: row["seq"] for row in sequences}

        # Get Postgres tables from our ORM models
        metadata = MetaData(naming_convention=Base.metadata.naming_convention)
        for table in Base.metadata.tables.values():
            table.to_metadata(metadata)
        pg_tables = set(metadata.tables.keys())

        # Only import tables that exist in both source and destination
        tables_to_import = src_tables & pg_tables
        sorted_tables = sorted(tables_to_import)

        # Omit all FK edges while building the replacement schema. SQLAlchemy
        # also keeps each edge on the table and its column, and would otherwise
        # emit cycle-breaking ALTER TABLE statements before the data import.
        saved_fks = []
        for table in metadata.tables.values():
            auto_column = table.autoincrement_column
            for column in table.primary_key.columns:
                if column is not auto_column and column.autoincrement == "auto":
                    column.autoincrement = False
            for constraint in table.foreign_key_constraints:
                saved_fks.append(constraint)
                table.constraints.remove(constraint)
                for edge in constraint.elements:
                    table.foreign_keys.discard(edge)
                    edge.parent.foreign_keys.discard(edge)

        async with pg_engine.begin() as conn:
            # Cap how long DROP TABLE will wait for AccessExclusiveLock so
            # any residual concurrent writer (per-printer MQTT clients
            # writing reactively, an AMS history recorder firing on its
            # hourly cadence) surfaces a fast `lock_timeout` error instead
            # of blocking the restore for 30 s or producing a deadlock.
            # SET LOCAL scopes to this transaction only; outside this
            # restore path the global default (no timeout) applies.
            await conn.execute(text("SET LOCAL lock_timeout = '10s'"))

            # Drop every existing table in the public schema with CASCADE
            # rather than `metadata.drop_all`. Two reasons:
            #   1. The user's live DB may carry orphan tables from removed
            #      features (e.g. the legacy `spoolman_slot_assignments`,
            #      `spoolman_k_profile`) that hold FK constraints back to
            #      ORM tables. `drop_all` doesn't know they exist and emits
            #      `DROP TABLE printers` without CASCADE — Postgres refuses
            #      and the whole restore aborts (#XXXX).
            #   2. Even within the metadata, `drop_all` is FK-ordered and
            #      breaks if a future schema rename leaves old constraints
            #      around. CASCADE is the right tool for a destructive
            #      restore: the user is intentionally wiping state.
            await conn.execute(
                text(
                    "DO $$ DECLARE r RECORD; BEGIN "
                    "FOR r IN (SELECT tablename FROM pg_tables WHERE schemaname = 'public') LOOP "
                    "EXECUTE 'DROP TABLE IF EXISTS public.' || quote_ident(r.tablename) || ' CASCADE'; "
                    "END LOOP; END $$;"
                )
            )
            await conn.run_sync(metadata.create_all)

            # Load and validate within the same transaction as the schema swap.
            for table_name in sorted_tables:
                pg_table = metadata.tables[table_name]
                # Use the canonical ORM identifier after intersecting the table names above.
                async with src.execute(f"SELECT * FROM {pg_table.name}") as cursor:  # noqa: S608  # nosec B608
                    # Filter to columns that exist in the Postgres table
                    src_columns = [column[0] for column in cursor.description]
                    pg_columns = pg_table.columns.keys()
                    restored_columns = [c for c in src_columns if c in pg_columns]
                    value_fixes = project_fields if table_name == "projects" else {}
                    columns = list(dict.fromkeys([*restored_columns, *value_fixes]))

                    if not columns:
                        continue

                    # Identify columns that need type conversion (SQLite stores booleans
                    # as int and datetimes as str — asyncpg requires native Python types)
                    from datetime import datetime as dt

                    bool_columns = set()
                    datetime_columns = set()
                    zoned_datetime_columns = set()
                    date_columns = set()
                    decimal_columns = set()
                    not_null_defaults = {}  # col_name -> default value for NOT NULL columns
                    if pg_table is not None:
                        for col in pg_table.columns:
                            if col.name not in columns:
                                continue
                            col_type = str(col.type)
                            if col_type == "BOOLEAN":
                                bool_columns.add(col.name)
                            elif col_type == "DATE":
                                date_columns.add(col.name)
                            elif isinstance(col.type, Numeric) and col.type.asdecimal:
                                decimal_columns.add(col.name)
                            elif col_type in ("DATETIME", "TIMESTAMP WITHOUT TIME ZONE", "TIMESTAMP WITH TIME ZONE"):
                                datetime_columns.add(col.name)
                                if isinstance(col.type, DateTime) and col.type.timezone:
                                    zoned_datetime_columns.add(col.name)
                            # Track NOT NULL columns with defaults — older backups may have NULL
                            # for columns added after the backup was created
                            if not col.nullable:
                                if isinstance(col.default, ColumnDefault):
                                    default = col.default.arg
                                    if callable(default):
                                        default = default(None)
                                    not_null_defaults[col.name] = default
                                elif isinstance(col.server_default, DefaultClause):
                                    # server_default=func.now() → use current timestamp
                                    if col.name in datetime_columns:
                                        not_null_defaults[col.name] = "__now__"
                                    else:
                                        # Try to extract literal server default
                                        not_null_defaults[col.name] = str(col.server_default.arg)

                    col_list = ", ".join(columns)
                    param_list = ", ".join(
                        f"CAST(CAST(:{c} AS TEXT) AS TIMESTAMPTZ)" if c in zoned_datetime_columns else f":{c}"
                        for c in columns
                    )
                    # ON CONFLICT DO NOTHING handles duplicate rows from SQLite (which doesn't enforce unique constraints)
                    # Only ORM columns and fixed project fields enter the statement; row values are bound.
                    insert_sql = text(
                        f"INSERT INTO {pg_table.name} ({col_list}) VALUES ({param_list}) ON CONFLICT DO NOTHING"  # nosec B608
                    )  # noqa: S608

                    now = dt.now(timezone.utc).replace(tzinfo=None)

                    def _convert_row(
                        row,
                        cols=restored_columns,
                        bools=bool_columns,
                        dts=datetime_columns,
                        zoned_dts=zoned_datetime_columns,
                        dates=date_columns,
                        decimals=decimal_columns,
                        nn_defaults=not_null_defaults,
                        _now=now,
                        fixes=value_fixes,
                    ):
                        result = {}
                        for c in cols:
                            val = row[c]
                            if val is None and c in nn_defaults:
                                val = _now if nn_defaults[c] == "__now__" else nn_defaults[c]
                            if val is not None:
                                if c in bools:
                                    val = bool(val)
                                elif c in dates and isinstance(val, str):
                                    val = date.fromisoformat(val)
                                elif c in decimals:
                                    val = Decimal(str(val))
                                elif c in zoned_dts:
                                    timestamp = dt.fromisoformat(val) if isinstance(val, str) else val
                                    if timestamp.tzinfo is None:
                                        timestamp = timestamp.replace(tzinfo=timezone.utc)
                                    # A text bind preserves the offset despite the engine's general datetime hook.
                                    val = timestamp.isoformat()
                                elif c in dts and isinstance(val, str):
                                    try:
                                        val = dt.fromisoformat(val)
                                    except ValueError:
                                        pass
                            result[c] = val
                        for c, normalize in fixes.items():
                            result[c] = normalize(result.get(c))
                        return result

                    row_count = 0
                    while rows := await cursor.fetchmany(512):
                        batch = [_convert_row(row) for row in rows]
                        await conn.execute(insert_sql, batch)
                        row_count += len(batch)
                    if row_count:
                        logger.info("Imported %d rows into %s", row_count, table_name)

            if legacy_print_log:
                await backfill_legacy_print_log(conn)

            # Reset sequences to max(id) + 1 for each table with an id column
            await raise_postgres_identity_sequences(conn, Base.metadata, source_floors)
            for table_name in sorted_tables:
                if table_name in IDENTITY_TABLES:
                    continue
                try:
                    async with conn.begin_nested():
                        result = await conn.execute(text(f"SELECT MAX(id) FROM {table_name}"))  # noqa: S608  # nosec B608
                        max_id = result.scalar()
                        if max_id is not None:
                            seq_name = f"{table_name}_id_seq"
                            await conn.execute(text(f"SELECT setval('{seq_name}', {max_id})"))  # noqa: S608
                except Exception:
                    pass  # Table may not have an id column or sequence

            unvalidated_fks = []
            for constraint in saved_fks:
                try:
                    async with conn.begin_nested():
                        await conn.execute(AddConstraint(constraint))
                except IntegrityError as error:
                    if getattr(error.orig, "sqlstate", None) != "23503":
                        raise
                    # Preserve legacy orphaned rows while still enforcing the
                    # original FK for every new write.
                    constraint.dialect_options["postgresql"]["not_valid"] = True
                    await conn.execute(AddConstraint(constraint))
                    unvalidated_fks.append(f"{constraint.table.name}.{constraint.name}")
            if unvalidated_fks:
                logger.warning("Restored FKs with legacy orphaned rows: %s", ", ".join(unvalidated_fks))

        logger.info("Cross-database import complete: %d tables imported", len(tables_to_import))

    finally:
        try:
            if src is not None:
                await src.close()
        except Exception:
            logger.exception("Could not close the portable SQLite database after import")
        finally:
            try:
                await pg_engine.dispose()
            except Exception:
                logger.exception("Could not dispose the PostgreSQL restore engine")


@router.post("/restore")
async def restore_backup(
    file: UploadFile = File(...),
    db: AsyncSession = DB_SESSION,
    _admin: User | None = RequireAdminIfAuthEnabled(),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_RESTORE),
):
    """Replace the database and data directories from a full backup. Restart after restoring."""
    from backend.app.services.full_backup_files import finish_restore_on_cancel, full_backup_operation

    if _admin is None:
        await require_completed_setup_for_restore(db)

    async with full_backup_operation():
        return await finish_restore_on_cancel(_restore_full_backup(file))


async def _restore_full_backup(file: UploadFile):
    from backend.app.api.routes.cloud import forget_all_cloud_presets
    from backend.app.core import database
    from backend.app.core.auth_sessions import handle_restored_sessions
    from backend.app.core.database import close_all_connections, init_db, reinitialize_database
    from backend.app.core.db_dialect import is_sqlite
    from backend.app.core.restore_api_guard import pause_api_requests
    from backend.app.services.full_backup_files import (
        backup_directories,
        copy_sqlite,
        extract_backup_zip,
        replace_restore_key,
        restore_directories,
        temporary_backup_directory,
    )
    from backend.app.services.printer_providers.beta import BETA_SETTING_KEYS
    from backend.app.services.printer_providers.monitor import printer_preview_monitor
    from backend.app.services.virtual_printer import virtual_printer_manager

    base_dir = app_settings.base_dir

    async with temporary_backup_directory() as temp_path, AsyncExitStack() as restore_scope:
        if not file.filename or not file.filename.endswith(".zip"):
            raise HTTPException(400, "Invalid backup file: must be a .zip file")

        await run_in_threadpool(extract_backup_zip, file.file, temp_path)

        # 2. Validate backup
        backup_db = temp_path / "printops.db"
        if not backup_db.exists():
            raise HTTPException(400, "Invalid backup: missing printops.db")

        # Validate immutable external document evidence before replacing live
        # data. Broken artifacts remain restorable for audit/recovery purposes,
        # but are explicitly downgraded in the restored database and reported.
        from backend.app.core.paths import resolve_data_dir
        from backend.app.services.local_backup import (
            restore_document_evidence_files,
            verify_restored_document_artifacts,
        )

        await restore_scope.enter_async_context(pause_api_requests())
        async with printer_preview_monitor.activation_lock:
            await printer_preview_monitor.close()
        document_manifest_present = (temp_path / "document-evidence" / "document-layout-manifest.json").is_file()
        document_integrity_issues = await run_in_threadpool(
            verify_restored_document_artifacts,
            temp_path,
            backup_db,
            destination_root=resolve_data_dir(),
        )

        previous_key: bytes | None = None
        installed_key: Path | None = None
        database_restored = False
        try:
            import asyncio

            if virtual_printer_manager.is_enabled:
                logger.info("Stopping virtual printers before restore")
                await virtual_printer_manager.stop_all()

            # 3b. Pause timer-based background services BEFORE the DB swap.
            # close_all_connections() below only disposes the engine's pool,
            # not the asyncio tasks that opened sessions from it. The print
            # scheduler (30 s cadence), smart-plug snapshot loop (30 s), and
            # notification digest loop all
            # wake up and call async_session(), which lazily re-creates a
            # pool connection holding RowExclusiveLock on print_queue /
            # smart_plug_energy_snapshots / etc. The DROP TABLE CASCADE
            # pass in the PostgreSQL restore path needs AccessExclusiveLock
            # on every public table, producing an AB/BA deadlock and a
            # full restore rollback. Successful restore already requires a
            # container restart, so we don't restart the services here.
            try:
                from backend.app.services.notification_service import notification_service
                from backend.app.services.print_scheduler import scheduler as print_scheduler
                from backend.app.services.smart_plug_manager import smart_plug_manager

                logger.info("Pausing background services for restore...")
                from backend.app.services.provider_print_reconciliation import provider_reconciliation

                await provider_reconciliation.stop()
                print_scheduler.stop()
                smart_plug_manager.stop_scheduler()
                await notification_service.stop_background()
                # In-flight loop iterations need a moment to commit + release
                # their DB sessions before we dispose() the engine pool.
                await asyncio.sleep(1.0)
            except Exception as e:
                logger.warning("Could not cleanly pause background services: %s", e)

            # 4. Close current database connections
            logger.info("Closing database connections...")
            await close_all_connections()

            # B1: Restore the MFA encryption key file BEFORE the database swap.
            # If the key write fails (OSError, RO disk, full disk, EACCES) we
            # can still abort while the live DB is intact. Doing this AFTER the
            # DB swap would leave the database with rows encrypted under the
            # backup's key but the running install holding only the old key —
            # every encrypted secret becomes unrecoverable.
            mfa_key_src = temp_path / ".mfa_encryption_key"
            if mfa_key_src.exists() and mfa_key_src.is_file():
                dst_key = resolve_data_dir() / ".mfa_encryption_key"
                try:
                    if dst_key.is_file():
                        previous_key = await run_in_threadpool(dst_key.read_bytes)
                    backup_key = await run_in_threadpool(mfa_key_src.read_bytes)
                    await run_in_threadpool(replace_restore_key, dst_key, backup_key)
                    installed_key = dst_key
                    # S9: warn if the FS doesn't enforce 0o600
                    actual_mode = dst_key.stat().st_mode & 0o777
                    if actual_mode != 0o600:
                        logger.warning(
                            "Restored MFA key file %s: filesystem did not enforce 0o600 "
                            "(actual: 0o%o). Key may be world-readable on Windows / SMB / FUSE.",
                            dst_key,
                            actual_mode,
                        )
                    logger.info("Restored .mfa_encryption_key from backup")
                except OSError as e:
                    logger.error(
                        "Could not write restored MFA key file to %s: %s — "
                        "aborting BEFORE database swap (DB unchanged).",
                        dst_key,
                        e,
                        exc_info=True,
                    )
                    raise HTTPException(
                        status_code=500,
                        detail=("Restore aborted: MFA key write failed. Database is unchanged. Check server logs."),
                    ) from e

            # 5. Replace database
            logger.info("Restoring database from backup...")
            if is_sqlite():
                db_path = Path(app_settings.database_url.replace("sqlite+aiosqlite:///", ""))
                # Replace live data through SQLite, including existing WAL frames.
                await run_in_threadpool(copy_sqlite, backup_db, db_path)
            else:
                # Import SQLite backup into PostgreSQL
                logger.info("Importing SQLite backup into PostgreSQL...")
                await _import_sqlite_to_postgres(backup_db, app_settings.database_url)
            database_restored = True
            forget_all_cloud_presets()

            dirs_to_restore = backup_directories()
            if not document_manifest_present:
                dirs_to_restore.extend(
                    [
                        ("document-artifacts", resolve_data_dir() / "document-artifacts"),
                        ("document-layout-assets", resolve_data_dir() / "document-layout-assets"),
                        ("document-render-artifacts", resolve_data_dir() / "document-render-artifacts"),
                        ("document-validation-reports", resolve_data_dir() / "document-validation-reports"),
                    ]
                )

            skipped_dirs = await run_in_threadpool(restore_directories, temp_path, dirs_to_restore)

            document_evidence_report = await run_in_threadpool(
                restore_document_evidence_files,
                temp_path,
                resolve_data_dir(),
                document_integrity_issues,
            )

            # 7. Reset the encryption singleton so the migration that runs
            # inside init_db() picks up the restored key file (if a new one
            # was written above). Without this reset, _get_fernet would
            # return the cached Fernet instance built from the previous key.
            import backend.app.core.encryption as _enc_mod

            _enc_mod._fernet_instance = None
            _enc_mod._key_source = None
            _enc_mod._warn_shown = False

            # 8. Reinitialize the database engine and apply schema migrations so that
            # tables added after the backup was created (e.g. ams_labels) exist
            # immediately, without requiring a manual restart.
            await reinitialize_database()
            await init_db()

            async with database.engine.begin() as conn:
                # The live switch is disabled after restore. A backup may
                # come from a different network with different local addresses.
                if await conn.run_sync(lambda sync: inspect(sync).has_table("settings")):
                    await conn.execute(
                        text("DELETE FROM settings WHERE key = :key"),
                        [{"key": key} for key in BETA_SETTING_KEYS.values()],
                    )
                if await conn.run_sync(lambda sync: inspect(sync).has_table("printer_previews")):
                    await conn.execute(text("UPDATE printer_previews SET approved_dispatch_profile_sha256 = NULL"))
                if await conn.run_sync(lambda sync: inspect(sync).has_table("provider_dispatch_attempts")):
                    # Restored addresses require a fresh profile approval, so every
                    # attempt is flagged revoked. Revocation is what keeps the two
                    # recovery paths open after the restore: reconciliation and
                    # manual clarification accept an attempt when its profile is
                    # still approved *or* it is revoked, so the attempts that
                    # already left the start window stay observable and stay
                    # resolvable (instead of blocking the printer forever with
                    # dispatch_active). Attempts that never started - reserved and
                    # uploaded - are additionally held back from opening a start
                    # window; the unsent reaper closes them after its own budget
                    # (15 minutes for a reserved upload, about 6 minutes once the
                    # upload was verified), so the device stays blocked until then.
                    await conn.execute(text("UPDATE provider_dispatch_attempts SET approval_revoked = TRUE"))
            await handle_restored_sessions()
            from backend.app.services.backup_paths import restored_path_message

            message = await restored_path_message(base_dir)
            if skipped_dirs:
                message += f" Note: Some directories could not be restored ({', '.join(skipped_dirs)})."
            if document_integrity_issues:
                message += (
                    f" Warning: {len(document_integrity_issues)} document artifact(s) were missing or corrupt "
                    "and have been marked invalid; regenerate or re-import them before export."
                )
            return {
                "success": True,
                "message": message,
                "document_integrity_issues": document_integrity_issues,
                "document_evidence_report": document_evidence_report,
            }

        except HTTPException:
            # Preserve specific HTTP error responses raised inside the restore
            # body (e.g. the key-write OSError → 500). The blanket
            # except Exception below would otherwise swallow them and replace
            # the operator-facing detail with a generic message.
            raise
        except Exception as e:
            logger.error("Restore failed: %s", e, exc_info=True)
            return JSONResponse(
                status_code=500,
                content={"success": False, "message": "Restore failed. Check server logs for details."},
            )
        finally:
            if installed_key is not None and not database_restored:
                try:
                    if previous_key is None:
                        await run_in_threadpool(installed_key.unlink, missing_ok=True)
                    else:
                        await run_in_threadpool(replace_restore_key, installed_key, previous_key)
                except OSError:
                    logger.critical("Could not roll back the restore encryption key", exc_info=True)


@router.get("/network-interfaces")
async def get_network_interfaces(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
):
    """Get available network interfaces with all IPs (primary + aliases)."""
    from backend.app.services.network_utils import get_all_interface_ips

    interfaces = get_all_interface_ips()
    return {"interfaces": interfaces}


@router.get("/virtual-printer/models")
async def get_virtual_printer_models(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
):
    """Get available virtual printer models."""
    from backend.app.services.virtual_printer import (
        DEFAULT_VIRTUAL_PRINTER_MODEL,
        VIRTUAL_PRINTER_MODELS,
    )

    return {
        "models": VIRTUAL_PRINTER_MODELS,
        "default": DEFAULT_VIRTUAL_PRINTER_MODEL,
    }


@router.get("/virtual-printer")
async def get_virtual_printer_settings(
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.SETTINGS_READ)),
):
    """Get virtual printer settings and status."""
    from backend.app.services.virtual_printer import (
        DEFAULT_VIRTUAL_PRINTER_MODEL,
        virtual_printer_manager,
    )

    enabled = await get_setting(db, "virtual_printer_enabled")
    access_code = await get_setting(db, "virtual_printer_access_code")
    mode = await get_setting(db, "virtual_printer_mode")
    model = await get_setting(db, "virtual_printer_model")
    target_id_text = await get_setting(db, "virtual_printer_target_printer_id")
    target_id = int(target_id_text) if target_id_text else None
    remote_interface_ip = await get_setting(db, "virtual_printer_remote_interface_ip")
    tailscale_disabled_raw = await get_setting(db, "virtual_printer_tailscale_disabled")
    archive_name_source = await get_setting(db, "virtual_printer_archive_name_source")

    from backend.app.models.virtual_printer import VP_MODE_ARCHIVE, normalize_vp_mode

    status = virtual_printer_manager.get_status()
    if access.printer_ids is not None:
        status = {k: v for k, v in status.items() if k not in {"name", "serial", "target_printer_ip", "proxy"}}
    return {
        "enabled": enabled == "true" if enabled else False,
        "access_code_set": bool(access_code),
        # Normalize on read so older settings rows (with `immediate` /
        # `print_queue`) come out as `archive` / `queue` for the frontend.
        "mode": normalize_vp_mode(mode) or VP_MODE_ARCHIVE,
        "model": model or DEFAULT_VIRTUAL_PRINTER_MODEL,
        "target_printer_id": target_id if access.allows_printer(target_id) else None,
        "remote_interface_ip": remote_interface_ip or "",
        "tailscale_disabled": tailscale_disabled_raw == "true" if tailscale_disabled_raw else True,
        "archive_name_source": archive_name_source if archive_name_source in ("metadata", "filename") else "metadata",
        "status": status,
    }


@router.put("/virtual-printer")
async def update_virtual_printer_settings(
    enabled: bool = None,
    access_code: str = None,
    mode: str = None,
    model: str = None,
    target_printer_id: int = None,
    remote_interface_ip: str = None,
    tailscale_disabled: bool = None,
    archive_name_source: str = None,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.SETTINGS_UPDATE)),
):
    """Update the archive naming preference and the first VP's Tailscale setting."""
    from backend.app.models.virtual_printer import VirtualPrinter
    from backend.app.services.virtual_printer import virtual_printer_manager

    await prepare_printer_scope_write(db)
    first_vp = await db.scalar(select(VirtualPrinter).order_by(VirtualPrinter.position, VirtualPrinter.id).limit(1))
    if first_vp is not None and not access.allows_printer(first_vp.target_printer_id):
        raise HTTPException(404, "Virtual printer not found")
    legacy_only = {
        "enabled": enabled,
        "access_code": access_code,
        "mode": mode,
        "model": model,
        "target_printer_id": target_printer_id,
        "remote_interface_ip": remote_interface_ip,
    }
    supplied = [field for field, value in legacy_only.items() if value is not None]
    if supplied:
        raise HTTPException(400, f"Set {', '.join(supplied)} with PUT /api/v1/virtual-printers/{{id}}")
    if archive_name_source is not None and archive_name_source not in ("metadata", "filename"):
        raise HTTPException(400, "Archive name source must be 'metadata' or 'filename'")

    sync_needed = (
        first_vp is not None and tailscale_disabled is not None and first_vp.tailscale_disabled != tailscale_disabled
    )
    if archive_name_source is not None:
        await set_setting(db, "virtual_printer_archive_name_source", archive_name_source)
    if tailscale_disabled is not None:
        await set_setting(db, "virtual_printer_tailscale_disabled", "true" if tailscale_disabled else "false")
        if first_vp is not None:
            first_vp.tailscale_disabled = tailscale_disabled
    await db.commit()

    if sync_needed:
        await virtual_printer_manager.sync_from_db()
    return await get_virtual_printer_settings(db, access)


# MQTT Relay Settings


@router.get("/mqtt/status")
async def get_mqtt_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
):
    """Get MQTT relay connection status."""
    from backend.app.services.mqtt_relay import mqtt_relay

    return mqtt_relay.get_status()
