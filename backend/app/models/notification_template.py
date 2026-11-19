"""Notification template model for customizable notification messages."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class NotificationTemplate(Base):
    """Model for notification message templates."""

    __tablename__ = "notification_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    title_template: Mapped[str] = mapped_column(Text, nullable=False)
    body_template: Mapped[str] = mapped_column(Text, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# Default templates for seeding
DEFAULT_TEMPLATES = [
    {
        "event_type": "print_start",
        "name": "Print Started",
        "title_template": "Print Started",
        "body_template": "{printer}: {filename}\nEstimated: {estimated_time}",
    },
    {
        "event_type": "print_complete",
        "name": "Print Completed",
        "title_template": "Print Completed",
        "body_template": "{printer}: {filename}\nTime: {duration}\nFilament: {filament_grams}g",
    },
    {
        "event_type": "print_failed",
        "name": "Print Failed",
        "title_template": "Print Failed",
        "body_template": "{printer}: {filename}\nTime: {duration}\nReason: {reason}",
    },
    {
        "event_type": "print_stopped",
        "name": "Print Stopped",
        "title_template": "Print Stopped",
        "body_template": "{printer}: {filename}\nTime: {duration}",
    },
    {
        "event_type": "print_progress",
        "name": "Print Progress",
        "title_template": "Print {progress}% Complete",
        "body_template": "{printer}: {filename}\nRemaining: {remaining_time}",
    },
    {
        # Post-print outcome confirmation (#1898). The body carries
        # {confirm_url}, which only opens the archive in Bambuddy: anything
        # that walks a URL out of a message body — a preview card, a mail
        # gateway, a proxy — then reaches a page that changes nothing.
        # {good_url} / {reject_url} are the single-use capability links and
        # stay available as variables, but they travel by default only in the
        # affordances nothing prefetches: the ntfy action buttons and the
        # Telegram inline keyboard, both built in notification_service.
        "event_type": "print_confirm_request",
        "name": "Print Outcome Confirmation",
        "title_template": "How did your print come out?",
        "body_template": "{printer}: {filename}\nConfirm: {confirm_url}",
    },
    {
        "event_type": "print_missing_spool_assignment",
        "name": "Missing Spool Assignment",
        "title_template": "Missing Spool Assignment",
        "body_template": "{printer}: print started with missing spool assignments\nSlots: {missing_slots}\nExpected profile:\n{missing_slot_details}",
    },
    {
        "event_type": "billing_charge_failed",
        "name": "Billing Charge Failed",
        "title_template": "Billing Charge Failed",
        "body_template": "{printer}: {filename}\nThe print charge could not be recorded. The budget reservation was retained.\nArchive: {archive_id}",
    },
    {
        "event_type": "filament_out_of_stock",
        "name": "Filament Out of Stock",
        "title_template": "Filament Out of Stock",
        "body_template": "{job_name} waits for {filament}, and none is left in the inventory.",
    },
    {
        "event_type": "printer_offline",
        "name": "Printer Offline",
        "title_template": "Printer Offline",
        "body_template": "{printer} has disconnected",
    },
    {
        "event_type": "printer_error",
        "name": "Printer Error",
        "title_template": "Printer Error: {error_type}",
        "body_template": "{printer}\n{error_detail}",
    },
    {
        "event_type": "ai_failure_detection",
        "name": "AI Failure Detection",
        "title_template": "Possible Print Failure Detected",
        "body_template": "{printer}: {task_name}\nProvider: {provider}\nPrint quality: {print_quality}\nConfidence: {confidence}\nAction taken: {action}",
    },
    {
        "event_type": "plate_not_empty",
        "name": "Plate Not Empty",
        "title_template": "Plate Not Empty - Print Paused",
        "body_template": "{printer}: Objects detected on build plate. Print has been paused. Clear plate and resume.",
    },
    {
        "event_type": "plate_clear_required",
        "name": "Plate Clear Required",
        "title_template": "Plate Clear Required",
        "body_template": "{printer}: print finished. Confirm the build plate is clear before the queue continues.",
    },
    {
        "event_type": "plate_changer_empty",
        "name": "Plate Changer Empty",
        "title_template": "Plate Changer Empty",
        "body_template": "{printer}: all {capacity} plates used. Refill the plate changer and empty its bin, then reset the count on the printer card. The queue sends this printer nothing until then.",
    },
    {
        "event_type": "filament_low",
        "name": "Filament Low",
        "title_template": "Filament Low",
        "body_template": "{printer}: Slot {slot} at {remaining_percent}%",
    },
    {
        "event_type": "maintenance_due",
        "name": "Maintenance Due",
        "title_template": "Maintenance Due",
        "body_template": "{printer}:\n{items}",
    },
    {
        "event_type": "ams_humidity_high",
        "name": "AMS Humidity High",
        "title_template": "AMS Humidity Alert",
        "body_template": "{printer} {ams_label}: Humidity {humidity}% exceeds {threshold}% threshold",
    },
    {
        "event_type": "ams_temperature_high",
        "name": "AMS Temperature High",
        "title_template": "AMS Temperature Alert",
        "body_template": "{printer} {ams_label}: Temperature {temperature}°C exceeds {threshold}°C threshold",
    },
    {
        "event_type": "ams_drying_complete",
        "name": "AMS Drying Complete",
        "title_template": "AMS Drying Complete",
        "body_template": "{printer} {ams_label}: drying complete (duration: {duration} h, temperature: {temperature}°C)",
    },
    {
        "event_type": "ams_drying_suspended",
        "name": "Auto-Drying Suspended",
        "title_template": "Auto-Drying Suspended",
        "body_template": (
            "{printer} {ams_label}: stopped automatic drying after {cycles} cycles left humidity at "
            "{humidity}%, still above the {threshold}% threshold. An AMS reads higher while it is warm, "
            "so raise the threshold or dry the spools off the printer."
        ),
    },
    {
        "event_type": "ams_drying_not_heating",
        "name": "Auto-Drying Not Heating",
        "title_template": "Auto-Drying Suspended",
        "body_template": (
            "{printer} {ams_label}: stopped automatic drying. The printer accepted {cycles} drying commands "
            "in a row, but each time the drying timer stood still and the unit did not heat. Clear the timer "
            "with Stop on the printer card and check the AMS power; automatic drying resumes once humidity "
            "is back at or below {threshold}%."
        ),
    },
    {
        "event_type": "bed_cooled",
        "name": "Bed Cooled",
        "title_template": "Bed Cooled",
        "body_template": "{printer}: Bed cooled to {bed_temp}°C (threshold: {threshold}°C)",
    },
    {
        "event_type": "ha_sensor_alert",
        "name": "Printer Sensor Alert",
        "title_template": "Sensor Alert",
        "body_template": "{printer}: {sensor} is {state}",
    },
    {
        "event_type": "location_ha_sensor_alert",
        "name": "Storage Location Sensor Alert",
        "title_template": "Sensor Alert",
        "body_template": "{location}: {sensor} is {state}",
    },
    {
        "event_type": "first_layer_complete",
        "name": "First Layer Complete",
        "title_template": "First Layer Complete",
        "body_template": "{printer}: {filename}\nLayer 1/{total_layers} done",
    },
    {
        "event_type": "print_pause_upcoming",
        "name": "Pause Coming Up",
        "title_template": "Pause Coming Up",
        "body_template": "{printer}: {filename}\nPauses in {time_to_pause} (about {eta}), at layer {layer}/{total_layers}",
    },
    {
        "event_type": "print_paused",
        "name": "Print Paused",
        "title_template": "Print Paused",
        "body_template": "{printer}: {filename}\n{reason}",
    },
    {
        "event_type": "print_during_reservation",
        "name": "Print During Reservation",
        "title_template": "Print During Reservation",
        "body_template": "{printer}: {filename} was started outside Bambuddy\nThe printer is reserved for {reservation} until {reserved_until}",
    },
    {
        "event_type": "test",
        "name": "Test Notification",
        "title_template": "Bambuddy Test",
        "body_template": "This is a test notification. If you see this, notifications are working!",
    },
    # Queue notifications
    {
        "event_type": "queue_job_added",
        "name": "Queue Job Added",
        "title_template": "Job Queued",
        "body_template": "{job_name} added to queue for {target}",
    },
    {
        "event_type": "queue_job_assigned",
        "name": "Queue Job Assigned",
        "title_template": "Job Assigned",
        "body_template": "{job_name} assigned to {printer} (from Any {target_model} queue)",
    },
    {
        "event_type": "queue_job_started",
        "name": "Queue Job Started",
        "title_template": "Queue Job Started",
        "body_template": "{printer}: {job_name}\nEstimated: {estimated_time}",
    },
    {
        "event_type": "queue_job_waiting",
        "name": "Queue Job Waiting",
        "title_template": "Queue Job Waiting",
        "body_template": "{job_name} waiting for {target_model}\n{waiting_reason}",
    },
    {
        "event_type": "queue_job_skipped",
        "name": "Queue Job Skipped",
        "title_template": "Job Skipped",
        "body_template": "{printer}: {job_name}\nReason: {reason}",
    },
    {
        "event_type": "queue_job_failed",
        "name": "Queue Job Failed",
        "title_template": "Job Failed to Start",
        "body_template": "{printer}: {job_name}\nReason: {reason}",
    },
    {
        "event_type": "queue_completed",
        "name": "Queue Completed",
        "title_template": "Queue Complete",
        "body_template": "All {completed_count} queued jobs have finished",
    },
    {
        "event_type": "user_created",
        "name": "Welcome Email",
        "title_template": "Welcome to {app_name}",
        "body_template": "Welcome {username}!\n\nYour {app_name} account has been created. Please change your password after your first login.\n\nLogin at: {login_url}\n\nYour login details:",
    },
    {
        "event_type": "password_reset",
        "name": "Password Reset",
        "title_template": "{app_name} - Password Reset",
        "body_template": "Hello {username},\n\nA password reset was requested for your {app_name} account. If you did not request it, you can ignore this email: your password has not been changed.\n\nSet a new password with the link below (valid for 1 hour, usable once):",
    },
    # Inventory stock alert templates
    {
        "event_type": "stock_reorder_alert",
        "name": "Stock Reorder Alert",
        "title_template": "Reorder Alert: {material}",
        "body_template": "{material} {subtype} {color} ({brand}) has reached the reorder point.\nStock: {stock_g}g | Rate: {rate_g_day}g/day | Days left: {days_left}d\nReorder now to avoid a stock break.",
    },
    {
        "event_type": "stock_break_alert",
        "name": "Stock Break Alert",
        "title_template": "Stock Break Risk: {material}",
        "body_template": "{material} {subtype} {color} ({brand}) will run out before replenishment arrives.\nStock: {stock_g}g | Rate: {rate_g_day}g/day | Lead time: {lead_time_days}d\nOnly {days_left}d of stock remaining — order immediately.",
    },
    # User email notification templates (sent to the print job owner).
    # Names include " Email" so they aren't confused with the provider-level
    # `print_*` templates above, which share the same body shape but are
    # broadcast to admin-configured providers (ntfy/pushover/telegram/discord/
    # etc.) rather than mailed to a specific user.
    {
        "event_type": "user_print_start",
        "name": "User Print Started Email",
        "title_template": "Your Print Has Started",
        "body_template": "Hello {username},\n\nYour print job has started on {printer}.\n\nFile: {filename}\n\nYou will be notified when it completes.",
    },
    {
        "event_type": "user_print_complete",
        "name": "User Print Completed Email",
        "title_template": "Your Print Is Complete",
        "body_template": "Hello {username},\n\nYour print job has completed on {printer}.\n\nFile: {filename}",
    },
    {
        "event_type": "user_print_failed",
        "name": "User Print Failed Email",
        "title_template": "Your Print Has Failed",
        "body_template": "Hello {username},\n\nYour print job has failed on {printer}.\n\nFile: {filename}",
    },
    {
        "event_type": "user_print_stopped",
        "name": "User Print Stopped Email",
        "title_template": "Your Print Has Been Stopped",
        "body_template": "Hello {username},\n\nYour print job was stopped on {printer}.\n\nFile: {filename}",
    },
]
