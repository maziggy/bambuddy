import json
from datetime import datetime

from pydantic import BaseModel, Field, field_validator

# --- Device schemas ---


# Features a device can rely on; see DeviceResponse.features.
SPOOLBUDDY_FEATURES = ("pending_load",)


class DeviceRegisterRequest(BaseModel):
    device_id: str = Field(..., min_length=1, max_length=50)
    hostname: str = Field(..., min_length=1, max_length=100)
    ip_address: str = Field(..., min_length=1, max_length=45)
    firmware_version: str | None = Field(None, max_length=20)
    has_nfc: bool = True
    has_scale: bool = True
    tare_offset: int = 0
    calibration_factor: float = 1.0
    nfc_reader_type: str | None = Field(None, max_length=20)
    nfc_connection: str | None = Field(None, max_length=20)
    backend_url: str | None = Field(None, max_length=255)
    has_backlight: bool = False


class DeviceResponse(BaseModel):
    id: int
    device_id: str
    hostname: str
    ip_address: str
    firmware_version: str | None = None
    has_nfc: bool
    has_scale: bool
    tare_offset: int
    calibration_factor: float
    nfc_reader_type: str | None = None
    nfc_connection: str | None = None
    backend_url: str | None = None
    display_brightness: int = 100
    display_blank_timeout: int = 0
    scan_start_weight: int = 20
    has_backlight: bool = False
    last_calibrated_at: datetime | None = None
    last_seen: datetime | None = None
    pending_command: str | None = None
    nfc_ok: bool
    scale_ok: bool
    uptime_s: int
    update_status: str | None = None
    update_message: str | None = None
    system_stats: dict | None = None
    online: bool = False
    ssh_public_key: str | None = None
    # What this Bambuddy offers a device beyond the base protocol, so a client
    # can stop doing it itself ("pending_load": #3756).
    features: list[str] = Field(default_factory=lambda: list(SPOOLBUDDY_FEATURES))
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class HeartbeatRequest(BaseModel):
    nfc_ok: bool = False
    scale_ok: bool = False
    uptime_s: int = 0
    firmware_version: str | None = Field(None, max_length=20)
    ip_address: str | None = Field(None, max_length=45)
    nfc_reader_type: str | None = Field(None, max_length=20)
    nfc_connection: str | None = Field(None, max_length=20)
    backend_url: str | None = Field(None, max_length=255)
    system_stats: dict | None = None

    @field_validator("system_stats")
    @classmethod
    def _limit_system_stats_size(cls, v: dict | None) -> dict | None:
        if v is not None and len(json.dumps(v)) > 4096:
            raise ValueError("system_stats must not exceed 4096 bytes when JSON-encoded")
        return v


class HeartbeatResponse(BaseModel):
    pending_command: str | None = None
    pending_write_payload: dict | None = None
    pending_system_payload: dict | None = None
    tare_offset: int
    calibration_factor: float
    display_brightness: int = 100
    display_blank_timeout: int = 0
    ssh_public_key: str | None = None
    features: list[str] = Field(default_factory=lambda: list(SPOOLBUDDY_FEATURES))


# --- Pending load (#3756) ---


class PendingLoadRequest(BaseModel):
    """This device holds ``spool_id``; assign it to the slot of ``printer_id`` loaded within ``timeout_s``."""

    spool_id: int
    printer_id: int
    timeout_s: int = Field(60, ge=10, le=600)


class PendingLoadResponse(BaseModel):
    device_id: str
    # pending, assigned, expired, cancelled or failed
    state: str
    spool_id: int | None = None
    printer_id: int | None = None
    expires_in_s: int | None = None
    ams_id: int | None = None
    tray_id: int | None = None
    # When assigned: whether the slot's settings reached the printer, and
    # whether they are sent once the printer is back (as the assign routes).
    configured: bool | None = None
    printer_offline: bool | None = None
    # Why a failed or cancelled pending load ended.
    reason: str | None = None


# --- NFC schemas ---


class TagScannedRequest(BaseModel):
    device_id: str = Field(..., max_length=50)
    tag_uid: str = Field(..., max_length=32)
    tray_uuid: str | None = Field(None, max_length=32, pattern=r"^[0-9A-Fa-f]*$")
    sak: int | None = None
    tag_type: str | None = Field(None, max_length=50)
    # Data blocks of a Bambu tag the daemon read, block number -> 32 hex chars
    # (#2685). Absent when no Bambu read succeeded.
    raw_blocks: dict[str, str] | None = None
    # Data area of an NTAG the daemon read, from page 4, as hex (#3657): the
    # TLVs holding its NDEF message. At most 888 bytes, an NTAG216's (1776
    # hex chars). Absent for other tags.
    ndef_hex: str | None = Field(None, max_length=1776)

    @field_validator("ndef_hex")
    @classmethod
    def validate_ndef_hex(cls, v: str | None) -> str | None:
        if not v:
            return None
        if len(v) % 2 or any(c not in "0123456789abcdefABCDEF" for c in v):
            raise ValueError("ndef_hex is not whole bytes of hex")
        return v

    @field_validator("raw_blocks")
    @classmethod
    def validate_raw_blocks(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return v
        if len(v) > 16:
            raise ValueError("raw_blocks holds at most 16 blocks")
        for key, value in v.items():
            # MIFARE Classic 1K has blocks 0-63, 16 bytes each
            if not key.isdigit() or int(key) > 63:
                raise ValueError(f"raw_blocks key {key!r} is not a block number 0-63")
            if len(value) != 32 or any(c not in "0123456789abcdefABCDEF" for c in value):
                raise ValueError(f"raw_blocks block {key} is not 32 hex characters")
        return v


class TagRemovedRequest(BaseModel):
    device_id: str = Field(..., max_length=50)
    tag_uid: str = Field(..., max_length=32)


# --- Scale schemas ---


class ScaleReadingRequest(BaseModel):
    device_id: str = Field(..., max_length=50)
    weight_grams: float = Field(..., allow_inf_nan=False)
    stable: bool = False
    raw_adc: int | None = None


class UpdateSpoolWeightRequest(BaseModel):
    spool_id: int = Field(..., gt=0)
    weight_grams: float = Field(..., allow_inf_nan=False, ge=0.0, le=100_000.0)


# --- Calibration schemas ---


class SetTareRequest(BaseModel):
    tare_offset: int


class SetCalibrationFactorRequest(BaseModel):
    known_weight_grams: float = Field(..., gt=0)
    raw_adc: int
    tare_raw_adc: int | None = None


class CalibrationResponse(BaseModel):
    tare_offset: int
    calibration_factor: float


# --- Display schemas ---


class WriteTagRequest(BaseModel):
    device_id: str = Field(..., max_length=50)
    spool_id: int = Field(..., gt=0)


class WriteTagResultRequest(BaseModel):
    device_id: str = Field(..., max_length=50)
    spool_id: int = Field(..., gt=0)
    tag_uid: str = Field(..., min_length=8, max_length=30, pattern=r"^[0-9A-Fa-f]+$")
    success: bool
    message: str | None = Field(None, max_length=500)


class DisplaySettingsRequest(BaseModel):
    brightness: int = Field(ge=0, le=100)
    blank_timeout: int = Field(ge=0)


class ScaleSettingsRequest(BaseModel):
    scan_start_weight: int = Field(ge=5, le=250, multiple_of=5)


class SystemConfigRequest(BaseModel):
    backend_url: str = Field(..., min_length=1, max_length=255)
    api_key: str | None = Field(default=None, max_length=255)


class SystemCommandRequest(BaseModel):
    command: str = Field(
        ..., max_length=50, description="System command: reboot, shutdown, restart_daemon, restart_browser"
    )


class SystemCommandResultRequest(BaseModel):
    command: str = Field(..., max_length=50)
    success: bool
    message: str | None = Field(None, max_length=500)


# --- Diagnostics schemas ---


class DiagnosticResultRequest(BaseModel):
    diagnostic: str = Field(..., max_length=50, description="Diagnostic type: 'nfc', 'scale', or 'read_tag'")
    success: bool
    output: str = Field(..., max_length=10_000)
    exit_code: int = Field(..., ge=-255, le=255)
