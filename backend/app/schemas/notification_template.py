"""Pydantic schemas for notification templates."""

from datetime import datetime

from pydantic import BaseModel, Field

from backend.app.core.compat import StrEnum
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns


class EventType(StrEnum):
    """Supported notification event types."""

    PRINT_START = "print_start"
    PRINT_COMPLETE = "print_complete"
    PRINT_FAILED = "print_failed"
    PRINT_STOPPED = "print_stopped"
    PRINT_PROGRESS = "print_progress"
    PRINT_MISSING_SPOOL_ASSIGNMENT = "print_missing_spool_assignment"
    BILLING_CHARGE_FAILED = "billing_charge_failed"
    FILAMENT_OUT_OF_STOCK = "filament_out_of_stock"
    PRINTER_OFFLINE = "printer_offline"
    PRINTER_ERROR = "printer_error"
    AI_FAILURE_DETECTION = "ai_failure_detection"
    FILAMENT_LOW = "filament_low"
    MAINTENANCE_DUE = "maintenance_due"
    AMS_HUMIDITY_HIGH = "ams_humidity_high"
    AMS_TEMPERATURE_HIGH = "ams_temperature_high"
    AMS_DRYING_COMPLETE = "ams_drying_complete"
    AMS_DRYING_SUSPENDED = "ams_drying_suspended"
    AMS_DRYING_NOT_HEATING = "ams_drying_not_heating"
    BED_COOLED = "bed_cooled"
    HA_SENSOR_ALERT = "ha_sensor_alert"
    TEST = "test"


# Available variables for each event type
EVENT_VARIABLES: dict[str, list[str]] = {
    # Post-print outcome request (#1898): good/reject are the one-tap links,
    # confirm_url opens the archive's confirmation dialog.
    "print_confirm_request": [
        "printer",
        "filename",
        "confirm_url",
        "good_url",
        "reject_url",
        "archive_id",
        "finish_photo_url",
        "timestamp",
        "app_name",
    ],
    "print_start": [
        "printer",
        "filename",
        "submitted_by",
        "submitted_by_email",
        "estimated_time",
        "eta",
        "timestamp",
        "app_name",
    ],
    "print_complete": [
        "printer",
        "filename",
        "submitted_by",
        "submitted_by_email",
        "duration",
        "filament_grams",
        "filament_details",
        "archive_id",
        "run_id",
        "finish_photo_url",
        "timestamp",
        "app_name",
    ],
    "print_failed": [
        "printer",
        "filename",
        "submitted_by",
        "submitted_by_email",
        "duration",
        "filament_grams",
        "filament_details",
        "progress",
        "reason",
        "archive_id",
        "run_id",
        "finish_photo_url",
        "timestamp",
        "app_name",
    ],
    "print_stopped": [
        "printer",
        "filename",
        "submitted_by",
        "submitted_by_email",
        "duration",
        "filament_grams",
        "filament_details",
        "progress",
        "archive_id",
        "run_id",
        "finish_photo_url",
        "timestamp",
        "app_name",
    ],
    "print_progress": ["printer", "filename", "progress", "remaining_time", "eta", "timestamp", "app_name"],
    "print_missing_spool_assignment": [
        "printer",
        "missing_slots",
        "missing_slot_details",
        "timestamp",
        "app_name",
    ],
    "billing_charge_failed": ["printer", "filename", "archive_id", "error", "timestamp", "app_name"],
    "printer_offline": ["printer", "timestamp", "app_name"],
    "printer_error": ["printer", "error_type", "error_detail", "timestamp", "app_name"],
    "ai_failure_detection": [
        "printer",
        "task_name",
        "provider",
        "confidence",
        "print_quality",
        "action",
        "timestamp",
        "app_name",
    ],
    "plate_not_empty": ["printer", "difference_percent", "timestamp", "app_name"],
    "plate_clear_required": ["printer", "job_name", "timestamp", "app_name"],
    "plate_changer_empty": ["printer", "capacity", "timestamp", "app_name"],
    "filament_out_of_stock": ["job_name", "target_model", "filament", "timestamp", "app_name"],
    "filament_low": [
        "printer",
        "slot",
        "remaining_percent",
        "color",
        "filament_type",
        "color_name",
        "color_hex",
        "color_emoji",
        "filament",
        "timestamp",
        "app_name",
    ],
    "maintenance_due": ["printer", "items", "timestamp", "app_name"],
    "ams_humidity_high": ["printer", "ams_label", "humidity", "threshold", "timestamp", "app_name"],
    "ams_temperature_high": ["printer", "ams_label", "temperature", "threshold", "timestamp", "app_name"],
    "ams_drying_complete": ["printer", "ams_label", "duration", "temperature", "timestamp", "app_name"],
    "ams_drying_suspended": [
        "printer",
        "ams_label",
        "humidity",
        "threshold",
        "cycles",
        "timestamp",
        "app_name",
    ],
    "ams_drying_not_heating": [
        "printer",
        "ams_label",
        "humidity",
        "threshold",
        "cycles",
        "timestamp",
        "app_name",
    ],
    "bed_cooled": ["printer", "bed_temp", "threshold", "filename", "timestamp", "app_name"],
    "ha_sensor_alert": ["printer", "sensor", "state", "timestamp", "app_name"],
    "location_ha_sensor_alert": ["location", "sensor", "state", "timestamp", "app_name"],
    "first_layer_complete": ["printer", "filename", "total_layers", "timestamp", "app_name"],
    "print_paused": ["printer", "filename", "reason", "timestamp", "app_name"],
    "print_pause_upcoming": [
        "printer",
        "filename",
        "time_to_pause",
        "eta",
        "layer",
        "total_layers",
        "timestamp",
        "app_name",
    ],
    "test": ["app_name", "timestamp"],
    # Queue notifications
    "queue_job_added": ["job_name", "target", "timestamp", "app_name"],
    "queue_job_assigned": ["job_name", "printer", "target_model", "timestamp", "app_name"],
    "queue_job_started": ["printer", "job_name", "estimated_time", "eta", "timestamp", "app_name"],
    "queue_job_waiting": [
        "printer",
        "job_name",
        "target_model",
        "waiting_reason",
        "filament_type",
        "color_name",
        "color_hex",
        "color_emoji",
        "slot",
        "filament",
        "timestamp",
        "app_name",
    ],
    "queue_job_skipped": ["printer", "job_name", "reason", "timestamp", "app_name"],
    "queue_job_failed": ["printer", "job_name", "reason", "timestamp", "app_name"],
    "queue_completed": ["completed_count", "timestamp", "app_name"],
    "stock_reorder_alert": [
        "material",
        "subtype",
        "brand",
        "color",
        "stock_g",
        "rate_g_day",
        "days_left",
        "timestamp",
        "app_name",
    ],
    "stock_break_alert": [
        "material",
        "subtype",
        "brand",
        "color",
        "stock_g",
        "rate_g_day",
        "days_left",
        "lead_time_days",
        "timestamp",
        "app_name",
    ],
    # User management notifications
    "user_created": ["username", "login_url", "app_name", "timestamp"],
    "password_reset": ["username", "app_name", "timestamp"],
    # User email print notifications
    "user_print_start": ["username", "printer", "filename", "timestamp", "app_name"],
    "user_print_complete": ["username", "printer", "filename", "finish_photo_url", "timestamp", "app_name"],
    "user_print_failed": ["username", "printer", "filename", "finish_photo_url", "timestamp", "app_name"],
    "user_print_stopped": ["username", "printer", "filename", "finish_photo_url", "timestamp", "app_name"],
}

# Events whose real notification can carry a camera snapshot — mirrors which
# NotificationService.on_* methods accept image_data.
PHOTO_CAPABLE_EVENTS: set[str] = {
    "print_confirm_request",
    "print_start",
    "print_complete",
    "print_failed",
    "print_stopped",
    "print_progress",
    "printer_error",
    "ai_failure_detection",
    "plate_not_empty",
    "first_layer_complete",
    "user_print_complete",
    "user_print_failed",
    "user_print_stopped",
    "test",
}

# Sample data for previewing templates
SAMPLE_DATA: dict[str, dict[str, str]] = {
    "print_start": {
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "submitted_by": "alice",
        "submitted_by_email": "alice@example.com",
        "estimated_time": "1h 23m",
        "eta": "15:53",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "print_complete": {
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "submitted_by": "alice",
        "submitted_by_email": "alice@example.com",
        "duration": "1h 18m",
        "filament_grams": "15.2",
        "filament_details": "AMS-A T1 PLA: 12.4g | AMS-A T3 PETG: 2.8g",
        "finish_photo_url": "/api/v1/archives/123/photos/finish_20240115_154800_abc12345.jpg",
        "archive_id": "123",
        "run_id": "456",
        "timestamp": "2024-01-15 15:48",
        "app_name": "Bambuddy",
    },
    "print_failed": {
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "submitted_by": "alice",
        "submitted_by_email": "alice@example.com",
        "duration": "0h 45m",
        "filament_grams": "7.6",
        "filament_details": "AMS-A T1 PLA: 7.6g",
        "progress": "50",
        "reason": "Filament runout",
        "finish_photo_url": "/api/v1/archives/123/photos/finish_20240115_151500_def67890.jpg",
        "archive_id": "123",
        "run_id": "456",
        "timestamp": "2024-01-15 15:15",
        "app_name": "Bambuddy",
    },
    "print_stopped": {
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "submitted_by": "alice",
        "submitted_by_email": "alice@example.com",
        "duration": "0h 30m",
        "filament_grams": "4.6",
        "filament_details": "AMS-A T2 PLA: 4.6g",
        "progress": "30",
        "finish_photo_url": "/api/v1/archives/123/photos/finish_20240115_150000_ghi11223.jpg",
        "archive_id": "123",
        "run_id": "456",
        "timestamp": "2024-01-15 15:00",
        "app_name": "Bambuddy",
    },
    "print_progress": {
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "progress": "50",
        "remaining_time": "0h 41m",
        "eta": "15:41",
        "timestamp": "2024-01-15 15:00",
        "app_name": "Bambuddy",
    },
    "print_missing_spool_assignment": {
        "printer": "Bambu X1C",
        "missing_slots": "A1, A3",
        "missing_slot_details": "- A1: PLA Basic\n- A3: PETG HF",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "billing_charge_failed": {
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "archive_id": "123",
        "error": "The transaction could not be persisted",
        "timestamp": "2024-01-15 15:48",
        "app_name": "Bambuddy",
    },
    "printer_offline": {
        "printer": "Bambu X1C",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "printer_error": {
        "printer": "Bambu X1C",
        "error_type": "AMS Error",
        "error_detail": "Filament slot 1 jammed",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "ai_failure_detection": {
        "printer": "Bambu X1C",
        "task_name": "Benchy.3mf",
        "provider": "OctoEverywhere",
        "confidence": "N/A",
        "print_quality": "2/10",
        "action": "pause",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "print_confirm_request": {
        "printer": "Bambu X1C",
        "filename": "Benchy",
        "confirm_url": "http://bambuddy.local:8000/archives?confirm=42",
        "good_url": "http://bambuddy.local:8000/api/v1/archives/confirm/sample-token/good",
        "reject_url": "http://bambuddy.local:8000/api/v1/archives/confirm/sample-token/reject",
        "archive_id": "42",
        "finish_photo_url": "/api/v1/archives/42/photos/finish_20240115_143500_abc12345.jpg",
        "timestamp": "2024-01-15 14:35",
        "app_name": "Bambuddy",
    },
    "plate_not_empty": {
        "printer": "Bambu X1C",
        "difference_percent": "12.4",
        "timestamp": "2024-01-15 09:00",
        "app_name": "Bambuddy",
    },
    "plate_clear_required": {
        "printer": "Bambu X1C",
        "job_name": "Benchy",
        "timestamp": "2024-01-15 15:48",
        "app_name": "Bambuddy",
    },
    "plate_changer_empty": {
        "printer": "Bambu X1C",
        "capacity": "5",
        "timestamp": "2024-01-15 15:48",
        "app_name": "Bambuddy",
    },
    "filament_out_of_stock": {
        "job_name": "Benchy",
        "target_model": "X1C",
        "filament": "PLA (Earth Brown)",
        "timestamp": "2024-01-15 15:48",
        "app_name": "Bambuddy",
    },
    "filament_low": {
        "printer": "Bambu X1C",
        "slot": "1",
        "remaining_percent": "15",
        "color": "Black PLA",
        "filament_type": "PLA",
        "color_name": "Black",
        "color_hex": "#000000",
        "color_emoji": "\u26ab",
        "filament": "\u26ab PLA Black (#000000)",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "maintenance_due": {
        "printer": "Bambu X1C",
        "items": "• Nozzle cleaning (OVERDUE)\n• Carbon rod lubrication (Soon)",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "ams_humidity_high": {
        "printer": "Bambu X1C",
        "ams_label": "AMS-A",
        "humidity": "75",
        "threshold": "60",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "ams_temperature_high": {
        "printer": "Bambu X1C",
        "ams_label": "AMS-A",
        "temperature": "42",
        "threshold": "35",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "ams_drying_complete": {
        "printer": "Bambu X1C",
        "ams_label": "AMS-A",
        "duration": "8.0",
        "temperature": "55",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "ams_drying_suspended": {
        "printer": "Bambu X1C",
        "ams_label": "AMS-A",
        "humidity": "16",
        "threshold": "14",
        "cycles": "2",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "ams_drying_not_heating": {
        "printer": "Bambu P2S",
        "ams_label": "HT-A",
        "humidity": "75",
        "threshold": "60",
        "cycles": "2",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "bed_cooled": {
        "printer": "Bambu X1C",
        "bed_temp": "34",
        "threshold": "35",
        "filename": "Benchy",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "ha_sensor_alert": {
        "printer": "Bambu X1C",
        "sensor": "Enclosure Door",
        "state": "open",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "location_ha_sensor_alert": {
        "location": "Drybox 1",
        "sensor": "Drybox 1 Humidity",
        "state": "68.00 %",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "first_layer_complete": {
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "total_layers": "184",
        "timestamp": "2024-01-15 14:35",
        "app_name": "Bambuddy",
    },
    "print_paused": {
        "printer": "Bambu X1C",
        "filename": "Wifi_QR_NFC.3mf",
        "reason": "Printing paused due to the pause command added to the printing file.",
        "timestamp": "2024-01-15 16:05",
        "app_name": "Bambuddy",
    },
    "print_pause_upcoming": {
        "printer": "Bambu X1C",
        "filename": "Wifi_QR_NFC.3mf",
        "time_to_pause": "5m",
        "eta": "16:05",
        "layer": "42",
        "total_layers": "120",
        "timestamp": "2024-01-15 16:00",
        "app_name": "Bambuddy",
    },
    "test": {
        "app_name": "Bambuddy",
        "timestamp": "2024-01-15 14:30",
    },
    # Queue notifications
    "queue_job_added": {
        "job_name": "Benchy.3mf",
        "target": "Bambu X1C",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "queue_job_assigned": {
        "job_name": "Benchy.3mf",
        "printer": "Bambu X1C #1",
        "target_model": "X1C",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "queue_job_started": {
        "printer": "Bambu X1C",
        "job_name": "Benchy.3mf",
        "estimated_time": "1h 23m",
        "eta": "15:53",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "queue_job_waiting": {
        "printer": "Bambu X1C",
        "job_name": "Benchy.3mf",
        "target_model": "X1C",
        "waiting_reason": "No matching material/color. Waiting on PLA (Lavender Purple)",
        "filament_type": "PLA",
        "color_name": "Lavender Purple",
        "color_hex": "#B39DDB",
        "color_emoji": "\U0001f7e3",
        "slot": "A1",
        "filament": "\U0001f7e3 PLA Lavender Purple (#B39DDB)",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "queue_job_skipped": {
        "printer": "Bambu X1C",
        "job_name": "Benchy.3mf",
        "reason": "Previous print failed",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "queue_job_failed": {
        "printer": "Bambu X1C",
        "job_name": "Benchy.3mf",
        "reason": "Upload failed: connection timeout",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "queue_completed": {
        "completed_count": "5",
        "timestamp": "2024-01-15 18:30",
        "app_name": "Bambuddy",
    },
    "stock_reorder_alert": {
        "material": "PLA",
        "subtype": "Matte",
        "brand": "Bambu Lab",
        "color": "Charcoal",
        "stock_g": "420",
        "rate_g_day": "18.5",
        "days_left": "22",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "stock_break_alert": {
        "material": "PLA",
        "subtype": "Matte",
        "brand": "Bambu Lab",
        "color": "Charcoal",
        "stock_g": "160",
        "rate_g_day": "18.5",
        "days_left": "8",
        "lead_time_days": "14",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    # User management notifications
    "user_created": {
        "username": "john_doe",
        "login_url": "https://bambuddy.example.com/login",
        "app_name": "Bambuddy",
        "timestamp": "2024-01-15 14:30",
    },
    "password_reset": {
        "username": "john_doe",
        "app_name": "Bambuddy",
        "timestamp": "2024-01-15 14:30",
    },
    # User email print notifications
    "user_print_start": {
        "username": "john_doe",
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "timestamp": "2024-01-15 14:30",
        "app_name": "Bambuddy",
    },
    "user_print_complete": {
        "username": "john_doe",
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "finish_photo_url": "/api/v1/archives/123/photos/finish_20240115_154800_abc12345.jpg",
        "timestamp": "2024-01-15 15:48",
        "app_name": "Bambuddy",
    },
    "user_print_failed": {
        "username": "john_doe",
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "finish_photo_url": "/api/v1/archives/123/photos/finish_20240115_151500_def67890.jpg",
        "timestamp": "2024-01-15 15:15",
        "app_name": "Bambuddy",
    },
    "user_print_stopped": {
        "username": "john_doe",
        "printer": "Bambu X1C",
        "filename": "Benchy.3mf",
        "finish_photo_url": "/api/v1/archives/123/photos/finish_20240115_150000_ghi11223.jpg",
        "timestamp": "2024-01-15 15:15",
        "app_name": "Bambuddy",
    },
}


class NotificationTemplateBase(BaseModel):
    """Base schema for notification templates."""

    title_template: str = Field(..., min_length=1, max_length=200)
    body_template: str = Field(..., min_length=1, max_length=2000)


class NotificationTemplateUpdate(IgnoresNullForRequiredColumns):
    """Schema for updating a notification template."""

    __orm_table__ = "notification_templates"

    title_template: str | None = Field(default=None, min_length=1, max_length=200)
    body_template: str | None = Field(default=None, min_length=1, max_length=2000)


class NotificationTemplateResponse(NotificationTemplateBase):
    """Schema for notification template API responses."""

    id: int
    event_type: str
    name: str
    is_default: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class EventVariablesResponse(BaseModel):
    """Response for available variables per event type."""

    event_type: str
    event_name: str
    variables: list[str]
    supports_photo: bool = False


class TemplatePreviewRequest(BaseModel):
    """Request to preview a template with sample data."""

    event_type: str
    title_template: str
    body_template: str


class TemplatePreviewResponse(BaseModel):
    """Response with rendered template preview."""

    title: str
    body: str
