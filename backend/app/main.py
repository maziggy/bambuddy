import asyncio
import contextlib
import json
import logging
import math
import os
import posixpath
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path, PurePosixPath
from typing import NamedTuple, cast
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, inspect as sa_inspect, or_, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from backend.app.api.routes import (
    ams_history,
    announcements,
    api_keys,
    archive_purge,
    archives,
    auth,
    bug_report,
    bulk,
    camera,
    camwall,
    cloud,
    connected_apps,
    discovery,
    external_links,
    filaments,
    finance,
    firmware,
    github_backup,
    groups,
    ha_sensors,
    inventory,
    kprofiles,
    label_templates,
    labels,
    library,
    library_tags,
    library_trash,
    library_variants,
    local_backup,
    local_presets,
    location_ha_sensors,
    maintenance,
    makerworld,
    manyfold,
    metrics,
    mfa,
    notification_templates,
    notifications,
    obico,
    octoeverywhere,
    orca_cloud,
    overlay_branding,
    pending_uploads,
    pipeline_runs,
    print_log,
    print_queue,
    printer_locations,
    printer_sensor_history,
    printers,
    project_labels,
    projects,
    scheduled_dryings,
    settings as settings_routes,
    slice_jobs,
    slicer_pipelines,
    slicer_presets,
    smart_plugs,
    sponsor_prompt,
    spoolbuddy,
    spoolman,
    spoolman_inventory,
    support,
    system,
    threedfp,
    updates,
    user_notifications,
    users,
    virtual_printers,
    webhook,
    websocket,
)
from backend.app.api.routes.maintenance import (
    _get_printer_maintenance_internal,
    ensure_default_types,
    maintenance_alert_values,
)
from backend.app.api.routes.support import init_debug_logging
from backend.app.core.config import APP_VERSION, settings as app_settings
from backend.app.core.database import async_session, engine, init_db
from backend.app.core.static_assets import AssetStaticFiles
from backend.app.core.tasks import spawn_background_task
from backend.app.core.websocket import ws_manager
from backend.app.mcp_server import install_mcp_endpoint
from backend.app.services import (
    kprofile_drift,
    pause_eta,
    print_dispatch_context,
    slot_filament_weight,
    slot_unlink_grace,
)
from backend.app.services.ams_assignment_lock import get_ams_assignment_lock
from backend.app.services.archive import ArchiveService, peek_plate_index_in_3mf, swap_plate_suffix
from backend.app.services.archive_cost_estimate import (
    price_unpriced_run as _price_unpriced_run,
    schedule_archive_cost_estimate as _schedule_archive_cost_estimate,
    settle_archive_cost_estimate as _settle_archive_cost_estimate,
)
from backend.app.services.archive_purge import archive_purge_service
from backend.app.services.bambu_ftp import (
    RECOVERY_DOWNLOAD_MAX_TIMEOUT,
    FileListResult,
    FileNotOnPrinterError,
    cache_3mf_download,
    clear_3mf_cache,
    download_file_async,
    download_file_try_paths_async,
    ftps_handshake_blocked,
    get_cached_3mf,
    get_ftp_retry_settings,
    normalize_3mf_name,
    with_ftp_retry,
)
from backend.app.services.bambu_mqtt import DryingCycleEnd, PrinterState
from backend.app.services.camera_light import camera_light
from backend.app.services.camera_own_view import ends_own_camera_views
from backend.app.services.detection_camera_keeper import detection_camera_keeper, detection_watches
from backend.app.services.energy_plug import energy_plug_candidates, select_energy_reading
from backend.app.services.github_backup import github_backup_service
from backend.app.services.ha_sensor_manager import ha_sensor_manager
from backend.app.services.hms_errors import hms_fault_counts as _hms_fault_counts
from backend.app.services.library_trash import library_trash_service
from backend.app.services.local_backup import local_backup_service
from backend.app.services.location_ha_sensor_manager import location_ha_sensor_manager
from backend.app.services.mqtt_relay import mqtt_relay
from backend.app.services.mqtt_smart_plug import mqtt_smart_plug_service
from backend.app.services.notification_service import notification_service
from backend.app.services.notify_live_activities import notify_live_activities
from backend.app.services.notify_widgets import notify_widgets
from backend.app.services.obico_detection import obico_detection_service
from backend.app.services.octoeverywhere_detection import octoeverywhere_detection_service
from backend.app.services.plate_changer import clear_count_pending, consume_auto_cleared_plate
from backend.app.services.plug_energy import get_plug_energy as _get_plug_energy
from backend.app.services.print_cost_estimate import plate_scoped_run_estimate as _plate_scoped_run_estimate
from backend.app.services.print_scheduler import scheduler as print_scheduler
from backend.app.services.print_storage import (
    REASON_FTP_TRANSFER_FAILED,
    REASON_FTPS_COOLOFF,
    external_storage_present,
    ftp_probe_paths,
    print_file_reachable_over_ftp,
)
from backend.app.services.printer_manager import (
    init_printer_connections,
    parse_plate_id,
    printer_manager,
    printer_state_to_dict,
    printer_tray_layout,
    resolve_plate_id,
)
from backend.app.services.slot_kprofile import find_slot_kprofile_for_extruder
from backend.app.services.slot_nozzle import (
    nozzle_diameter_for_extruder,
    nozzle_flow_for_extruder,
)
from backend.app.services.smart_plug_manager import smart_plug_manager
from backend.app.services.spool_assignment_notifications import (
    notify_missing_spool_assignments_on_print_start,
)
from backend.app.services.spool_filament_preset import printer_safe_filament_id
from backend.app.services.spoolman import close_spoolman_client, get_spoolman_client, init_spoolman_client
from backend.app.services.spoolman_tracking import (
    cleanup_tracking as _cleanup_spoolman_tracking,
    release_archived_slot_rows as _release_archived_spoolman_slots,
    report_usage as _report_spoolman_usage,
    store_print_data as _store_spoolman_print_data,
)
from backend.app.services.telegram_reactions import telegram_reaction_poller
from backend.app.services.wled import wled_manager
from backend.app.utils.ams_drying import is_drying_active, temperature_alarm_suppressed
from backend.app.utils.ams_humidity import ams_humidity_percent
from backend.app.utils.filament_types import printer_filament_type, support_filament_type
from backend.app.utils.fts_routing import extruder_for_inlet
from backend.app.utils.local_time import to_naive_utc, utcnow_naive
from backend.app.utils.print_jobs import is_internal_printer_job
from backend.app.utils.printer_cameras import (
    CHAMBER,
    camera_id,
    captures_from_external_camera,
    live_camera_for,
    plate_roi_for,
)
from backend.app.utils.timelapse_baseline import baseline_names_now, video_sizes
from backend.app.utils.tray_ids import (
    EXTERNAL_AMS_ID,
    AmsType,
    TrayLayout,
    external_slot_index,
    external_tray_id,
    is_external_tray,
    unit_ams_type,
    unit_label,
)


# =============================================================================
# Dependency Check - runs before other imports to give helpful error messages
# =============================================================================
def _start_error_server(missing_packages: list):
    """Start a minimal HTTP server to display dependency errors in browser."""
    import os
    import signal
    from http.server import BaseHTTPRequestHandler, HTTPServer

    packages_html = "".join(f"<li><code>{p}</code></li>" for p in missing_packages)

    html = f"""<!DOCTYPE html>
<html>
<head>
    <title>Bambuddy - Setup Required</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #0f172a; color: #e2e8f0;
            display: flex; justify-content: center; align-items: center;
            min-height: 100vh; margin: 0; padding: 20px; box-sizing: border-box;
        }}
        .container {{
            background: #1e293b; border-radius: 12px; padding: 40px;
            max-width: 600px; text-align: center; box-shadow: 0 4px 20px rgba(0,0,0,0.3);
        }}
        h1 {{ color: #f87171; margin-bottom: 10px; }}
        h2 {{ color: #94a3b8; font-weight: normal; margin-top: 0; }}
        .packages {{
            background: #0f172a; border-radius: 8px; padding: 20px;
            margin: 20px 0; text-align: left;
        }}
        .packages ul {{ margin: 0; padding-left: 20px; }}
        .packages li {{ color: #fbbf24; margin: 8px 0; }}
        .command {{
            background: #0f172a; border-radius: 8px; padding: 15px 20px;
            margin: 15px 0; font-family: monospace; color: #4ade80;
            text-align: left; overflow-x: auto;
        }}
        .note {{ color: #94a3b8; font-size: 14px; margin-top: 20px; }}
    </style>
</head>
<body>
    <div class="container">
        <h1>Setup Required</h1>
        <h2>Missing Python packages</h2>
        <div class="packages"><ul>{packages_html}</ul></div>
        <p>To fix, run this command on your server:</p>
        <div class="command">pip install -r requirements.lock</div>
        <p>Or if using a virtual environment:</p>
        <div class="command">./venv/bin/pip install -r requirements.lock</div>
        <p class="note">After installing, restart Bambuddy:<br>
        <code>sudo systemctl restart bambuddy</code></p>
    </div>
</body>
</html>"""

    class ErrorHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(503)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode())

        def log_message(self, format, *args):
            print(f"[Error Server] {args[0]}")

    port = int(os.environ.get("PORT", 8000))
    print(f"\nStarting error server on http://0.0.0.0:{port}")
    print("Visit this URL in your browser to see the error details.\n")

    server = HTTPServer(("0.0.0.0", port), ErrorHandler)  # nosec B104

    def shutdown(signum, frame):
        print("\nShutting down error server...")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    server.serve_forever()


def check_dependencies():
    """Check that all required packages are installed."""
    missing = []

    # Map of import name -> package name (for pip install)
    required = {
        "jwt": "PyJWT",
        "fastapi": "fastapi",
        "uvicorn": "uvicorn",
        "sqlalchemy": "sqlalchemy",
        "aiosqlite": "aiosqlite",
        "pydantic": "pydantic",
        "paho.mqtt": "paho-mqtt",
    }

    for module, package in required.items():
        try:
            __import__(module)
        except ImportError:
            missing.append(package)

    if missing:
        print("\n" + "=" * 60)
        print("ERROR: Missing required Python packages!")
        print("=" * 60)
        print(f"\nMissing packages: {', '.join(missing)}")
        print("\nTo fix, run:")
        print("  pip install -r requirements.lock")
        print("\nOr if using a virtual environment:")
        print("  ./venv/bin/pip install -r requirements.lock")
        print("=" * 60 + "\n")
        _start_error_server(missing)


check_dependencies()
# =============================================================================


# Import settings first for logging configuration

# Configure logging based on settings
# DEBUG=true -> DEBUG level, else use LOG_LEVEL setting
log_level_str = "DEBUG" if app_settings.debug else app_settings.log_level.upper()
log_level = getattr(logging, log_level_str, logging.INFO)
# Trace ID column ([-] when no request scope is active — startup, MQTT
# callbacks, scheduled tasks not chained from a request — so the column
# stays visually aligned and missing values are obvious in grep). See
# backend/app/core/trace.py for the ContextVar that feeds this slot.
log_format = "%(asctime)s %(levelname)s [%(name)s] [%(trace_id)s] %(message)s"

# Create root logger
root_logger = logging.getLogger()
root_logger.setLevel(log_level)

# Trace-ID injection: this filter populates record.trace_id from the
# per-request ContextVar so the format string above can reference it.
# Attached to each HANDLER (not the root logger) because Python's
# logging semantics only invoke a logger's filters on records that
# *originated* at that logger — records propagated up from child
# loggers (every named logger in the app) never trigger root's filter.
# Putting it on the handlers means every record any handler emits gets
# trace_id injected just before the formatter runs, regardless of which
# logger created the record. Without this, the formatter raises
# KeyError on every child-logger record and the record is silently
# dropped — which is exactly the "logs/bambuddy.log only shows logs
# partially" bug we hit. See backend/app/core/trace.py for the
# ContextVar the filter reads.
from backend.app.core.logging_filters import RefusedHeaderRedactFilter
from backend.app.core.response_redaction import RefusedHeaderResponseMask
from backend.app.core.trace import TraceIDFilter

_trace_id_filter = TraceIDFilter()

# Console handler - always enabled
console_handler = logging.StreamHandler()
console_handler.setLevel(log_level)
console_handler.setFormatter(logging.Formatter(log_format))
console_handler.addFilter(_trace_id_filter)
# A refused header's value (often a token) masked before the line is written.
_refused_header_filter = RefusedHeaderRedactFilter()
console_handler.addFilter(_refused_header_filter)
root_logger.addHandler(console_handler)


def _attach_file_handler_to_uvicorn(handler: logging.Handler) -> None:
    """Send uvicorn's own loggers to bambuddy.log as well.

    Neither reaches the root handler: uvicorn.access has propagate=False, and
    uvicorn.error propagates only to "uvicorn", which has propagate=False.
    uvicorn.access is the record of which endpoint changed server state;
    uvicorn.error is where an unhandled route error is logged with its
    traceback ("Exception in ASGI application").
    """
    for name in ("uvicorn.access", "uvicorn.error"):
        logging.getLogger(name).addHandler(handler)


# File handler - only in production or if explicitly enabled
if app_settings.log_to_file:
    log_file = app_settings.log_dir / "bambuddy.log"
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=app_settings.log_max_bytes,
        backupCount=app_settings.log_backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(log_level)
    file_handler.setFormatter(logging.Formatter(log_format))
    file_handler.addFilter(_trace_id_filter)
    file_handler.addFilter(_refused_header_filter)
    root_logger.addHandler(file_handler)
    logging.info("Logging to file: %s", log_file)

    # Pipe uvicorn's HTTP access log to bambuddy.log too. Uvicorn ships its
    # access logger with propagate=False by default, so without this attach
    # there is no on-disk record of which endpoint triggered a server-state
    # change — the rogue stop_print mystery on 2026-04-26 was untraceable
    # for exactly this reason. Filtered to write methods only
    # (POST/PUT/PATCH/DELETE) so the high-volume status-poll GETs from the
    # frontend don't churn the rotation window faster than it's useful.
    from backend.app.core.logging_filters import (
        CancelledPoolNoiseFilter,
        WriteRequestsOnlyFilter,
    )

    _attach_file_handler_to_uvicorn(file_handler)
    uvicorn_access_logger = logging.getLogger("uvicorn.access")
    uvicorn_access_logger.addFilter(WriteRequestsOnlyFilter())
    # Uvicorn's access logger has propagate=False (its own default), so the
    # root-attached TraceIDFilter never sees these records. Attach a
    # second instance directly so HTTP access lines carry the same trace
    # ID column as the application logs they correlate with.
    uvicorn_access_logger.addFilter(TraceIDFilter())

    # Drop SQLAlchemy connection-pool log noise that's caused by Starlette's
    # BaseHTTPMiddleware cancelling the inner task scope on client
    # disconnect (#1112). The cancel-safe `get_db` already prevents the
    # underlying transaction leak; this filter only suppresses the residual
    # log records that pre-existing pools still emit during their cleanup.
    logging.getLogger("sqlalchemy.pool").addFilter(CancelledPoolNoiseFilter())

# Before the app allocates much: keep freed memory from staying resident in
# transparent huge pages (#3834).
from backend.app.utils.process_memory import disable_transparent_huge_pages  # noqa: E402

disable_transparent_huge_pages()

# Query-string tokens out of uvicorn's request and WebSocket lines, on every
# handler (console included), whether or not file logging is on.
from backend.app.core.logging_filters import (  # noqa: E402
    QueryTokenRedactFilter,
    ShutdownCancelledRequestFilter,
)

# First, so the traceback of a stream cancelled at shutdown is dropped before
# the filters below render it.
logging.getLogger("uvicorn.error").addFilter(ShutdownCancelledRequestFilter())
for _uvicorn_logger in ("uvicorn.access", "uvicorn.error"):
    logging.getLogger(_uvicorn_logger).addFilter(QueryTokenRedactFilter())
    logging.getLogger(_uvicorn_logger).addFilter(_refused_header_filter)

# These stay at WARNING even in debug mode: at INFO/DEBUG httpx/httpcore log
# full request URLs, and some carry credentials (bot tokens, webhook URLs, API
# keys in the query). Same as the runtime log-level toggle in support.py.
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
# aiosqlite logs every statement with its parameters at DEBUG.
logging.getLogger("aiosqlite").setLevel(logging.WARNING)

# Reduce noise from third-party libraries in production
if not app_settings.debug:
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("paho.mqtt").setLevel(logging.WARNING)

logging.info("Bambuddy starting - debug=%s, log_level=%s", app_settings.debug, log_level_str)


# Track active prints: {(printer_id, filename): archive_id}
_active_prints: dict[tuple[int, str], int] = {}

# #1721: stage-22 pre-captured finish photo bytes per printer. on_finish_photo_moment
# fires when stg_cur enters 22 ("Filament unloading") at end-of-print — toolhead
# parked, bed not yet dropped — and grabs a single camera frame into this cache.
# `_background_finish_photo` (inside on_print_complete) consumes the cached bytes
# instead of running its own grab-now chain when present, so the finish photo
# captures the better-framed pre-bed-drop moment without us having to force
# timelapse on at dispatch (the #1397 mechanism that caused #1721's per-layer
# nozzle parking on slicer profiles with Timelapse Type = Smooth).
#
# #2708: the bytes in here are ALWAYS already rotated by the printer's
# camera_rotation. `on_finish_photo_moment` owns that, because one of its
# sources (the #1867 in-print bank) is rotated before it ever reaches the
# bank and the others are not — so the consumer can't tell them apart and
# must not rotate again.
_stage22_finish_frames: dict[int, bytes] = {}

# #1790: per-printer producer-done event. Set by `on_finish_photo_moment` in its
# `finally` block (whether it captured a frame or not). The consumer in
# `_background_finish_photo` waits on it before reading `_stage22_finish_frames`
# so the FINISH-state fallback path — where moment and completion are dispatched
# back-to-back — doesn't race past the producer with an empty pop, and the
# consumer's RTSP fallback can't collide with the producer's still-in-flight RTSP
# grab (Bambu printers allow only one RTSP client at a time).
_stage22_finish_in_flight: dict[int, asyncio.Event] = {}

# #1867: rolling "last in-print camera frame" per printer. Refreshed on
# layer-change and on print-progress advances (#2547) while the model is still
# printing, then consumed by the FINISH-state finish-photo path when the
# dispatcher recorded that it injected End G-code into this print. Bambu
# reports gcode_state=FINISH AFTER the user End G-code (e.g. SwapMod
# plate-swap) has run, so a live grab there would capture the swapped/empty
# plate.
#
# The load-bearing property: both drivers are print telemetry that stops before
# the End G-code executes — no further layer_num increases, and mc_percent
# freezes — so the last banked frame is always the finished print before the
# swap. Anything added as a third driver must hold that same property.
_inprint_frame_bank: dict[int, bytes] = {}
# Monotonic timestamp of the last banked frame per printer — throttles banking
# so tall prints don't add a camera grab on every layer.
_inprint_frame_bank_ts: dict[int, float] = {}
# Minimum seconds between banked frames, except the final object layer which
# always refreshes for the best framing.
_INPRINT_BANK_MIN_INTERVAL = 25.0

# Per-printer "connected" edge tracker. Used by `on_printer_status_change`
# to fire `reconcile_stale_active_prints` exactly once per (re)connection
# (#1542 follow-up — power-cycle ghost prints). The value is True after
# the first connected status update for that connection; transitions back
# to False whenever we observe `state.connected = False` so the next
# reconnect re-arms reconciliation. Keyed by printer_id.
_printer_reconciled_since_connect: dict[int, bool] = {}

# Same edge, same keying, for priming the printer's calibration table exactly
# once per (re)connection. Nothing else asks for it on connect: state.kprofiles
# is otherwise filled only when someone opens the Profiles page or Configure
# Slot, when a GitHub backup runs, or when the printer happens to answer
# somebody else's query on the report topic. Until then the AMS slot card has
# no K value to show on the printers whose trays carry none of their own
# (#2854 — H2-series report cali_idx and nothing more).
_printer_kprofiles_primed_since_connect: dict[int, bool] = {}

# Track expected prints from reprint/scheduled (skip auto-archiving for these)
# {(printer_id, filename): archive_id}
_expected_prints: dict[tuple[int, str], int] = {}

# Archives of the running prints Bambuddy dispatched itself: adopted from an
# expected print, or found with Bambuddy's dispatch marker. _active_prints holds
# every print on_print_start archived, those started from Bambu Studio, Handy or
# the printer's screen included, so it is no proof of ownership on its own.
_owned_print_archive_ids: set[int] = set()

# What a dispatch registered for its print, keyed (printer_id, archive_id):
# plates of one archive print on two printers at once, each with its own.
# Track AMS mapping for prints: {(printer_id, archive_id): [global_tray_id_per_slot]}
# Used by usage tracker to map 3MF slots to physical AMS trays
_print_ams_mappings: dict[tuple[int, int], list[int]] = {}

# Track cost center selection for the current print run: {(printer_id, archive_id): cost_center_id}
_print_cost_center_ids: dict[tuple[int, int], int] = {}

# Track plate_id for prints from multi-plate 3MFs: {(printer_id, archive_id): plate_id}
# Used by usage tracker to scope 3MF parsing to the dispatched plate (#1697).
# Populated by direct-Print and queue dispatch paths; queue prints also have a
# redundant queue-item lookup in on_print_start so this dict isn't load-bearing
# for the queue path. Cleared on print completion or TTL eviction.
_print_plate_ids: dict[tuple[int, int], int] = {}

# Track progress milestones for notifications: {printer_id: last_milestone_notified}
# Milestones are 25, 50, 75. Value of 0 means no milestone notified yet for current print.
_last_progress_milestone: dict[int, int] = {}

# Track whether first layer complete notification has been sent for current print
_first_layer_notified: dict[int, bool] = {}

# Track whether we already sent a kill-switch stop for the current unauthorized print
_unauthorized_print_kill_sent: set[int] = set()

# When each printer was first seen running a print with no subtask_id. A print
# started from the printer's own print history reports none for its whole run
# (#3957), so the kill switch waits for the id only this long.
_empty_subtask_id_since: dict[int, float] = {}
_KILL_SWITCH_EMPTY_SUBTASK_ID_GRACE_SECONDS = 60.0

# The MQTT status callback is a hot path. Cache the two-setting kill-switch
# lookup briefly so an unknown active print does not query the database on
# every status frame. A short TTL keeps settings changes responsive.
_KILL_SWITCH_SETTING_CACHE_TTL_SECONDS = 5.0
_kill_switch_setting_cache: tuple[bool, float] | None = None

# Provider notification started when the kill switch stops a print. The later
# MQTT print-complete callback awaits this task and only sends its regular
# provider notification when the immediate attempt failed.
_kill_switch_notification_tasks: dict[int, asyncio.Task[bool]] = {}

# HMS faults already notified, with when each was last seen:
# {printer_id: {fault key: timestamp}}. Tracked per fault, not per printer: a
# fault that flickers beside a held notice was forgotten on every gap and
# notified on every return (#3226). The window is long because the measured
# gaps reach 64 s.
_notified_hms_errors: dict[int, dict[str, float]] = {}
_HMS_CLEAR_GRACE_SECONDS = 600.0
# The print state each printer was last seen in, and the faults recorded before
# it last changed, which are forgotten as soon as they are gone (see
# _take_new_hms_faults).
_hms_print_state: dict[int, str] = {}
_hms_forget_when_gone: dict[int, set[str]] = {}

# Track timelapse file baselines at print start: {printer_id: set of video filenames}
# Used for snapshot-diff detection at print completion
_timelapse_baselines: dict[int, set[str]] = {}
# Printers whose baseline above was taken off a card that could not be read,
# so it is empty without the card being empty (#3412).
_timelapse_baselines_unread: set[int] = set()
# Each video's size, for printers whose baseline above was read during the
# print rather than at its start (#3788): such a reading can hold the print's
# own video, still being written, which then counts as new once it has grown.
_timelapse_baseline_sizes: dict[int, dict[str, int]] = {}

# Track printers waiting for bed to cool after print completion.
# Event-driven: fires when bed_temper arrives via MQTT below threshold.
# {printer_id: {"threshold": float, "filename": str, "registered_at": float}}
_bed_cool_waiters: dict[int, dict] = {}

# Track printers where the user explicitly stopped the print from the queue UI.
# When on_print_complete fires with status "failed" for these printers we treat it
# as "cancelled" (stopped by user) so the correct notification email is sent.
_user_stopped_printers: set[int] = set()
# When the last such stop was sent, per printer (time.monotonic()). Unlike the
# mark above, completion does not discard it, so the print-start watchdog can
# tell a stop of its own job, sent after its print command, from a refusal
# (#3886), whenever it reads it.
_user_stop_sent_at: dict[int, float] = {}


def user_stop_sent_at(printer_id: int) -> float | None:
    """When a stop from Bambuddy was last sent to *printer_id*, if ever (time.monotonic())."""
    return _user_stop_sent_at.get(printer_id)


# Printers whose running print the kill switch stopped. Their completion is a
# cancel with the reason "killSwitch", not the "failed" the printer reports.
_kill_switch_stopped: set[int] = set()

# Offline-notification edge state (#1752): fire `on_printer_offline` exactly
# once when a printer transitions connected → disconnected. `_printer_last_connected`
# holds the previous observation so we only fire on the True → False edge (a
# False → False repeat doesn't notify; an initial False at startup doesn't
# notify either, since there's no prior True). `_printer_offline_notify_tasks`
# holds the per-printer pending asyncio task that fires the notification
# after a debounce window — cancelled if the printer reconnects before the
# window elapses, so transient MQTT blips don't flood the user.
_printer_last_connected: dict[int, bool] = {}
# Printers whose relay offline event went out, so the reconnect publishes the
# matching online event and a blip shorter than the debounce publishes neither.
_printer_offline_published: set[int] = set()
_printer_offline_notify_tasks: dict[int, asyncio.Task] = {}
# Debounce: a printer must stay offline this long before we notify. Sized
# against the staleness path (`bambu_mqtt.py::STALE_RECONNECT_COOLDOWN = 30s`)
# so a single stale-trigger cooldown isn't enough to fire — only a real
# offline that survives one reconnect attempt notifies.
_PRINTER_OFFLINE_NOTIFY_DEBOUNCE_SECONDS = 60.0


# HMS short-code → failure_reason key. Used by _dispatch_archive_update
# when status="failed" to label the print's failure_reason in archives.
#
# Earlier code matched on `module` alone (e.g. "any module 0x0C HMS → Layer shift"),
# which is wrong on two counts:
#   1. Real layer-shift codes live in module 0x03 (see Bambu wiki), not 0x0C.
#   2. Module 0x0C is "Motion Controller" — broad category that also covers cameras
#      and visual markers, AND the H2D firmware emits a 0x0C HMS (0C00_001B, not in
#      the public wiki) as part of its user-cancel sequence. Matching on the module
#      alone caused user-cancellations to be archived as "Layer shift" failures.
# We now match by full short code only — anything not in this map leaves
# failure_reason=None rather than guessing.
# Values are the canonical camelCase failure-reason keys, NOT display labels
# (issue #2974). The vocabulary is enforced on writes by
# ``_FAILURE_REASON_KEYS`` in ``api/routes/print_log.py`` and rendered through
# ``t('editArchive.failureReasons.<key>')`` on both the archive editor and the
# Statistics breakdown. Storing a label here instead put a second spelling of
# the same cause into one column: the Failure Analysis widget groups on the raw
# value, so a print the backend classified and an identical one a user
# classified counted as two different reasons, and the label form could never
# be translated because there was no key for ``t()`` to resolve.
_HMS_FAILURE_REASONS: dict[str, str] = {
    # Layer shift / step loss
    "0300_4057": "layerShift",
    "0300_4068": "layerShift",
    "0300_800C": "layerShift",
    # Filament runout (printer-side & per-AMS-slot)
    "0300_8004": "filamentRunout",
    "0700_8011": "filamentRunout",
    "0701_8011": "filamentRunout",
    "0702_8011": "filamentRunout",
    "0703_8011": "filamentRunout",
    "0704_8011": "filamentRunout",
    "0705_8011": "filamentRunout",
    "0706_8011": "filamentRunout",
    "0707_8011": "filamentRunout",
    "07FF_8011": "filamentRunout",
    # Clogged nozzle / extruder
    "0300_4006": "cloggedNozzle",
    "0300_8016": "cloggedNozzle",
    "0300_801C": "cloggedNozzle",
    "0700_8003": "cloggedNozzle",
    "0700_8007": "cloggedNozzle",
    "0700_8013": "cloggedNozzle",
    "0701_8003": "cloggedNozzle",
    "0701_8007": "cloggedNozzle",
    "0701_8013": "cloggedNozzle",
    "0702_8003": "cloggedNozzle",
    # AI print monitoring — spaghetti / the model coming off the plate.
    # `spaghettiDetached` is a key the archive editor already offers for this
    # failure mode, not a new one, so a derived reason opens the dropdown on
    # that option rather than blank — and survives the next save, which clears
    # any value the editor does not recognise.
    #
    # A module-0x0C row is safe here despite the warning above: that warning is
    # about matching on the module alone, and 0C00_8042 is a full short code
    # with a documented meaning ("The AI print monitor has detected a spaghetti
    # defect", hms_errors.py). The H2D cancel echo is 0C00_001B, so the two
    # cannot collide.
    #
    # 0300_8003's own text ends "before continuing your print", but on an X2D
    # it arrives with the print already paused, offering only
    # RESUME_PRINTING_DEFECTS / STOP_PRINTING — a halt waiting on the user.
    #
    # Two neighbours are left out on purpose, so this does not get re-derived:
    #   * 0C00_C004 "Possible spaghetti failure was detected." — "possible"
    #     reads as a warning about a print that is still running, not a halt.
    #   * 0300_800A is AI monitoring too, but it reports a filament pile-up in
    #     the waste chute. That is not the print failing.
    #
    # That line is drawn from the text, not from `severity`, because severity
    # cannot draw it: 0300_8003 reaches us through `print_error`, a bare
    # module/error word with no level in it, and bambu_mqtt.py gives every
    # print_error entry a flat severity=3. Matching on the short code alone is
    # the right shape for derive_failure_reason, not an omission.
    "0300_8003": "spaghettiDetached",
    "0C00_8042": "spaghettiDetached",
}


def _hms_short_code(attr: int, code: int | str) -> str:
    """Build the canonical "MMMM_CCCC" HMS short code from raw attr/code values."""
    if isinstance(code, str):
        code_int = int(code.replace("0x", ""), 16) if code else 0
    else:
        code_int = int(code or 0)
    attr_int = int(attr or 0)
    return f"{(attr_int >> 16) & 0xFFFF:04X}_{code_int & 0xFFFF:04X}"


def derive_failure_reason(status: str, hms_errors: list[dict] | None) -> str | None:
    """Derive the failure_reason key for an archived print.

    Returns "userCancelled" for cancelled/aborted prints; for failed prints,
    returns the first matching key from _HMS_FAILURE_REASONS, or None when
    no HMS code matches (don't guess — null is honest). The keys are the
    archive editor's vocabulary (_FAILURE_REASON_KEYS in print_log.py) and are
    translated at render time.
    """
    if status in ("aborted", "cancelled"):
        return "userCancelled"
    if status != "failed":
        return None
    for err in hms_errors or []:
        short_code = _hms_short_code(err.get("attr", 0), err.get("code", 0))
        if short_code in _HMS_FAILURE_REASONS:
            return _HMS_FAILURE_REASONS[short_code]
    return None


# Track created_by_id for expected prints so the user email can be sent even when
# the archive itself doesn't have created_by_id set (e.g. library-file-based prints).
# {(printer_id, filename): created_by_id}
_expected_print_creators: dict[tuple[int, str], int] = {}

# Per-printer dedup for unknown_tag WS broadcasts. Keyed by
# (ams_id, tray_id) -> (tag_uid, tray_uuid); we only re-broadcast when the
# tag tuple changes for the slot. Cleared when the slot is reported empty
# so remove + reinsert reliably re-prompts the UI.
_unknown_tag_last_broadcast: dict[int, dict[tuple[int, int], tuple[str, str]]] = {}


async def _broadcast_unknown_tag(
    *,
    printer_id: int,
    ams_id: int,
    tray_id: int,
    tag_uid: str,
    tray_uuid: str,
    tray_type: str | None = None,
    tray_color: str | None = None,
    tray_sub_brands: str | None = None,
    tray_count: int | None = None,
    candidate_spool_ids: list[int] | None = None,
    tray_info_idx: str | None = None,
) -> None:
    """Broadcast unknown_tag, deduped so repeated MQTT pushes for the same slot+tag don't spam the UI.

    ``candidate_spool_ids`` lists the untagged spools that match the tag when
    the matcher would not choose between them (#3658), so the prompt can ask
    which one it is.
    """
    _logger = logging.getLogger(__name__)
    slot_key = (ams_id, tray_id)
    tag_key = (tag_uid or "", tray_uuid or "")
    per_printer = _unknown_tag_last_broadcast.setdefault(printer_id, {})
    if per_printer.get(slot_key) == tag_key:
        _logger.debug(
            "unknown_tag deduped for printer=%d AMS=%d slot=%d tag=%s",
            printer_id,
            ams_id,
            tray_id,
            tag_key[0][:8] or tag_key[1][:8] or "(none)",
        )
        return
    _logger.info(
        "unknown_tag broadcast: printer=%d AMS=%d slot=%d type=%r color=%r tag=%s",
        printer_id,
        ams_id,
        tray_id,
        tray_type,
        tray_color,
        tag_key[0][:8] or tag_key[1][:8] or "(none)",
    )
    # Broadcast first; only commit the dedup if the WS write succeeds.
    # If broadcast raises, the next MQTT push retries instead of being
    # permanently silenced by a poisoned dedup entry.
    await ws_manager.broadcast(
        {
            "type": "unknown_tag",
            "printer_id": printer_id,
            "ams_id": ams_id,
            "tray_id": tray_id,
            "tag_uid": tag_uid,
            "tray_uuid": tray_uuid,
            "tray_type": tray_type,
            "tray_color": tray_color,
            "tray_sub_brands": tray_sub_brands,
            "tray_count": tray_count,
            "candidate_spool_ids": candidate_spool_ids or [],
            "tray_info_idx": tray_info_idx,
        }
    )
    per_printer[slot_key] = tag_key


def _clear_unknown_tag_dedup(printer_id: int, ams_id: int, tray_id: int) -> None:
    """Drop the cached last-broadcast tag for a slot (called when slot reports empty or gets matched)."""
    per_printer = _unknown_tag_last_broadcast.get(printer_id)
    if per_printer is None:
        return
    per_printer.pop((ams_id, tray_id), None)


# TTL for expected-print entries: evict registrations older than this to prevent
# unbounded growth when a print is registered but never starts (e.g. printer
# disconnect, app restart, print started from the printer panel).
_EXPECTED_PRINT_TTL_SECONDS: int = 2 * 60 * 60  # 2 hours

# Registration timestamps used for TTL eviction: {(printer_id, filename): monotonic_time}
_expected_print_registered_at: dict[tuple[int, str], float] = {}

# Cleanup loop interval
_EXPECTED_PRINT_CLEANUP_INTERVAL: int = 15 * 60  # 15 minutes
_expected_prints_cleanup_task: asyncio.Task | None = None

_ACTIVE_PRINT_STATES: set[str] = {"RUNNING", "PRINTING", "PAUSE"}


def _build_status_print_keys(printer_id: int, state: PrinterState) -> list[tuple[int, str]]:
    """Build filename keys for matching a printer status update to Bambuddy-owned jobs."""

    possible_keys: list[tuple[int, str]] = []
    filename = (state.gcode_file or state.current_print or "").strip()
    subtask_name = (state.subtask_name or "").strip()

    if subtask_name:
        possible_keys.append((printer_id, subtask_name))
        possible_keys.append((printer_id, f"{subtask_name}.3mf"))
        possible_keys.append((printer_id, f"{subtask_name}.gcode.3mf"))

    if filename:
        base_name = filename.rsplit("/", 1)[-1]
        if base_name.endswith(".gcode.3mf"):
            root_name = base_name[: -len(".gcode.3mf")]
            possible_keys.append((printer_id, root_name))
            possible_keys.append((printer_id, base_name))
            possible_keys.append((printer_id, f"{root_name}.gcode"))
            possible_keys.append((printer_id, f"{root_name}.3mf"))
        elif base_name.endswith(".3mf"):
            root_name = base_name[: -len(".3mf")]
            possible_keys.append((printer_id, root_name))
            possible_keys.append((printer_id, base_name))
        elif base_name.endswith(".gcode"):
            root_name = base_name[: -len(".gcode")]
            possible_keys.append((printer_id, root_name))
            possible_keys.append((printer_id, f"{root_name}.3mf"))
            possible_keys.append((printer_id, base_name))
        else:
            possible_keys.append((printer_id, base_name))
            possible_keys.append((printer_id, f"{base_name}.3mf"))

    return possible_keys


async def _print_user_id_if_still_there(db, print_user: dict | None) -> int | None:
    """The id of who started the print, unless that user has been deleted since.

    Deleting a user forgets them in printer_manager, but a print that ended a
    moment before still holds them.
    """
    if not print_user or print_user.get("user_id") is None:
        return None
    from backend.app.models.user import User

    return await db.scalar(select(User.id).where(User.id == print_user["user_id"]))


def _is_bambuddy_authorized_print_in_memory(printer_id: int, state: PrinterState) -> bool:
    """Check the cheap, process-local print ownership signals."""

    if printer_manager.get_current_print_user(printer_id):
        return True

    return any(
        key in _expected_prints or _active_prints.get(key) in _owned_print_archive_ids
        for key in _build_status_print_keys(printer_id, state)
    )


def _reported_print_names(printer_id: int, state: PrinterState) -> set[str]:
    """The names the printer reports for its print, as it echoes them (spaces become underscores)."""
    return {_normalise_subtask_name(name) for _pid, name in _build_status_print_keys(printer_id, state)} - {""}


async def _printing_archive_without_job_id(
    db, printer_id: int, reported: set[str], *, dispatched_only: bool, live_only: bool = False
):
    """The newest printing archive on ``printer_id`` of a print that reported no job id, under a reported name.

    An archive with a real id of its own is a print that reported one: a "0"
    print is not it, even under the same name (one whose completion was missed
    would otherwise cover it). ``dispatched_only`` keeps to archives carrying
    Bambuddy's dispatch marker; ``live_only`` leaves out deleted ones.
    """
    from backend.app.models.archive import PrintArchive

    query = select(PrintArchive).where(
        PrintArchive.printer_id == printer_id,
        PrintArchive.status == "printing",
        or_(PrintArchive.subtask_id.is_(None), PrintArchive.subtask_id.in_(("", "0"))),
    )
    if dispatched_only:
        query = query.where(or_(PrintArchive.billing_run_id.is_not(None), PrintArchive.created_by_id.is_not(None)))
    if live_only:
        query = query.where(PrintArchive.deleted_at.is_(None))
    archives = await db.execute(query.order_by(PrintArchive.created_at.desc()))
    return next((a for a in archives.scalars() if _archive_name_forms(a) & reported), None)


async def running_print_archive(db, printer_id: int, state: PrinterState, *, printing_only: bool, by_name: bool):
    """The archive of the print running on ``printer_id``, or None (#3327).

    By the print's subtask_id first, which the firmware mints per print; with
    ``printing_only`` only an archive that is still printing (a leftover row of
    a completion never seen must not stand in for another job). A print
    started outside the cloud (Bambu Studio over LAN, Handy, the printer's
    screen) reports subtask_id "0", which links it to nothing: the archive
    Bambuddy bound to the running print comes next, the one completion charges
    and photographs. A restart forgets that binding and rebinds only Bambuddy's
    own prints, so with ``by_name`` a "0" print last falls back to its printing
    archive under the name the printer reports. That can be an earlier run of
    the same name whose completion was missed while Bambuddy was down: good
    enough for a plate label or a cover, not for which objects skip-objects
    offers, so those callers leave it off. None until the archive exists, and
    never a deleted one.
    """
    from backend.app.models.archive import PrintArchive
    from backend.app.services.print_log import open_run_on_printer

    subtask_id = str(getattr(state, "subtask_id", "") or "").strip()
    if subtask_id not in ("", "0"):
        # The run open on the printer for this job: the archive row is shared
        # by every plate of it, its printer and job id the latest start's.
        run = await open_run_on_printer(db, printer_id, subtask_id=subtask_id)
        if run is not None and run.archive_id is not None:
            archive = await db.scalar(
                select(PrintArchive).where(PrintArchive.id == run.archive_id, PrintArchive.deleted_at.is_(None))
            )
            if archive is not None:
                return archive
        query = select(PrintArchive).where(
            PrintArchive.printer_id == printer_id,
            PrintArchive.subtask_id == subtask_id,
            PrintArchive.deleted_at.is_(None),
        )
        if printing_only:
            query = query.where(PrintArchive.status == "printing")
        archive = await db.scalar(query.order_by(PrintArchive.created_at.desc()).limit(1))
        if archive is not None:
            return archive

    bound = next(
        (_active_prints[key] for key in _build_status_print_keys(printer_id, state) if key in _active_prints),
        None,
    )
    if bound is not None:
        return await db.scalar(select(PrintArchive).where(PrintArchive.id == bound, PrintArchive.deleted_at.is_(None)))
    if not by_name or subtask_id != "0":
        return None
    reported = _reported_print_names(printer_id, state)
    if not reported:
        return None
    return await _printing_archive_without_job_id(db, printer_id, reported, dispatched_only=False, live_only=True)


def _bind_active_print(
    printer_id: int,
    archive_id: int,
    archive_filename: str | None,
    filename: str | None = None,
    subtask_name: str | None = None,
) -> None:
    """Track a running print under every name its completion may report.

    One set for every path that binds a print (new archive, expected print,
    restart resume, fallback): the archive's file name, the name the printer
    reported, and the subtask with and without ``.3mf``. Paths that registered
    fewer names lost the bound archive at completion, and with it the plate
    restore's height (#3240), whenever MQTT reported a name they had left out.
    """
    for name in {archive_filename, filename, f"{subtask_name}.3mf" if subtask_name else None, subtask_name}:
        if name:
            _active_prints[(printer_id, name)] = archive_id


async def _archive_of_open_run(printer_id: int, subtask_id: str | None = None) -> int | None:
    """The archive of the run open on the printer, if it is still there.
    With ``subtask_id``, only a run of that job."""
    try:
        from backend.app.models.archive import PrintArchive
        from backend.app.services.print_log import open_run_on_printer

        async with async_session() as db:
            run = await open_run_on_printer(db, printer_id, subtask_id=subtask_id)
            if run is None or run.archive_id is None:
                return None
            return await db.scalar(
                select(PrintArchive.id).where(PrintArchive.id == run.archive_id, PrintArchive.deleted_at.is_(None))
            )
    except Exception as e:
        logging.getLogger(__name__).warning("[RUN] Could not read the open run of printer %s: %s", printer_id, e)
        return None


async def _announce_discarded_runs(discarded, printer_id: int) -> None:
    """Publish the runs ``discard_open_runs`` dropped (archive redesign):
    each announced by run/started, now gone without an end."""
    if not discarded:
        return
    try:
        from backend.app.models.printer import Printer

        async with async_session() as db:
            printer = (
                await db.execute(select(Printer.name, Printer.serial_number).where(Printer.id == printer_id))
            ).first()
        if printer is not None:
            for run in discarded:
                await mqtt_relay.on_run_discarded(run, printer.serial_number, printer.name)
    except Exception as e:
        logging.getLogger(__name__).debug("[RUN] Could not announce discarded runs on printer %s: %s", printer_id, e)


async def _publish_run_completed(run_id: int | None, printer_id: int) -> None:
    """Publish the run a print's end just wrote on the MQTT relay (archive
    redesign); nothing without one. Never in the way of the completion."""
    if run_id is None:
        return
    try:
        from backend.app.models.archive import PrintArchive
        from backend.app.models.print_log import PrintLogEntry
        from backend.app.models.printer import Printer

        async with async_session() as db:
            run = await db.get(PrintLogEntry, run_id)
            printer = (
                await db.execute(select(Printer.name, Printer.serial_number).where(Printer.id == printer_id))
            ).first()
            archive = await db.get(PrintArchive, run.archive_id) if run is not None and run.archive_id else None
        if run is not None and printer is not None:
            await mqtt_relay.on_run_completed(run, archive, printer.serial_number, printer.name)
    except Exception as e:
        logging.getLogger(__name__).debug("[RUN] Could not publish the end of run %s: %s", run_id, e)


async def _run_readers(db, owner_id: int | None) -> set[int] | None:
    """Who may load a run of an archive owned by ``owner_id``, as
    ``GET /archives/{id}/runs`` lets them: the archive's owner and anyone who
    may read everyone's archives. None (everyone on the printer) with auth off."""
    from sqlalchemy.orm import selectinload

    from backend.app.core.auth import is_auth_enabled
    from backend.app.core.permissions import Permission
    from backend.app.models.user import User

    if not await is_auth_enabled(db):
        return None
    users = (await db.execute(select(User).options(selectinload(User.groups)).where(User.is_active))).scalars().all()
    return {
        u.id
        for u in users
        if u.has_permission(Permission.ARCHIVES_READ_ALL.value)
        or (u.id == owner_id and u.has_permission(Permission.ARCHIVES_READ_OWN.value))
    }


async def _run_reader_keys(db, readers: set[int]) -> set[int]:
    """The API keys that may load a run ``readers`` may: a key acts as its
    owner, and one without an owner reads every archive."""
    from backend.app.core.auth import usable_api_key_prefix
    from backend.app.models.api_key import APIKey

    keys = (await db.execute(select(APIKey).where(APIKey.can_read_status))).scalars().all()
    return {
        k.id
        for k in keys
        if (k.user_id is None or k.user_id in readers) and await usable_api_key_prefix(db, k.id) is not None
    }


async def _announce_run_completed(run_id: int | None, printer_id: int) -> None:
    """Tell the run's readers which run a print's end wrote (#3578); nothing
    without one. Never in the way of the completion."""
    if run_id is None:
        return
    try:
        from backend.app.models.archive import PrintArchive
        from backend.app.models.print_log import PrintLogEntry

        async with async_session() as db:
            run = await db.get(PrintLogEntry, run_id)
            archive = await db.get(PrintArchive, run.archive_id) if run is not None and run.archive_id else None
            if archive is None or archive.deleted_at is not None:
                return
            readers = await _run_readers(db, archive.created_by_id)
            keys = await _run_reader_keys(db, readers) if readers is not None else set()
        await ws_manager.send_run_completed(printer_id, archive.id, run.id, readers, keys)
    except Exception as e:
        logging.getLogger(__name__).warning("[RUN] Could not announce the end of run %s: %s", run_id, e)


async def _open_run_for(archive_id: int, printer_id: int, subtask_id: str | None = None) -> None:
    """Write the run of the print that just started on the archive (archive
    redesign). In a session of its own and never in the way of the print
    start: until its readers move over, the archive still carries the print.
    The archive's start must be committed before. ``subtask_id`` is the
    printer's job, which finds the run again at a resume."""
    try:
        from backend.app.models.archive import PrintArchive
        from backend.app.models.printer import Printer
        from backend.app.services.print_log import open_run, open_run_on_printer, run_snapshot

        async with async_session() as db:
            archive = await db.get(PrintArchive, archive_id)
            if archive is None:
                return
            printer = (
                await db.execute(select(Printer.name, Printer.serial_number).where(Printer.id == printer_id))
            ).first()
            printer_name = printer.name if printer is not None else None
            already = await open_run_on_printer(db, printer_id)
            before = run_snapshot(already) if already is not None else None
            run = await open_run(
                db,
                archive,
                printer_id=printer_id,
                printer_name=printer_name,
                plate_id=_print_plate_ids.get((printer_id, archive_id)),
                subtask_id=subtask_id,
            )
            await db.commit()
        # Once per print: a resume or a repeated start finds the run it opened.
        # A new one replaced the run still open there (open_run): that one's
        # print ended unseen.
        # Compared by start too: SQLite can give the new run the id of the one
        # it replaced.
        replaced = (
            run is not None and before is not None and (before.id != run.id or before.started_at != run.started_at)
        )
        if run is not None and printer is not None and (before is None or replaced):
            if replaced:
                await _announce_discarded_runs([before], printer_id)
            try:
                await mqtt_relay.on_run_started(run, archive, printer.serial_number, printer_name)
            except Exception:
                pass  # Don't fail the print start if MQTT fails
    except Exception as e:
        logging.getLogger(__name__).warning("[RUN] Could not open the run of archive %s: %s", archive_id, e)


async def _drop_replaced_plate_videos(
    db, archive_id: int, plate_id: int | None, stale_relpath: str | None, logger: logging.Logger
) -> None:
    """Delete the videos a reprint of a plate replaces: ``stale_relpath``, the
    one the archive showed (when print start judged it this plate's), and
    those of the archive's earlier runs of the same plate. A plate keeps one
    video, as when the archive held the only one; another plate's stays. The
    runs that held them lose them. Commits."""
    from backend.app.models.print_log import INCLUDE_OPEN_RUNS, PrintLogEntry
    from backend.app.utils.safe_path import PathTraversalError, safe_join_under

    runs = select(PrintLogEntry).where(
        PrintLogEntry.archive_id == archive_id, PrintLogEntry.timelapse_path.is_not(None)
    )
    with_video = list(await db.scalars(runs.execution_options(**{INCLUDE_OPEN_RUNS: True})))
    paths = {stale_relpath} if stale_relpath else set()
    if plate_id is not None:
        paths |= {r.timelapse_path for r in with_video if r.plate_id == plate_id}
        # A video another plate's run holds is that plate's.
        paths -= {r.timelapse_path for r in with_video if r.plate_id is not None and r.plate_id != plate_id}
    if not paths:
        return
    for run in with_video:
        if run.timelapse_path in paths:
            run.timelapse_path = None
    await db.commit()
    for relpath in sorted(p for p in paths if p):
        try:
            stale_path = safe_join_under(app_settings.base_dir, relpath, http=False)
            if stale_path.is_file():
                stale_path.unlink()
                logger.info("Deleted stale timelapse %s on reprint of archive %s", relpath, archive_id)
        except (OSError, PathTraversalError) as e:
            logger.warning("Failed to delete stale timelapse %s on reprint: %s", relpath, e)


def _mark_owned_if_dispatched(archive) -> None:
    """Remember a running print's archive as Bambuddy's when it carries a
    dispatch marker Bambuddy writes itself: ``billing_run_id`` (minted per
    dispatch in the scheduler) or ``created_by_id`` (from the queue item)."""
    if archive.billing_run_id is not None or archive.created_by_id is not None:
        _owned_print_archive_ids.add(archive.id)


async def _is_printer_kill_switch_enabled_cached() -> bool:
    """Return the kill-switch setting without querying on every MQTT frame."""

    global _kill_switch_setting_cache

    now = time.monotonic()
    if _kill_switch_setting_cache is not None:
        enabled, expires_at = _kill_switch_setting_cache
        if now < expires_at:
            return enabled

    async with async_session() as db:
        from backend.app.services.finance_budget import is_printer_kill_switch_enabled

        enabled = await is_printer_kill_switch_enabled(db)

    _kill_switch_setting_cache = (enabled, now + _KILL_SWITCH_SETTING_CACHE_TTL_SECONDS)
    return enabled


async def _is_bambuddy_authorized_print(printer_id: int, state: PrinterState, db) -> bool | None:
    """Resolve whether the current print was started by Bambuddy.

    ``None`` means identity is not yet safe to decide. The kill switch must
    defer in that case: stopping a print is irreversible, and the first status
    frames after a restart may arrive before all subtask fields are populated.
    """

    if _is_bambuddy_authorized_print_in_memory(printer_id, state):
        return True

    # The printer's built-in calibration runs (Bambuddy's Calibrate, the
    # printer's screen) play gcode from its read-only system partition, where no
    # user file can be. Only that path counts: a calibration *name* proves
    # nothing, since Bambu Studio's pressure-advance print reports a user-style
    # path, and any print can be given that name.
    if str(getattr(state, "gcode_file", "") or "").startswith("/usr/"):
        return True
    # A1, A1 Mini, P1 and A2L report the same calibration as a bare file name,
    # which nothing distinguishes from a user's file given that name, so it is
    # not exempt: with the kill switch on, calibrate on those printers with the
    # switch off.

    possible_keys = _build_status_print_keys(printer_id, state)

    # In-memory ownership is lost on every Bambuddy restart, so fall back to what
    # is on disk. subtask_id is minted per print and pins the answer to the job
    # actually running, rather than to an unrelated one that reuses a filename.
    raw_subtask_id = getattr(state, "subtask_id", None)
    subtask_id = str(raw_subtask_id).strip() if raw_subtask_id is not None else ""
    if subtask_id == "":
        # Not reported yet: the first frames after a restart can lack it. A
        # print started from the printer's own print history never reports one
        # (#3957), so once the grace period is over it is decided like "0", a
        # print started outside the cloud.
        now = time.monotonic()
        first_seen = _empty_subtask_id_since.setdefault(printer_id, now)
        if now - first_seen < _KILL_SWITCH_EMPTY_SUBTASK_ID_GRACE_SECONDS:
            return None
        subtask_id = "0"
    else:
        _empty_subtask_id_since.pop(printer_id, None)

    from backend.app.models.archive import PrintArchive

    if subtask_id == "0":
        # A print started outside the cloud from Bambu Studio, Handy or the
        # printer's screen reports "0", so there is no id to match: one of
        # Bambuddy's printing archives on this printer under the name the
        # printer reports, compared as the printer echoes names (spaces become
        # underscores). Nothing reported to compare yet: wait.
        reported = _reported_print_names(printer_id, state)
        if not reported:
            return None
        archive = await _printing_archive_without_job_id(db, printer_id, reported, dispatched_only=True)
    else:
        from backend.app.services.print_log import open_run_on_printer

        # This job's run open on the printer: the archive is shared by every
        # plate of it, and its status, printer and job id are the latest
        # start's, which may be another printer's.
        run = await open_run_on_printer(db, printer_id, subtask_id=subtask_id)
        archive = await db.get(PrintArchive, run.archive_id) if run is not None and run.archive_id else None
        if archive is None:
            result = await db.execute(
                select(PrintArchive)
                .where(
                    PrintArchive.printer_id == printer_id,
                    PrintArchive.status == "printing",
                    PrintArchive.subtask_id == subtask_id,
                )
                .order_by(PrintArchive.created_at.desc())
                .limit(1)
            )
            archive = result.scalar_one_or_none()

    # An archive row on its own proves nothing: `on_print_start` archives every
    # print it observes, including ones started from Bambu Studio or Handy, and
    # stamps them with the same status and subtask_id. Authorizing on its mere
    # existence would disable the kill switch the moment the 3MF finishes
    # downloading. Only a dispatch marker Bambuddy writes itself counts —
    # `billing_run_id` (minted per dispatch in the scheduler) or `created_by_id`
    # (carried over from the queue item that started it).
    if archive is not None and (archive.billing_run_id is not None or archive.created_by_id is not None):
        # Rehydrate the fast in-memory path for subsequent status frames. Include
        # both the archive filename and every normalized key reported by MQTT.
        _owned_print_archive_ids.add(archive.id)
        _active_prints[(printer_id, archive.filename)] = archive.id
        for key in possible_keys:
            _active_prints[key] = archive.id
        return True

    # No dispatch marker. Before calling this someone else's print, check whether
    # Bambuddy has a job of its own running on this printer: a library-file
    # dispatch has no archive at send time, and an archive created seconds later
    # by `on_print_start` carries neither marker. The queue row, which the
    # scheduler commits to status="printing" before the MQTT send, is the one
    # durable record every Bambuddy print has. It cannot be tied to this
    # subtask_id, so it is grounds to defer, never to authorize — stopping a
    # print is irreversible, and refusing to act costs nothing but a log line.
    from backend.app.models.print_queue import PrintQueueItem

    dispatched_here = await db.scalar(
        select(PrintQueueItem.id)
        .where(
            PrintQueueItem.printer_id == printer_id,
            PrintQueueItem.status == "printing",
        )
        .limit(1)
    )
    if dispatched_here is not None:
        return None

    return False


async def _send_kill_switch_provider_notification(
    printer_id: int,
    printer_name: str,
    data: dict,
) -> bool:
    """Send the immediate print-stopped provider notification.

    Returning a success flag lets the normal MQTT completion path retry when
    this early notification could not be delivered.
    """

    logger = logging.getLogger(__name__)
    try:
        async with async_session() as db:
            from backend.app.services.print_log import open_run_on_printer

            # The print it stopped, for {archive_id} / {run_id} / {submitted_by}:
            # the completion that would name them skips its notification after
            # this one.
            run = await open_run_on_printer(db, printer_id)
            await notification_service.on_print_complete(
                printer_id,
                printer_name,
                "stopped",
                data,
                db,
                archive_data=(
                    {"archive_id": run.archive_id, "run_id": run.id, "created_by_id": run.created_by_id}
                    if run is not None
                    else None
                ),
            )
        return True
    except Exception as e:
        logger.warning(
            "[KILL SWITCH] Immediate provider notification failed for printer %s: %s",
            printer_id,
            e,
        )
        return False


async def _kill_switch_notification_already_sent(task: asyncio.Task[bool] | None) -> bool:
    """Wait for an immediate kill-switch notification, if one was scheduled."""

    if task is None:
        return False
    try:
        return await task
    except Exception as e:
        logging.getLogger(__name__).warning("[KILL SWITCH] Notification task failed: %s", e)
        return False


async def _run_needs_energy_start(archive, printer_id: int, db) -> bool:
    """At a resume: whether the print's run still lacks its energy start
    reading. The archive's may be an earlier print's. Commits a reading
    found on the archive for this run onto it."""
    try:
        from backend.app.services.print_log import run_needs_energy_start

        needs = await run_needs_energy_start(db, archive, printer_id=printer_id)
        await db.commit()
        return needs
    except Exception as e:
        logging.getLogger(__name__).warning("[RUN] Energy start of archive %s's run not checked: %s", archive.id, e)
        return archive.energy_start_kwh is None


async def _record_energy_start(archive, printer_id: int, db, *, context: str = "") -> bool:
    """Capture the smart plug lifetime counter on the archive at print start.

    Persists `energy_start_kwh` on the archive row (#941) so per-print energy
    tracking survives a backend restart mid-print. The print-end handler reads
    this value back from the DB and computes the delta against the current
    plug counter.
    """
    _logger = logging.getLogger(__name__)
    try:
        candidates = await energy_plug_candidates(db, printer_id)
        if not candidates:
            _logger.info("[ENERGY] No smart plug for printer %s (archive %s)", printer_id, archive.id)
            return False
        selected = await select_energy_reading(candidates, _get_plug_energy, db)
        if selected is None:
            # Naming the plugs matters here: with several linked to one printer
            # this is the difference between "the meter is offline" and "you
            # linked only accessories" (#2859).
            _logger.warning(
                "[ENERGY] No plug on printer %s reports a lifetime energy counter for archive %s (tried: %s)",
                printer_id,
                archive.id,
                ", ".join(plug.name for plug in candidates),
            )
            return False
        plug, energy = selected
        archive.energy_start_kwh = float(energy["total"])
        # With the plug's snapshots, what lets the cost follow the price over
        # the print rather than take the price at its end (#1251). A price that
        # can't be had must not cost the print its energy reading.
        archive.energy_start_at = utcnow_naive()
        archive.energy_start_plug_id = plug.id
        try:
            from backend.app.services.energy_price import current_price

            archive.energy_start_price = await current_price(db)
        except Exception as e:
            _logger.warning("[ENERGY] Could not read the electricity price for archive %s: %s", archive.id, e)
            archive.energy_start_price = None
        try:
            from backend.app.services.print_log import mirror_energy_start

            await mirror_energy_start(db, archive, printer_id=printer_id)
        except Exception as e:
            _logger.warning("[RUN] Energy start not copied onto the run of archive %s: %s", archive.id, e)
        await db.commit()
        _logger.info(
            "[ENERGY] Recorded starting energy%s for archive %s from plug '%s': %s kWh",
            f" ({context})" if context else "",
            archive.id,
            plug.name,
            energy["total"],
        )
        return True
    except Exception as e:
        _logger.warning("[ENERGY] Failed to record starting energy for archive %s: %s", archive.id, e)
        return False


def forget_print_creator(user_id: int) -> None:
    """The print-start emails of a deleted user's jobs go to nobody, not to
    whoever is given the id next (SQLite reuses it)."""
    for key in [key for key, creator in _expected_print_creators.items() if creator == user_id]:
        del _expected_print_creators[key]


async def forget_printer(printer_id: int) -> None:
    """Drop what is kept for a deleted printer's id, here and in the services.

    SQLite used to give the id to the next printer created, which inherited it
    all: the running print's owner (its prints passed the kill switch and were
    billed to that user), the plate-clear gate, pending and suppressed
    notifications, the camera feed, the plate references. Ids are no longer
    reused (AUTOINCREMENT), but nothing kept for a printer that is gone should
    stay. Called after the delete is committed, and again by work that was in
    flight and wrote state back.
    Every printer-keyed map of this module is listed here or, with the reason,
    in tests/unit/test_forget_printer.py.
    """
    from backend.app.api.routes import camera
    from backend.app.services import (
        bambu_ftp,
        kprofile_drift,
        layer_timelapse,
        plate_changer,
        plate_clear,
        plate_detection,
        print_dispatch_context,
        usage_tracker,
    )
    from backend.app.services.notify_live_activities import notify_live_activities
    from backend.app.services.obico_detection import obico_detection_service
    from backend.app.services.printer_file_cache import printer_file_cache

    # Keyed (printer_id, filename). The archive-keyed maps of those prints go too.
    archive_ids = set()
    for tracked in (_active_prints, _expected_prints):
        for key in [key for key in tracked if key[0] == printer_id]:
            archive_ids.add(tracked.pop(key))
    for archive_id in archive_ids:
        _owned_print_archive_ids.discard(archive_id)
    for registered in (_print_ams_mappings, _print_cost_center_ids, _print_plate_ids):
        for key in [key for key in registered if key[0] == printer_id]:
            del registered[key]
    for tracked in (_expected_print_creators, _expected_print_registered_at):
        for key in [key for key in tracked if key[0] == printer_id]:
            del tracked[key]
    for key in [key for key in _ams_index_only_logged if key[0] == printer_id]:
        _ams_index_only_logged.discard(key)
    for key in [key for key in _ams_alarm_cooldown if key.split(":", 1)[0] == str(printer_id)]:
        del _ams_alarm_cooldown[key]

    # Pending work that would act on the id: an offline notice, a 3MF retry.
    # A kill-switch notice is about a stop that happened and is left to finish.
    for tasks in (_printer_offline_notify_tasks, _fallback_3mf_retry_tasks):
        task = tasks.pop(printer_id, None)
        if task is not None:
            task.cancel()
    for keyed in (
        _stage22_finish_frames,
        _stage22_finish_in_flight,
        _inprint_frame_bank,
        _inprint_frame_bank_ts,
        _printer_reconciled_since_connect,
        _printer_kprofiles_primed_since_connect,
        _last_progress_milestone,
        _first_layer_notified,
        _kill_switch_notification_tasks,
        _empty_subtask_id_since,
        _notified_hms_errors,
        _hms_print_state,
        _hms_forget_when_gone,
        _timelapse_baselines,
        _timelapse_baseline_sizes,
        _missing_timelapse_dirs,
        _timelapse_listing_locks,
        _bed_cool_waiters,
        _user_stop_sent_at,
        _printer_last_connected,
        _unknown_tag_last_broadcast,
        _last_status_broadcast,
        _connection_watchdog_last_attempt,
    ):
        keyed.pop(printer_id, None)
    for marked in (
        _unauthorized_print_kill_sent,
        _user_stopped_printers,
        _kill_switch_stopped,
        _printer_offline_published,
        _nozzle_count_updated,
        _runtime_seen_connected,
        _timelapse_baselines_unread,
        _connection_watchdog_port_closed_noted,
    ):
        marked.discard(printer_id)

    printer_manager.forget_printer(printer_id)
    plate_changer.forget_printer(printer_id)
    printer_file_cache.forget_printer(printer_id)
    print_dispatch_context.clear(printer_id)
    kprofile_drift.forget_printer(printer_id, deleted=True)
    layer_timelapse.cancel_session(printer_id)
    usage_tracker.forget_printer(printer_id)
    obico_detection_service.forget_printer(printer_id)
    octoeverywhere_detection_service.forget_printer(printer_id)
    detection_camera_keeper.forget_printer(printer_id)
    bambu_ftp.clear_3mf_cache(printer_id)
    await camera.forget_printer(printer_id)
    printers.clear_cover_cache(printer_id)
    print_scheduler.forget_printer(printer_id)
    notify_live_activities.forget_printer(printer_id)
    plate_detection.remove_printer_references(printer_id)
    plate_clear.set_override(printer_id, None)


def register_expected_print(
    printer_id: int,
    filename: str,
    archive_id: int,
    ams_mapping: list[int] | None = None,
    created_by_id: int | None = None,
    cost_center_id: int | None = None,
    plate_id: int | None = None,
):
    """Register an expected print from reprint/scheduled so we don't create duplicate archives."""
    # Store with multiple filename variations to catch different naming patterns
    _expected_prints[(printer_id, filename)] = archive_id
    # Also store without .3mf extension if present
    if filename.endswith(".3mf"):
        base = filename[:-4]
        _expected_prints[(printer_id, base)] = archive_id
        _expected_prints[(printer_id, f"{base}.gcode")] = archive_id
    # Store AMS mapping for usage tracking at print completion, and plate_id for
    # a single-plate dispatch from a multi-plate 3MF — without it, the direct-Print
    # path attributes the whole file's filament total to the spool instead of just
    # the printed plate (#1697). They describe this dispatch: one that has none
    # drops what an earlier dispatch of the archive left (sent, never started),
    # unless a plate of the archive is printing now and still needs them.
    dispatch = (printer_id, archive_id)
    archive_printing = _printing_here(printer_id, archive_id)
    if ams_mapping is not None:
        _print_ams_mappings[dispatch] = ams_mapping
    elif not archive_printing:
        _print_ams_mappings.pop(dispatch, None)
    if cost_center_id is not None:
        _print_cost_center_ids[dispatch] = cost_center_id
    elif not archive_printing:
        _print_cost_center_ids.pop(dispatch, None)
    if plate_id is not None:
        _print_plate_ids[dispatch] = plate_id
    elif not archive_printing:
        _print_plate_ids.pop(dispatch, None)
    # Store created_by_id so the user start email can be sent even when the archive
    # itself has no created_by_id (e.g. library-file-based queue prints)
    if created_by_id is not None:
        _expected_print_creators[(printer_id, filename)] = created_by_id
        if filename.endswith(".3mf"):
            base = filename[:-4]
            _expected_print_creators[(printer_id, base)] = created_by_id
            _expected_print_creators[(printer_id, f"{base}.gcode")] = created_by_id
    # Record registration time for TTL-based eviction
    _registered_at = time.monotonic()
    _expected_print_registered_at[(printer_id, filename)] = _registered_at
    if filename.endswith(".3mf"):
        base = filename[:-4]
        _expected_print_registered_at[(printer_id, base)] = _registered_at
        _expected_print_registered_at[(printer_id, f"{base}.gcode")] = _registered_at
    logging.getLogger(__name__).info(
        f"Registered expected print: printer={printer_id}, file={filename}, archive={archive_id}, ams_mapping={ams_mapping}, plate_id={plate_id}"
    )


def unregister_expected_print(printer_id: int, filename: str, archive_id: int) -> None:
    """Undo :func:`register_expected_print` when the print never went out.

    Registration has to happen *before* the MQTT print command, because the
    printer can report the print before the line after the send executes. So
    every path that registers and then fails to send — a cancel winning the
    #1853 CAS race, a ``start_print()`` that returns False, or any exception in
    between — leaves an expectation for a print that will never arrive.

    The TTL sweep evicts those after two hours, which is far longer than it
    takes a user to react to a failed dispatch by pressing print again: that
    reprint would be folded into the *old* archive and take the stale
    ``ams_mapping`` / ``plate_id`` with it. Hence the explicit inverse.

    Mirrors the sweep's rules, including the one that is easy to get wrong:
    ``_print_ams_mappings`` / ``_print_plate_ids`` / ``_print_cost_center_ids``
    are keyed by printer and archive, not by file, so they may only be dropped
    once no live key of the printer still points at that archive.
    """
    keys = [(printer_id, filename)]
    if filename.endswith(".3mf"):
        base = filename[:-4]
        keys.append((printer_id, base))
        keys.append((printer_id, f"{base}.gcode"))

    removed = False
    for key in keys:
        if _expected_prints.pop(key, None) is not None:
            removed = True
        _expected_print_creators.pop(key, None)
        _expected_print_registered_at.pop(key, None)

    # Still needed by another expected print of the archive on the printer,
    # or a plate of it printing there, as in the sweep.
    if not _expected_or_printing_here(printer_id, archive_id):
        _drop_dispatch(printer_id, archive_id)

    if removed:
        logging.getLogger(__name__).info(
            "Unregistered expected print: printer=%s, file=%s, archive=%s (print was never sent)",
            printer_id,
            filename,
            archive_id,
        )


def _compute_run_filament_grams(
    status: str,
    archive_filament_used_grams: float | None,
    progress: float | int | None,
    usage_results: list[dict] | None,
) -> float | None:
    """Per-run filament for PrintLogEntry, partial- and tracker-aware (#1378, #1390).

    Priority for every status:
        1. Sum of tracked spool deltas in ``usage_results`` (AMS-measured
           weight delta — same source that drives "Total Consumed" on the
           Inventory page, so Stats and Inventory totals stay aligned).
        2. For ``completed``: the slicer estimate (no tracker available, fall
           back to the canonical "this print used X" value).
        3. For partial statuses: ``estimate * progress%``.
        4. ``None`` if nothing is known.
    """
    tracked_grams = sum(r.get("weight_used") or 0 for r in (usage_results or []))
    if tracked_grams > 0:
        return round(tracked_grams, 1)

    if status == "completed":
        return archive_filament_used_grams

    if archive_filament_used_grams:
        scale = max(0.0, min(((progress or 0) / 100.0), 1.0))
        if scale > 0:
            return round(archive_filament_used_grams * scale, 1)

    return None


async def _report_recovered_charge_failed(run, error: Exception) -> None:
    """The billing-failed alert for a charge startup could not write (#3581):
    the print ended before the restart, so its completion can no longer
    report it. To the interface and the notification providers, as a charge
    that fails at a print's end is."""
    printer_name = run.printer_name or f"Printer {run.printer_id}"
    filename = run.print_name or "Unknown"
    await ws_manager.broadcast(
        {
            "type": "billing_charge_failed",
            "printer_id": run.printer_id,
            "printer_name": printer_name,
            "filename": filename,
            "archive_id": run.archive_id,
        }
    )
    async with async_session() as db:
        await notification_service.on_billing_charge_failed(
            run.printer_id, printer_name, filename, run.archive_id, str(error), db
        )


async def _run_wear_cost(
    db, printer_id: int, run, archive, completed_at, data: dict, plate_id: int | None = None
) -> float | None:
    """The printer wear of the run that just ended at ``completed_at``, for
    its charge (#3581): from the same duration and rate as its print log
    entry. The charge is written before the entry is."""
    from backend.app.models.printer import Printer
    from backend.app.services.print_log import run_duration_seconds, wear_cost_for_run

    started_at = run.started_at if run is not None and run.started_at is not None else archive.started_at
    duration = run_duration_seconds(
        started_at,
        completed_at,
        reconciled=bool(data.get("_reconciled")) and not data.get("_reconciled_completed_at"),
    )
    rates = (
        await db.execute(
            select(Printer.wear_cost_per_hour, Printer.abrasive_wear_cost_per_hour).where(Printer.id == printer_id)
        )
    ).first()
    rate, abrasive_rate = rates if rates is not None else (None, None)
    share = _abrasive_share_of(archive, plate_id) if abrasive_rate else 0.0
    return wear_cost_for_run(duration, rate, abrasive_rate, share)


def _abrasive_share_of(archive, plate_id: int | None) -> float:
    """The share of the archive plate's grams that are abrasive (#3911), as both wear costs of a run read it."""
    from backend.app.services.abrasive_wear import abrasive_share

    path = (
        app_settings.base_dir / archive.file_path if archive.file_path else None
    )  # SEC-PATH-OK: archive.file_path is DB-stored, internally generated
    return abrasive_share(path, plate_id if plate_id is not None else archive.plate_id, archive.filament_type)


def _printing_here(printer_id: int, archive_id: int) -> bool:
    """Whether a plate of the archive is printing on the printer."""
    return any(key[0] == printer_id and bound == archive_id for key, bound in _active_prints.items())


def _expected_or_printing_here(printer_id: int, archive_id: int) -> bool:
    """Whether a print of the archive is expected or printing on the printer."""
    return _printing_here(printer_id, archive_id) or any(
        key[0] == printer_id and expected == archive_id for key, expected in _expected_prints.items()
    )


def _drop_dispatch(printer_id: int, archive_id: int) -> None:
    """Forget what the dispatch of the archive to the printer registered."""
    dispatch = (printer_id, archive_id)
    _print_ams_mappings.pop(dispatch, None)
    _print_cost_center_ids.pop(dispatch, None)
    _print_plate_ids.pop(dispatch, None)


def _get_start_ams_mapping(data: dict, printer_id: int, archive_id: int | None) -> list[int] | None:
    """Resolve AMS mapping for print start without consuming stored queue/reprint state."""
    stored_ams_mapping = data.get("ams_mapping")
    if not stored_ams_mapping and archive_id:
        stored_ams_mapping = _print_ams_mappings.get((printer_id, archive_id))
    return stored_ams_mapping


def _price_resumed_run(printer_id: int, archive_id: int, data: dict) -> None:
    """Price the run of a print seen again, if it has no price yet (#3580).

    Its start scheduled the estimate that prices it; a restart before that
    was written took the estimate with it, and the run was then charged from
    the archive's first-run cost. The card is left as the start priced it.
    """
    _schedule_archive_cost_estimate(
        printer_id,
        archive_id,
        printer_manager,
        ams_mapping=_get_start_ams_mapping(data, printer_id, archive_id),
        plate_id=_get_start_plate_id(printer_id, archive_id),
        session_factory=async_session,
        run_only=True,
    )


def _get_start_plate_id(printer_id: int, archive_id: int | None) -> int | None:
    """Resolve plate_id for print start without consuming stored direct-Print state.

    Direct-Print of a single plate from a multi-plate 3MF registers plate_id in
    ``_print_plate_ids`` at dispatch time; this lets the spoolman / usage tracker
    read it back at print-start without popping (the entry is popped on print
    completion or TTL eviction, mirroring ``_print_ams_mappings``).
    """
    if archive_id is None:
        return None
    return _print_plate_ids.get((printer_id, archive_id))


def _run_print_time_seconds(archive, printer_id: int) -> int | None:
    """The slicer's time for the plate this print prints, for its start
    notification (#3375): ``archive.print_time_seconds`` adds every plate of
    the file up (#1593). The plate is the dispatch's, else the archive's. The
    whole file's time when its plates are not known; None for a plate not
    known of several, and the notification takes the printer's remaining
    time."""
    from backend.app.services.print_cost_estimate import run_estimate

    plate_id = _print_plate_ids.get((printer_id, archive.id), archive.plate_id)
    estimate = run_estimate(archive, plate_id)
    return estimate.seconds if estimate is not None else None


_plate_estimates_task: asyncio.Task | None = None


async def _fill_plate_estimates() -> None:
    from backend.app.services.print_cost_estimate import fill_plate_estimates

    try:
        filled = await fill_plate_estimates(async_session)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("[ARCHIVE] Reading plate estimates failed: %s", exc)
        return
    if filled:
        logging.getLogger(__name__).info("[ARCHIVE] Read the plate estimates of %d archive(s)", filled)


_gcode_hashes_task: asyncio.Task | None = None


async def _fill_gcode_hashes() -> None:
    from backend.app.services.archive_gcode_hash import fill_gcode_hashes

    try:
        filled = await fill_gcode_hashes(async_session)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("[ARCHIVE] Reading G-code fingerprints failed: %s", exc)
        return
    if filled:
        logging.getLogger(__name__).info("[ARCHIVE] Read the G-code fingerprints of %d archive(s)", filled)


def _partial_progress_scale(progress: int | float | None) -> float:
    """Clamp ``progress / 100`` into [0.0, 1.0] for partial-print scaling.

    Used by every site that multiplies a "would-have-used" slicer estimate
    down to "actually-used" for failed / cancelled / stopped prints. Centralised
    so the three sites in ``_background_notifications`` (and the per-plate
    override helper) can't drift apart on the coercion shape.
    """
    return max(0.0, min((progress or 0) / 100.0, 1.0))


def _scope_notification_archive_data_to_plate(
    archive_data: dict,
    archive_file_path: str | None,
    plate_id: int | None,
    print_status: str,
    progress: int | float | None,
    base_dir: Path,
) -> dict:
    """Override summed-across-plates totals in ``archive_data`` with the values
    for ``plate_id`` so the completion notification reports what was actually
    printed, not the whole project (#1785).

    The 3MF parser at services/archive.py:200-264 sums ``prediction`` and
    ``weight`` across every plate of a multi-plate file (#1593) — correct for
    the archive card's "whole project" headline, wrong for the completion
    notification of a single-plate print. The queue UI already re-reads the
    3MF per-plate at print_queue.py:272-285; this helper mirrors that for the
    notification payload (filament grams, time estimate, per-slot breakdown).

    No-ops when ``plate_id`` is None, the file is missing, or the 3MF carries
    no per-plate values — in every fail case the original ``archive_data`` is
    returned unchanged so the notification still sends.
    """
    if plate_id is None or not archive_file_path:
        return archive_data

    from backend.app.utils.threemf_tools import (
        extract_filament_usage_from_3mf,
        extract_print_time_from_3mf,
    )

    archive_path = base_dir / archive_file_path
    if not archive_path.exists():
        return archive_data

    plate_slots = extract_filament_usage_from_3mf(archive_path, plate_id)
    plate_grams = sum(f.get("used_g", 0) for f in plate_slots)
    plate_time = extract_print_time_from_3mf(archive_path, plate_id)

    scale = 1.0 if print_status == "completed" else _partial_progress_scale(progress)

    if plate_time:
        archive_data["print_time_seconds"] = plate_time

    # Gate both the grams headline AND the per-slot breakdown on the same
    # `plate_grams > 0` signal: if the 3MF carries per-plate filament rows but
    # they all sum to zero (slicer bug / re-slice without estimate), drop back
    # to the project-level grams the archive columns already provide rather
    # than ship a project-level headline next to an all-zero per-plate
    # breakdown.
    if plate_grams > 0:
        archive_data["actual_filament_grams"] = round(plate_grams * scale, 1)
        archive_data["filament_slots"] = [
            {
                "slot_id": s.get("slot_id"),
                "used_g": round((s.get("used_g") or 0) * scale, 1),
                "type": s.get("type", ""),
                "color": s.get("color", ""),
            }
            for s in plate_slots
        ]

    return archive_data


def _extract_filament_data_from_mqtt(data: dict, ams_mapping: list[int] | None = None) -> dict[str, str]:
    """Best-effort filament metadata from the MQTT print-start snapshot.

    Used when the 3MF can't be downloaded (P1S/A1/P2S firmwares lock the
    file during print, see #1533) so the fallback PrintArchive still has
    enough filament info to support the inventory views and AMS-expansion
    planning the operator opens it for. Returns a dict with optional
    ``filament_type`` and ``filament_color`` keys in the same
    comma-separated format the 3MF extractor produces, so the rest of the
    codebase treats the fallback archive identically to a normal one.

    ``ams_mapping`` is the slicer's slot-per-print-filament list captured
    from the MQTT print payload (global tray IDs, possibly -1 for VT-tray
    entries). When supplied, only the slots actually consumed by this
    print contribute. Without it the function falls back to every loaded
    AMS slot — less accurate but still useful.

    Accepts both the raw inner payload (``{"ams": {"ams": [...]}, ...}``)
    that the unit tests pass directly, AND the on_print_start callback
    shape (``{"raw_data": {"ams": {"ams": [...]}, ...}, ...}``) the
    bambu_mqtt service hands to main.py at runtime. The original
    ``_extract_filament_data_from_mqtt(data)`` shipped in #1533 only
    handled the inner shape and silently returned ``{}`` for every real
    print start, leaving fallback archives' filament fields NULL — the
    exact regression the fix was meant to close. Reported with a log
    proving the AMS state was right there at
    ``data["raw_data"]["ams"]["ams"][0]["tray"][0]`` (#1533 follow-up).
    """
    result: dict[str, str] = {}
    # Look at the on_print_start wrapper first, then the inner shape.
    raw_data = (data or {}).get("raw_data")
    ams_root = (raw_data or {}).get("ams") if isinstance(raw_data, dict) else None
    if not isinstance(ams_root, dict):
        ams_root = (data or {}).get("ams") or {}
    ams_units = ams_root.get("ams") if isinstance(ams_root, dict) else None
    if not isinstance(ams_units, list) or not ams_units:
        return result

    from backend.app.services.print_scheduler import _global_tray_id

    # Map global tray id → (type, color), addressed as the print's ams_mapping
    # is (utils.tray_ids).
    layout = TrayLayout.from_units(ams_units)
    loaded: dict[int, tuple[str, str]] = {}
    for unit in ams_units:
        if not isinstance(unit, dict):
            continue
        try:
            unit_id = int(unit.get("id", 0))
        except (TypeError, ValueError):
            continue
        for tray in unit.get("tray") or []:
            if not isinstance(tray, dict):
                continue
            try:
                tray_id = int(tray.get("id", 0))
            except (TypeError, ValueError):
                continue
            ttype = (tray.get("tray_type") or "").strip()
            # RRGGBBAA from the printer, stored as the 3MF path stores it:
            # "#RRGGBB" (the Archives page's swatches and colour filter).
            hex_color = (tray.get("tray_color") or "").strip().upper()[:6]
            tcolor = f"#{hex_color}" if re.fullmatch(r"[0-9A-F]{6}", hex_color) else ""
            if not ttype:
                continue  # Empty / unloaded slot.
            loaded[_global_tray_id(unit_id, tray_id, layout)] = (ttype, tcolor)

    if not loaded:
        return result

    if ams_mapping:
        used_ids = [int(x) for x in ams_mapping if isinstance(x, (int, float)) and int(x) >= 0]
        filaments = [loaded[g] for g in used_ids if g in loaded]
        if not filaments:
            return result  # Mapping points entirely at slots we have no data for.
    else:
        filaments = [loaded[g] for g in sorted(loaded.keys())]

    types_joined = ",".join(f[0] for f in filaments)
    colors_joined = ",".join(f[1] for f in filaments if f[1])

    # Column limits per backend/app/models/archive.py: filament_type=50,
    # filament_color=200.
    if types_joined:
        result["filament_type"] = types_joined[:50]
    if colors_joined:
        result["filament_color"] = colors_joined[:200]
    return result


def _maybe_start_layer_timelapse(printer, printer_id: int, archive_id: int) -> bool:
    """Start a layer-timelapse session for *archive_id* when the printer has
    an external camera configured. Returns True if a session was started.

    Three call sites in on_print_start (expected-archive promotion, fallback
    archive creation, fresh-archive creation) used to inline this same
    if-block; the inline copies kept drifting (#1353 fixed only one of them
    on the first pass). Centralising the conditional + call here makes the
    contract testable in isolation and keeps the three sites locked in step.
    """
    if not (printer.external_camera_enabled and printer.external_camera_url):
        return False
    from backend.app.services.layer_timelapse import start_session

    start_session(
        printer_id,
        archive_id,
        printer.external_camera_url,
        printer.external_camera_type or "mjpeg",
        snapshot_url=printer.external_camera_snapshot_url,
        rotation=getattr(printer, "camera_rotation", 0),
    )
    logging.getLogger(__name__).info("Started layer timelapse for printer %s, archive %s", printer_id, archive_id)
    return True


def _format_hms_error_summary(hms_errors: list[dict]) -> str | None:
    """Build a human-readable failure reason from MQTT hms_errors for PrintQueueItem.error_message.

    Each entry has keys: code ('0x4038'), attr (32-bit int), module, severity, and
    — since #2926 — the description the parser already resolved, which is preferred
    when present so the queue's failure reason reads the same as the status
    response. The short code still produces the bracketed label, and still
    resolves the sentence for a caller whose entries predate the field. An entry
    with a 16-char ``full_code`` is labelled with it instead, since the short code
    of an ``hms[]`` fault is not a code anyone can look up. Falls back to the bare
    label when no description is on file. Returns None for an empty list so
    callers can leave error_message unset.
    """
    if not hms_errors:
        return None
    from backend.app.services.hms_errors import get_error_description

    parts: list[str] = []
    for err in hms_errors:
        try:
            # `_hms_short_code` rather than a local derivation: this one used to
            # format the error without masking it to 16 bits, so an `hms[]` entry
            # whose code carries an alert-level group produced a five-digit label
            # like "0500_3000A" — not a code the user can look up, and never a
            # catalogue key, so the sentence was lost with it.
            short_code = _hms_short_code(err.get("attr", 0), err.get("code", 0))
        except (TypeError, ValueError):
            continue
        description = err.get("description") or get_error_description(short_code)
        # An `hms[]` fault's short code ("0500_000E") drops the part and level
        # groups and is not a code anyone can look up; its full code in the
        # printer screen's four groups is (#2728).
        full_code = str(err.get("full_code") or "")
        label = "-".join(full_code[i : i + 4] for i in range(0, 16, 4)) if len(full_code) == 16 else short_code
        parts.append(f"[{label}] {description}" if description else f"[{label}]")
    return "; ".join(parts) if parts else None


async def _bump_library_file_usage_if_completed(db, item, queue_status: str) -> None:
    """Increment LibraryFile.print_count and stamp last_printed_at when a queued
    print completes successfully. Gated to status=='completed': failed, cancelled
    and aborted prints do not count as usage. Caller is responsible for committing
    the session. No-op when the queue item has no linked library file (e.g. reprints
    from an archive). See #1008."""
    if queue_status != "completed" or item.library_file_id is None:
        return
    from backend.app.models.library import LibraryFile

    lib_file = await db.scalar(select(LibraryFile).where(LibraryFile.id == item.library_file_id))
    if lib_file is None:
        return
    lib_file.print_count = (lib_file.print_count or 0) + 1
    lib_file.last_printed_at = datetime.now(timezone.utc)


def mark_printer_stopped_by_user(printer_id: int) -> None:
    """Mark that the active print on this printer was stopped by the user from the queue UI.

    When on_print_complete fires with status 'failed' for a printer in this set we
    reclassify it as 'cancelled' so the correct 'print stopped' notification is sent
    rather than a 'print failed' notification.
    """
    _user_stopped_printers.add(printer_id)
    _user_stop_sent_at[printer_id] = time.monotonic()
    logging.getLogger(__name__).info("Marked printer %s as user-stopped from queue", printer_id)


_last_status_broadcast: dict[int, str] = {}
# Track printers where we've updated nozzle_count
_nozzle_count_updated: set[int] = set()


async def _maybe_notify_printer_offline(printer_id: int) -> None:
    """Wait the debounce window then fire `on_printer_offline` if the printer
    is still offline.

    Scheduled by `on_printer_status_change` on the connected → disconnected
    edge (#1752). Cancelled by the same handler if the printer reconnects
    before the window elapses, so a single MQTT blip + recovery doesn't
    notify. Both the staleness-detector path (`bambu_mqtt.py::check_staleness`)
    and the smart-plug power-off path (`printer_manager.mark_printer_offline`)
    route through the same status-change callback, so this covers both.
    """
    logger = logging.getLogger(__name__)
    try:
        await asyncio.sleep(_PRINTER_OFFLINE_NOTIFY_DEBOUNCE_SECONDS)
        still_offline = not printer_manager.is_connected(printer_id)
        logger.info(
            "[#1752] Printer %s offline debounce elapsed: still_offline=%s",
            printer_id,
            still_offline,
        )
        if not still_offline:
            return
        async with async_session() as db:
            from backend.app.models.printer import Printer

            result = await db.execute(select(Printer).where(Printer.id == printer_id))
            printer = result.scalar_one_or_none()
            if not printer:
                logger.warning(
                    "[#1752] Printer %s missing from DB at offline-notify time; skipping",
                    printer_id,
                )
                return
            # Recorded only when the relay can publish it, so the reconnect's
            # online event always has an offline before it.
            if mqtt_relay.enabled and mqtt_relay.connected:
                _printer_offline_published.add(printer_id)
                try:
                    await mqtt_relay.on_printer_offline(printer_id, printer.name, printer.serial_number)
                except Exception as e:
                    logger.warning("MQTT relay offline event failed for printer %s: %s", printer_id, e)
            logger.info(
                "[#1752] Dispatching on_printer_offline for printer %s (%s)",
                printer_id,
                printer.name,
            )
            await notification_service.on_printer_offline(printer_id, printer.name, db)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Printer offline notification failed for printer %s: %s", printer_id, e)
    finally:
        _printer_offline_notify_tasks.pop(printer_id, None)


def _hms_notify_key(error) -> str:
    """What identifies a fault for notification de-duplication.

    The full code, which is unique per fault. ``attr`` alone used to be the key:
    unique for a ``print_error``, but for an ``hms[]`` fault it is only the
    module and part, so two faults on one part (#1840's H2C held 0500-0600-0002-0005
    and -0006 together) shared a key and only the first was ever notified. An
    entry without a full code falls back to attr and code together.
    """
    full_code = getattr(error, "full_code", "") or ""
    if full_code:
        return full_code.upper()
    return f"{error.attr:08X}:{error.code}"


def _hms_errors_to_notify(errors: list, new_error_codes: set[str]) -> list:
    """The new faults that count (see ``_hms_fault_counts``).

    These go to the MQTT relay; the caller also needs a description before it
    sends a notification. Level 0, Bambu's "invalid" level, never counts. This
    used to read ``severity >= 2`` when severity held the part byte; on the real
    level that would drop the task-stopping errors (#2728).
    """
    return [e for e in errors if _hms_notify_key(e) in new_error_codes and _hms_fault_counts(e)]


# What each HMS module byte is about, read off Bambu's own texts for its codes
# (hms_catalog.json). The table used to call 0x05 "Nozzle/Extruder", 0x0C
# "Motion Controller" and 0x12 "Chamber", which titled USB and MQTT errors as
# nozzle faults and an A1 mini's AMS Lite runouts as chamber errors (#3486).
_HMS_MODULE_NAMES = {
    0x03: "Print/Task",  # bed, nozzle temperatures, motors, the print itself
    0x05: "System",  # USB/SD, network, firmware, files, AMS communication
    0x07: "AMS/Filament",
    0x08: "Toolhead",
    0x0C: "Camera",  # cameras, lidar, first-layer and AI inspection
    0x12: "AMS Lite",
    0x18: "AMS-HT",
    0x1A: "Tool Changer",
    0x29: "Air Filter",
    0x2A: "AMS 3H",
}


def _hms_error_title(module: int) -> str:
    """The notification title for a fault of *module*."""
    name = _HMS_MODULE_NAMES.get(module)
    return f"{name} Error" if name else "Printer Error"


def _take_new_hms_faults(printer_id: int, errors: list, print_state: str | None = None) -> list:
    """The faults on this printer not notified yet, and record them as notified.

    Tracking is updated before anything is sent, so concurrent status callbacks
    cannot notify the same fault twice. A notified fault is forgotten once it
    has been gone for ``_HMS_CLEAR_GRACE_SECONDS``, so one that flickers off
    and on is notified once (#3226), while one that clears and comes back much
    later is notified again.

    When ``print_state`` changes (a print resumed, started or finished), every
    fault recorded so far is forgotten the first time it is gone, without the
    wait: a runout fixed before resuming must be notified if it happens again a
    few minutes later, while the printer sits paused. Not only the faults gone
    at the change itself, because the update that flips the state can still
    carry the old fault (a ``print_error`` entry stays until a payload brings
    ``hms``).
    """
    now = time.time()
    current = {_hms_notify_key(e) for e in errors}
    seen = _notified_hms_errors.setdefault(printer_id, {})
    forget_when_gone = _hms_forget_when_gone.setdefault(printer_id, set())

    if print_state is not None:
        print_state = print_state.upper()
        if _hms_print_state.get(printer_id, print_state) != print_state:
            forget_when_gone.update(seen)
        _hms_print_state[printer_id] = print_state

    for key, last_seen in list(seen.items()):
        if key not in current and (key in forget_when_gone or now - last_seen >= _HMS_CLEAR_GRACE_SECONDS):
            del seen[key]
            forget_when_gone.discard(key)

    new = current - seen.keys()
    for key in current:
        seen[key] = now
    if not seen:
        _notified_hms_errors.pop(printer_id, None)
    if not forget_when_gone:
        _hms_forget_when_gone.pop(printer_id, None)
    return _hms_errors_to_notify(errors, new)


async def _take_new_hms_faults_and_save(printer_id: int, errors: list, print_state: str | None = None) -> list:
    """``_take_new_hms_faults``, and store the notified set when it changed (#3486).

    The set lives in memory, so without this every restart sent each fault the
    printer still lists once more. A failed write only costs that protection
    for the next restart, so it is logged and the notification goes ahead.
    """
    before = set(_notified_hms_errors.get(printer_id, ()))
    new = _take_new_hms_faults(printer_id, errors, print_state)
    if set(_notified_hms_errors.get(printer_id, ())) != before:
        from backend.app.services.hms_notified import save_notified_hms_faults

        try:
            await save_notified_hms_faults(printer_id, lambda: _notified_hms_errors.get(printer_id, {}).keys())
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Could not store the notified HMS faults of printer %s: %s", printer_id, e
            )
    return new


async def _load_notified_hms_faults() -> None:
    """Restore the faults notified before the restart (#3486).

    Each counts as seen now: one still listed is not sent again, and one that
    is gone is forgotten after the usual grace period.
    """
    from backend.app.services.hms_notified import load_notified_hms_faults

    try:
        loaded = await load_notified_hms_faults()
    except Exception as e:
        logging.getLogger(__name__).warning("Could not load the notified HMS faults: %s", e)
        return
    now = time.time()
    for printer_id, keys in loaded.items():
        seen = _notified_hms_errors.setdefault(printer_id, {})
        for key in keys:
            seen.setdefault(key, now)


# `stg_cur` values that mean the printer is not in a preparation stage: 0 is
# "Printing", -1 and 255 are "no stage" (#3211).
_NO_PREPARATION_STAGES = frozenset({0, -1, 255})


def _progress_milestone_to_notify(printer_id: int, state: PrinterState) -> int | None:
    """The milestone (25, 50 or 75) this status update reaches for the first time, if any.

    Records it as notified. Called only for a printing state with progress above 0.

    Progress before the first layer is not progress through the print (#3211).
    An A1 mini reports ``mc_percent`` 85 in the first frame of a print, while
    still preheating the bed at layer 0, then 3, 7, 40 and 44 through its
    calibration, and starts layer 1 at 45. Read as progress, that 85 sent the
    75% notification together with Print Started, and since 75 was then on
    record, 25 and 50 could never fire. So nothing counts while the printer
    reports a layer count but has not started layer 1.

    Without a layer count -- a print whose first frame carried no
    ``total_layer_num``, until the pushall that asks for it is answered
    (#2702) -- the preparation stage says the same thing: before layer 1 the
    A1 mini reported ``stg_cur`` 2, 4, 14 and 1 (bed preheating, calibration,
    homing), and 0 from layer 1 on. -1 and 255 are "no stage". A printer that
    reports neither keeps the old behaviour rather than never notifying.
    """
    if (state.layer_num or 0) < 1:
        if (state.total_layers or 0) > 0:
            return None
        if state.stg_cur not in _NO_PREPARATION_STAGES:
            return None

    progress = state.progress or 0
    current_milestone = 0
    if progress >= 75:
        current_milestone = 75
    elif progress >= 50:
        current_milestone = 50
    elif progress >= 25:
        current_milestone = 25

    if current_milestone > _last_progress_milestone.get(printer_id, 0):
        _last_progress_milestone[printer_id] = current_milestone
        return current_milestone
    return None


def _air_purifier_key(purifier) -> tuple | None:
    """The purifier fields that move the status broadcast's dedup key (#4064).

    PM2.5 counts by the card's color band (over 50, over 100 µg/m³), not the raw
    value, so a reading that wanders inside a band doesn't push every report.
    """
    if purifier is None or not purifier.present:
        return None
    status = purifier.to_dict() or {}
    pm25 = status.get("pm25")
    band = None if pm25 is None else 2 if pm25 > 100 else 1 if pm25 > 50 else 0
    return (status.get("mode"), band, status.get("filter_used_percent"))


async def on_printer_status_change(printer_id: int, state: PrinterState):
    """Handle printer status changes - broadcast via WebSocket."""
    try:
        notify_live_activities.observe(printer_id, state)
    except Exception:
        logging.getLogger(__name__).exception("Notify Live Activity status hook failed for printer %s", printer_id)
    try:
        pause_eta.observe(printer_id, state)
    except Exception:
        logging.getLogger(__name__).exception("Pause heads-up check failed for printer %s", printer_id)
    wled_manager.handle_status(
        printer_id,
        state,
        awaiting_plate_clear=printer_manager.is_awaiting_plate_clear(printer_id),
    )
    # Connected-edge reconciliation (#1542 follow-up). When the printer
    # transitions disconnected → connected — which covers both Bambuddy
    # startup (no prior connection) and a mid-session MQTT reconnect — fire
    # `reconcile_stale_active_prints` exactly once for this connection so
    # any archive still in `status="printing"` that can't actually be
    # running anymore (printer IDLE / different subtask / empty subtask)
    # gets a synthesised PRINT COMPLETE. Without this, a print that
    # finished during a disconnect window + a smart-plug power cycle
    # leaves the .3mf on the SD card and the firmware ghost-replays it on
    # next boot. Reconciliation runs concurrently — it must not block the
    # WebSocket dedup / broadcast logic below, and the connected edge is
    # marked True BEFORE the await so concurrent status updates inside
    # the same connection don't re-trigger reconciliation.
    #
    # Wait for a real push_status before reconciling (#1679): MQTT
    # `_on_connect` broadcasts `state` IMMEDIATELY after the broker accepts
    # the connection, BEFORE `_request_push_all` round-trips. At that
    # instant the `PrinterState` is still on construction defaults — most
    # importantly `state.state == "unknown"` and `state.subtask_name == ""`.
    # If reconcile spawns here, every in-flight archive falls through to
    # the empty-subtask_name trigger and gets synthesised `aborted`, which
    # creates a duplicate archive on the real PRINT COMPLETE and
    # double-counts filament. Gating on `state.state ∉ ("", "unknown")`
    # keeps the #1542 mechanism intact: once the first real push_status
    # updates `state.state` (RUNNING / IDLE / FINISH / …), this handler
    # fires again with the flag still False — reconcile then runs against
    # actual evidence.
    state_known = bool(state.state) and state.state.upper() not in ("", "UNKNOWN")
    if state.connected and state_known and not _printer_reconciled_since_connect.get(printer_id, False):
        _printer_reconciled_since_connect[printer_id] = True
        spawn_background_task(
            reconcile_stale_active_prints(printer_id),
            name=f"reconcile-stale-prints-{printer_id}",
        )
    elif not state.connected and _printer_reconciled_since_connect.get(printer_id, False):
        # Re-arm so the next reconnect triggers reconciliation again.
        _printer_reconciled_since_connect[printer_id] = False

    # Same edge, for the calibration table the AMS card reads its K values from.
    #
    # Also gated on knowing a nozzle diameter, which is what decides *which*
    # tables to ask for. A `state_known` gate alone is not enough: the first
    # real push_status is what makes the state known, and the nozzle fields do
    # not always arrive in it. Latching there would spend this connection's one
    # attempt on a printer that could not yet say what was fitted.
    nozzle_known = any(n.nozzle_diameter for n in (state.nozzles or []))
    if (
        state.connected
        and state_known
        and nozzle_known
        and not _printer_kprofiles_primed_since_connect.get(printer_id, False)
    ):
        _printer_kprofiles_primed_since_connect[printer_id] = True
        spawn_background_task(
            prime_kprofile_table(printer_id),
            name=f"prime-kprofiles-{printer_id}",
        )
    elif not state.connected and _printer_kprofiles_primed_since_connect.get(printer_id, False):
        _printer_kprofiles_primed_since_connect[printer_id] = False

    # A slot can lose its K-profile selection (cali_idx back to -1) with nothing
    # else in the AMS report changing -- a power cycle does it to every slot --
    # and on_ams_change never hears of it (#3219). Checked here, on every push
    # while the printer is idle; needs_check is cheap and throttled per slot.
    # Guarded: nothing here may stop the status broadcast below.
    try:
        if not state.connected:
            kprofile_drift.forget_printer(printer_id)
        elif kprofile_drift.needs_check(printer_id, state):
            spawn_background_task(
                kprofile_drift.reapply_lost_kprofiles(printer_id),
                name=f"reapply-kprofiles-{printer_id}",
            )
    except Exception:
        logging.getLogger(__name__).exception("[Printer %s] K-profile check failed", printer_id)

    # Offline-notification edge (#1752): schedule `on_printer_offline` on
    # connected → disconnected. The "back online" channel is already covered
    # by the print-failure notification (firmware reports gcode_state=FAILED
    # on reconnect of an interrupted print), so there is no online
    # notification. The MQTT relay gets both: offline after the debounce, and
    # online on the reconnect that follows a published offline.
    prev_connected = _printer_last_connected.get(printer_id)
    _printer_last_connected[printer_id] = state.connected
    if prev_connected is True and not state.connected:
        # A slot seen empty before the printer went away is no evidence about
        # it after the reconnect: held unlinks start over (#4040).
        slot_unlink_grace.forget_printer(printer_id)
        existing = _printer_offline_notify_tasks.get(printer_id)
        if existing is None or existing.done():
            logging.getLogger(__name__).info(
                "[#1752] Printer %s connected→disconnected edge; scheduling offline notification in %.0fs",
                printer_id,
                _PRINTER_OFFLINE_NOTIFY_DEBOUNCE_SECONDS,
            )
            _printer_offline_notify_tasks[printer_id] = asyncio.create_task(
                _maybe_notify_printer_offline(printer_id),
                name=f"printer-offline-notify-{printer_id}",
            )
    elif state.connected:
        if prev_connected is False:
            # A printer back from a dropped connection, often a restart, may
            # take files again: don't hold it to an upload backoff from
            # before (#3563). Not on Bambuddy's own start (no previous state).
            client = printer_manager.get_client(printer_id)
            print_scheduler.printer_reconnected(printer_id, client.ip_address if client else None)
        # Kept until the relay can actually send online: with its broker down
        # now, the next status update after the reconnect sends it.
        if printer_id in _printer_offline_published and mqtt_relay.enabled and mqtt_relay.connected:
            _printer_offline_published.discard(printer_id)
            printer_info = printer_manager.get_printer(printer_id)
            if printer_info:
                try:
                    await mqtt_relay.on_printer_online(printer_id, printer_info.name, printer_info.serial_number)
                except Exception as e:
                    logging.getLogger(__name__).warning(
                        "MQTT relay online event failed for printer %s: %s", printer_id, e
                    )
        pending = _printer_offline_notify_tasks.pop(printer_id, None)
        if pending is not None and not pending.done():
            logging.getLogger(__name__).info(
                "[#1752] Printer %s reconnected before debounce; cancelling pending offline notification",
                printer_id,
            )
            pending.cancel()

    # Only broadcast if something meaningful changed (reduce WebSocket spam)
    # Include rounded temperatures to detect meaningful temp changes (within 1 degree)
    temps = state.temperatures or {}
    nozzle_temp = round(temps.get("nozzle", 0))
    bed_temp = round(temps.get("bed", 0))
    nozzle_2_temp = round(temps.get("nozzle_2", 0)) if "nozzle_2" in temps else ""
    chamber_temp = round(temps.get("chamber", 0)) if "chamber" in temps else ""

    # Auto-detect dual-nozzle printers from MQTT temperature data
    if "nozzle_2" in temps and printer_id not in _nozzle_count_updated:
        _nozzle_count_updated.add(printer_id)
        # Update nozzle_count in database
        async with async_session() as db:
            from backend.app.models.printer import Printer

            result = await db.execute(select(Printer).where(Printer.id == printer_id))
            printer = result.scalar_one_or_none()
            if printer and printer.nozzle_count != 2:
                printer.nozzle_count = 2
                await db.commit()
                logging.getLogger(__name__).info(
                    f"Auto-detected dual-nozzle printer {printer_id}, updated nozzle_count=2"
                )

    # Include target temps for heating phase detection
    bed_target = round(temps.get("bed_target", 0))
    nozzle_target = round(temps.get("nozzle_target", 0))

    # Include tray_now and vt_tray hash so external spool changes trigger broadcasts
    vt_tray_key = hash(str(state.raw_data.get("vt_tray", []))) if state.raw_data else 0
    # Include AMS dry_time and tray state values so drying/slot changes trigger broadcasts.
    #
    # dry_countdown_stalled rides along because it is the one drying signal the
    # countdown itself cannot carry: the MQTT layer raises it precisely BECAUSE
    # dry_time stopped moving, so on the frame that flips it every other member
    # of this key is identical and the push would be deduplicated away. Mid-print
    # a temperature would eventually break the tie, but a parked command on an
    # idle machine changes nothing else at all — AMS temp and humidity are not in
    # the key — so the badge could sit unreachable indefinitely. The flag flips at
    # most once per drying cycle, so it costs no mid-print broadcast traffic.
    ams_dry_key = (
        tuple((a.get("dry_time", 0), bool(a.get("dry_countdown_stalled"))) for a in (state.raw_data.get("ams") or []))
        if state.raw_data
        else ()
    )
    # Include tray states so load/unload transitions (state 11→10) trigger broadcasts (#784)
    #
    # The filament identity fields are here because Configure Slot writes
    # exactly those and nothing else. Re-configuring a slot from PLA to another
    # brand or colour of PLA leaves id/tray_type/state identical, so the key
    # matched, this function returned before broadcasting, and the card kept
    # showing the old filament until the 30s fallback poll or a page reload —
    # even though the configure route asks the printer for a fresh pushall and
    # that push does carry the new values. Reset always worked, because it
    # clears tray_type.
    #
    # These fields only change when someone configures a slot or swaps a spool,
    # so unlike temperature or progress they add no broadcast traffic mid-print.
    ams_tray_key = (
        tuple(
            (
                t.get("id"),
                t.get("tray_type", ""),
                t.get("state"),
                t.get("tray_color", ""),
                t.get("tray_info_idx", ""),
                t.get("tray_sub_brands", ""),
                t.get("cali_idx"),
            )
            for a in (state.raw_data.get("ams") or [])
            for t in a.get("tray", [])
        )
        if state.raw_data
        else ()
    )
    # Filament Track Switch: which inlet each AMS is bound to, and whether the
    # accessory is fitted at all. Neither is in ams_tray_key (it is per-tray) nor
    # in the AMS change-hash (tray fields only, and widening that would fire
    # spurious Spoolman syncs), so without them a "Join IN-B" on the printer
    # screen changed no key at all and the card's inlet badges sat stale until a
    # reload. Like the filament-backup flag, these only move when someone
    # reconfigures the machine, so they add no mid-print broadcast traffic.
    fts_key = (
        state.fila_switch.installed if state.fila_switch else False,
        tuple(sorted(state.ams_switch_inlet.items())),
        # Which hotend holds which slot. Unlike the two above this does move
        # mid-print, on every filament change — but only between discrete slots,
        # so it adds a push per toolchange, not a stream. The AMS slot menu needs
        # it live: it decides which hotend the Load dialog may offer and whether
        # Unload has anything to act on.
        tuple(
            sorted(
                ((ext, slot.ams_id, slot.slot_id, slot.has_filament) for ext, slot in state.extruder_slots.items()),
                # Sort on the extruder id alone: the other members are nullable
                # and comparing None with an int raises.
                key=lambda entry: entry[0],
            )
        ),
    )
    status_key = (
        f"{state.connected}:{state.state}:{state.progress}:{state.layer_num}:"
        f"{nozzle_temp}:{bed_temp}:{nozzle_2_temp}:{chamber_temp}:"
        f"{state.stg_cur}:{bed_target}:{nozzle_target}:"
        f"{state.cooling_fan_speed}:{state.big_fan1_speed}:{state.big_fan2_speed}:"
        f"{state.chamber_light}:{state.active_extruder}:{state.tray_now}:{vt_tray_key}:"
        f"{ams_dry_key}:{ams_tray_key}:{state.door_open}:{state.ams_filament_backup}:{fts_key}"
    )

    # Fields that change only when the machine does (a nozzle swap, a firmware
    # update, developer mode) or once per print (its AMS mapping): no traffic,
    # but on an idle printer nothing else moves the key when they change.
    machine_key = (
        tuple((n.nozzle_type, n.nozzle_diameter) for n in (state.nozzles or [])),
        state.firmware_version,
        state.developer_mode,
        tuple(state.print_ams_mapping) if isinstance(state.print_ams_mapping, list) else None,
        # Cooling/heating, switched on the printer's screen too: on an idle
        # printer nothing else moves the key (PSF-4).
        state.airduct_mode,
        # E1 Air Purifier plugged in or out, its mode (set on the printer's
        # screen too) and what the card shows; not the fan rpm, which moves
        # all the time (#4064).
        _air_purifier_key(getattr(state, "air_purifier", None)),
        # The live-view camera, switched from Studio, Handy or the screen too:
        # a discrete event, so no traffic, but an idle printer's open clients
        # would otherwise see it only on the 30 s fallback poll (#3870).
        state.liveview_camera,
        tuple(state.liveview_cameras),
    )
    status_key = f"{status_key}:{machine_key}"

    is_active_print = state.state in _ACTIVE_PRINT_STATES
    if not is_active_print:
        _unauthorized_print_kill_sent.discard(printer_id)
        _empty_subtask_id_since.pop(printer_id, None)
    elif printer_id in _unauthorized_print_kill_sent:
        # stop_print() was already sent for this print; avoid all further
        # ownership and settings work until the printer leaves an active state.
        pass
    elif _is_bambuddy_authorized_print_in_memory(printer_id, state):
        # Normal Bambuddy-started prints stay entirely on the in-memory path.
        _unauthorized_print_kill_sent.discard(printer_id)
    else:
        kill_switch_enabled = False
        authorization: bool | None = None
        status_logger = logging.getLogger(__name__)
        try:
            kill_switch_enabled = await _is_printer_kill_switch_enabled_cached()
            if kill_switch_enabled:
                async with async_session() as db:
                    authorization = await _is_bambuddy_authorized_print(printer_id, state, db)
        except Exception as e:
            # Fail safe: a database/reconciliation error must never turn into an
            # irreversible stop of a print whose ownership is still unknown.
            authorization = None
            status_logger.warning(
                "[KILL SWITCH] Failed to reconcile print authorization for printer %s: %s", printer_id, e
            )

        if not kill_switch_enabled or authorization is True:
            _unauthorized_print_kill_sent.discard(printer_id)
        elif authorization is None:
            _unauthorized_print_kill_sent.discard(printer_id)
            status_logger.debug(
                "[KILL SWITCH] Deferring authorization for printer %s until archive state is reconciled",
                printer_id,
            )
        else:
            try:
                stopped = printer_manager.stop_print(printer_id)
                if stopped:
                    _unauthorized_print_kill_sent.add(printer_id)
                    _kill_switch_stopped.add(printer_id)
                    printer_info = printer_manager.get_printer(printer_id)
                    printer_name = printer_info.name if printer_info else f"Printer {printer_id}"
                    filename = state.subtask_name or state.gcode_file or state.current_print or "Unknown"
                    notification_data = {
                        "status": "stopped",
                        "filename": state.gcode_file or state.current_print or "",
                        "subtask_name": state.subtask_name or "",
                        "progress": state.progress,
                        "reason": "unauthorized_print",
                    }
                    status_logger.warning(
                        "[KILL SWITCH] Stopped unauthorized print on printer %s (state=%s)",
                        printer_id,
                        state.state,
                    )
                    try:
                        await ws_manager.broadcast(
                            {
                                "type": "kill_switch_triggered",
                                "printer_id": printer_id,
                                "printer_name": printer_name,
                                "filename": filename,
                                "reason": "unauthorized_print",
                            }
                        )
                    except Exception as e:
                        status_logger.warning(
                            "[KILL SWITCH] WebSocket notification failed for printer %s: %s", printer_id, e
                        )

                    previous_task = _kill_switch_notification_tasks.pop(printer_id, None)
                    if previous_task is not None and not previous_task.done():
                        previous_task.cancel()
                    _kill_switch_notification_tasks[printer_id] = spawn_background_task(
                        _send_kill_switch_provider_notification(printer_id, printer_name, notification_data),
                        name=f"kill-switch-notification-{printer_id}",
                    )
                else:
                    status_logger.warning(
                        "[KILL SWITCH] Could not stop unauthorized print on printer %s (state=%s)",
                        printer_id,
                        state.state,
                    )
            except Exception as e:
                status_logger.warning(
                    "[KILL SWITCH] Failed to stop unauthorized print on printer %s: %s", printer_id, e
                )

    # MQTT relay - publish status (before dedup check - always publish to MQTT)
    try:
        printer_info = printer_manager.get_printer(printer_id)
        if printer_info:
            await mqtt_relay.on_printer_status(
                printer_id,
                state,
                printer_info.name,
                printer_info.serial_number,
                printer_manager.is_awaiting_plate_clear(printer_id),
                printer_model=printer_manager.get_model(printer_id),
            )
    except Exception:
        pass  # Don't fail status callback if MQTT fails

    if _last_status_broadcast.get(printer_id) == status_key:
        return  # No change, skip WebSocket broadcast

    _last_status_broadcast[printer_id] = status_key

    # Check for progress milestone notifications (25%, 50%, 75%)
    progress = state.progress or 0
    is_printing = state.state in ("RUNNING", "PRINTING")

    if is_printing and progress > 0:
        current_milestone = _progress_milestone_to_notify(printer_id, state)
        if current_milestone is not None:
            try:
                from backend.app.models.printer import Printer

                # Read the printer in a short session and release the connection
                # BEFORE the ~15s camera snapshot below — holding it across the grab
                # pinned a pooled connection per milestone, per printer (issue #2572).
                async with async_session() as db:
                    result = await db.execute(select(Printer).where(Printer.id == printer_id))
                    printer = result.scalar_one_or_none()

                printer_name = printer.name if printer else f"Printer {printer_id}"
                filename = state.subtask_name or state.gcode_file or "Unknown"
                # remaining_time is in minutes, convert to seconds for notification
                remaining_time_seconds = state.remaining_time * 60 if state.remaining_time else None

                # Capture camera snapshot for notification image attachment (no DB held).
                image_data = await _capture_snapshot_for_notification(printer_id, printer, logging.getLogger(__name__))

                # Notification send needs a session (provider/template lookups).
                async with async_session() as db:
                    await notification_service.on_print_progress(
                        printer_id,
                        printer_name,
                        filename,
                        current_milestone,
                        db,
                        remaining_time_seconds,
                        image_data=image_data,
                    )
            except Exception as e:
                logging.getLogger(__name__).warning(f"Progress milestone notification failed: {e}")
    elif progress < 5:
        # Reset milestone tracking when print restarts or new print begins
        _last_progress_milestone[printer_id] = 0
        _first_layer_notified[printer_id] = False

    # HMS error codes that should not trigger notifications even though they
    # have known descriptions (e.g. user-initiated actions, not real errors).
    _HMS_NOTIFICATION_SUPPRESS = {
        "0500_400E",  # Printing was cancelled (user action, not an error)
    }
    # A pause on purpose, not an error: the print file's pause command or the
    # user's Pause. Which code means which differs by model (0300_8001 is the
    # file's on most models and the user's on the H2D, H2C, H2S and P3C;
    # 0300_8013 the other way round), so both are told as "Print Paused" with
    # Bambu's own text for the model instead of a printer error (#2986).
    _HMS_PAUSE_CODES = {"0300_8001", "0300_8013"}

    # Check for new HMS errors and send notifications
    current_hms_errors = getattr(state, "hms_errors", []) or []
    if current_hms_errors:
        new_errors = await _take_new_hms_faults_and_save(printer_id, current_hms_errors, state.state)

        if new_errors:
            try:
                from backend.app.models.printer import Printer

                # Read the printer in a short session and release the connection
                # BEFORE the ~15s camera snapshot below (issue #2572).
                async with async_session() as db:
                    result = await db.execute(select(Printer).where(Printer.id == printer_id))
                    printer = result.scalar_one_or_none()

                printer_name = printer.name if printer else f"Printer {printer_id}"

                # Capture camera snapshot once for all error notifications (no DB held).
                error_image_data = await _capture_snapshot_for_notification(
                    printer_id, printer, logging.getLogger(__name__)
                )

                # Notification sends need a session (provider/template lookups).
                async with async_session() as db:
                    sent_count = 0
                    for error in new_errors:
                        # Build short code like "0700_8010"
                        # Mask to 16 bits to handle printers that send larger values
                        error_code_int = int(error.code.replace("0x", ""), 16) if error.code else 0
                        error_code_masked = error_code_int & 0xFFFF
                        short_code = f"{(error.attr >> 16) & 0xFFFF:04X}_{error_code_masked:04X}"

                        # Only notify for errors Bambu publishes text for — printers
                        # send undocumented codes that aren't real errors, and Bambu
                        # lists some with empty text. Resolved at parse time (#2926);
                        # short_code is still needed for the suppression set below.
                        description = error.description
                        if not description or short_code in _HMS_NOTIFICATION_SUPPRESS:
                            continue

                        if short_code in _HMS_PAUSE_CODES:
                            await notification_service.on_print_paused(
                                printer_id,
                                printer_name,
                                getattr(state, "subtask_name", None) or getattr(state, "gcode_file", None) or "",
                                description,
                                db,
                                image_data=error_image_data,
                            )
                            sent_count += 1
                            continue

                        error_type = _hms_error_title(error.module)
                        error_detail = description

                        await notification_service.on_printer_error(
                            printer_id, printer_name, error_type, db, error_detail, image_data=error_image_data
                        )
                        sent_count += 1

                    if sent_count:
                        logging.getLogger(__name__).info(
                            f"[HMS] Sent notification for {sent_count} error(s) on printer {printer_id}"
                        )

                # Also publish to MQTT relay (no DB): every new fault that
                # counts, with or without text, the same set the UI counts.
                printer_info = printer_manager.get_printer(printer_id)
                if printer_info:
                    errors_data = [
                        {
                            "code": e.code,
                            "attr": e.attr,
                            "module": e.module,
                            "severity": e.severity,
                        }
                        for e in new_errors
                    ]
                    await mqtt_relay.on_printer_error(
                        printer_id, printer_info.name, printer_info.serial_number, errors_data
                    )

            except Exception as e:
                logging.getLogger(__name__).warning(f"HMS error notification failed: {e}")

    else:
        # No HMS errors: nothing to send, but faults gone long enough (or gone
        # across a print state change) are forgotten. Some codes, e.g. chamber
        # temperature regulation during PETG prints, toggle every few seconds.
        await _take_new_hms_faults_and_save(printer_id, [], state.state)

    await ws_manager.send_printer_status(
        printer_id,
        printer_state_to_dict(
            state,
            printer_id,
            printer_manager.get_model(printer_id),
            printer_manager.get_drying_targets(printer_id),
        ),
    )


def _is_bambu_uuid(tray_uuid: str) -> bool:
    """Check if a tray UUID looks like a valid Bambu Lab RFID UUID (non-empty, non-zero)."""
    return bool(tray_uuid) and tray_uuid not in ("", "0" * len(tray_uuid))


async def on_fts_inlet_change(printer_id: int, ams_id: int, inlet: str):
    """Re-point a moved AMS's K-profiles at the nozzle it now feeds.

    K-profiles are per-nozzle and the printer's calibration table is numbered
    per-nozzle, but a tray holds exactly one ``cali_idx``. Moving an AMS to the
    switch's other inlet therefore silently invalidates every configured slot in
    it: the index stays put and now resolves against the other nozzle's table.
    Measured on the maintainer's H2C — one spool calibrated 0.018 on the left
    and 0.020 on the right kept the left profile after the move, and a manual
    RFID re-read only re-asserted the same wrong one.

    Configuring a slot is a deliberate preparation step, so this re-selects
    rather than re-configures: only the calibration binding moves, and only for
    slots whose spool already has a stored profile for the new nozzle. A slot
    Bambuddy knows nothing about is left exactly as the operator left it.
    """
    logger = logging.getLogger(__name__)

    target_extruder = extruder_for_inlet(inlet)
    if target_extruder is None:
        return

    client = printer_manager.get_client(printer_id)
    state = printer_manager.get_status(printer_id)
    if not client or not state or not state.raw_data:
        return

    # The nozzle the AMS now feeds -- the diameter of the TARGET extruder, not
    # of nozzle 0. On a machine with two sizes fitted, moving the inlet changes
    # the nozzle width, which changes both the K profile to select and the
    # preset the slot should carry.
    nozzle_diameter = nozzle_diameter_for_extruder(state, target_extruder, printer_manager.get_model(printer_id))

    ams_raw = state.raw_data.get("ams")
    ams_list = ams_raw.get("ams", []) if isinstance(ams_raw, dict) else ams_raw if isinstance(ams_raw, list) else []
    unit = next((u for u in ams_list if str(u.get("id")) == str(ams_id)), None)
    if not unit:
        return

    try:
        async with async_session() as db:
            for tray in unit.get("tray", []):
                tray_id = int(tray.get("id", -1))
                if tray_id < 0 or not tray.get("tray_type"):
                    continue
                current_idx = tray.get("cali_idx")

                profile = await find_slot_kprofile_for_extruder(
                    db,
                    printer_id,
                    ams_id,
                    tray_id,
                    target_extruder,
                    nozzle_diameter,
                    printer_manager.get_model(printer_id),
                    nozzle_flow_for_extruder(state, target_extruder, printer_manager.get_model(printer_id)),
                )
                if profile is None or profile.cali_idx is None:
                    continue
                if current_idx == profile.cali_idx:
                    continue  # Already on the right one.

                logger.info(
                    "[Printer %s] AMS %s slot %s moved to inlet %s (nozzle %s): "
                    "re-selecting K-profile %s (cali_idx %s -> %s, K=%s)",
                    printer_id,
                    ams_id,
                    tray_id,
                    inlet,
                    target_extruder,
                    profile.name,
                    current_idx,
                    profile.cali_idx,
                    profile.k_value,
                )
                client.extrusion_cali_sel(
                    ams_id=ams_id,
                    tray_id=tray_id,
                    cali_idx=profile.cali_idx,
                    filament_id=printer_safe_filament_id(profile.filament_id, tray.get("tray_info_idx", "")),
                    nozzle_diameter=nozzle_diameter,
                )
    except Exception as e:
        logger.warning("[Printer %s] Could not re-apply K-profiles after inlet move: %s", printer_id, e)


async def _retry_unconfirmed_tag_preset(printer_id: int, ams_id: int, tray_id: int, detail: dict) -> None:
    """Send a spool's own preset over the tag's profile once more when it did not take (#4037).

    ``tag_preset.claim_retry`` decides; the send goes the way a Re-read RFID
    sends it, for inventory and Spoolman spools alike. On a slot feeding a
    running print it waits until the print is over: the printer refuses slot
    changes then (#3434).
    """
    from backend.app.services import tag_preset

    state = printer_manager.get_status(printer_id)
    printing_now = (getattr(state, "state", "") or "").upper() in ("RUNNING", "PAUSE")
    if not tag_preset.claim_retry(printer_id, ams_id, tray_id, str(detail.get("expected_tray_info_idx") or "")):
        return
    if printing_now and _slot_feeds_print(printer_id, ams_id, tray_id):
        tag_preset.hold_for_print(printer_id, ams_id, tray_id)
        return
    logging.getLogger(__name__).info(
        "Spool preset on printer %d AMS%d-T%d did not take; sending it once more when the AMS is idle",
        printer_id,
        ams_id,
        tray_id,
    )
    # A refusal comes while the AMS loads (#4037): the retry waits for the load
    # to end, which takes longer than the read-back window on a P3C.
    await tag_preset.send_when_ams_settled(printer_id, ams_id, tray_id, None)


async def _broadcast_assignment_verified(printer_id: int, ams_id: int, tray_id: int, verified: bool, detail: dict):
    """Surface the read-back result of a spool assignment to the UI (#2582).

    The MQTT client confirms (or fails to confirm) that the tray telemetry
    echoed back the filament id we pushed. We relay that as a websocket
    event so the frontend can toast "loaded" / "assignment didn't take"
    instead of the historic silent fire-and-forget, which made the
    AMS→Studio hand-off feel random to users.
    """
    try:
        from backend.app.services.spool_assignment_notifications import (
            _slot_label_from_global_tray,
        )

        layout = printer_tray_layout(printer_id, printer_manager)
        global_id = layout.tray_from_slot_key(ams_id, tray_id)
        slot_label = _slot_label_from_global_tray(global_id, layout)

        printer_info = printer_manager.get_printer(printer_id)
        printer_name = printer_info.name if printer_info else f"Printer {printer_id}"

        await ws_manager.broadcast(
            {
                "type": "spool_assignment_verified",
                "printer_id": printer_id,
                "printer_name": printer_name,
                "ams_id": ams_id,
                "tray_id": tray_id,
                "slot": slot_label,
                "verified": verified,
                # Present on success: False means the filament setting landed
                # but the K-profile (cali_idx) did not — the reporter's exact
                # "loaded but no flow profile" symptom.
                "kprofile_applied": detail.get("kprofile_applied", True),
            }
        )
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Failed to broadcast assignment verification for printer %d AMS%d-T%d: %s",
            printer_id,
            ams_id,
            tray_id,
            e,
        )


async def _on_assignment_verified(printer_id: int, ams_id: int, tray_id: int, verified: bool, detail: dict) -> None:
    """The read-back of a spool assignment (#2582): told to the UI, and a preset sent over the tag that did not take is sent once more (#4037)."""
    await _broadcast_assignment_verified(printer_id, ams_id, tray_id, verified, detail)
    if not verified:
        await _retry_unconfirmed_tag_preset(printer_id, ams_id, tray_id, detail)


def _slot_feeds_print(printer_id: int, ams_id: int, tray_id: int) -> bool:
    """Is this slot the one feeding the printer right now?

    ``tray_now`` names one slot for the whole printer, so on a dual-nozzle
    machine each extruder's own fed slot is asked as well. Only meaningful
    while a print runs; the caller checks that.
    """
    status = printer_manager.get_status(printer_id)
    if status is None:
        return False
    global_id = printer_tray_layout(printer_id, printer_manager).tray_from_slot_key(ams_id, tray_id)
    if getattr(status, "tray_now", None) == global_id:
        return True
    slots = getattr(status, "extruder_slots", None) or {}
    return any(slot.has_filament and slot.holds(ams_id, tray_id) for slot in slots.values())


def _tray_reports_no_filament(color: str, tray_type: str) -> bool:
    """Does this tray report carry no filament data at all?

    No type, and a colour that is either empty or ``00000000``: firmware sends
    both for a blank slot, and ``00000000`` is what Bambuddy's own slot reset
    writes. A reconnect mid-print brought it in that form and got past every
    guard that only knew the empty string (#3526). A clear spool also reports
    ``00000000``, but always with a type, so it is not blank.
    """
    return not tray_type.strip() and color.strip().upper() in ("", "00000000")


def _tray_shows_spool(tray: dict, spool, colors_similar=None) -> bool:
    """Whether a tray reports a spool's material and colour (exact colour without colors_similar).

    Both types reduced to what a slot carries, as the fingerprint check does:
    a "PLA+" spool is configured, and reported back, as "PLA" (#2902).
    """
    tray_type = printer_filament_type(str(tray.get("tray_type") or "")).strip().upper()
    spool_types = {printer_filament_type(spool.material or "").strip().upper()}
    if spool.slicer_filament_name:
        spool_types.add(printer_filament_type(spool.slicer_filament_name).strip().upper())
    if not tray_type or tray_type not in spool_types:
        return False
    tray_rgb = str(tray.get("tray_color") or "").strip().upper()[:6]
    spool_rgb = str(spool.rgba or "").strip().upper()[:6]
    if len(tray_rgb) < 6 or len(spool_rgb) < 6:
        return False
    return colors_similar(tray_rgb, spool_rgb) if colors_similar else tray_rgb == spool_rgb


async def _tag_left_from_another_spool(db, spool, tray: dict, colors_similar) -> bool:
    """Whether a tray's tag is left from the spool before the assigned one (#4160).

    That is when the assigned spool has no tag of its own and the tray shows its
    material and colour, and the spool the tag belongs to, archived or not,
    doesn't look like that. Two spools alike give no such sign, so a real swap
    between them still goes by the tag. A tag no spool has says nothing either
    way, and the tray showing the assigned spool decides.
    """
    if (spool.tag_uid or "").strip("0") or (spool.tray_uuid or "").strip("0"):
        return False
    if not _tray_shows_spool(tray, spool):
        return False
    from sqlalchemy import func, or_, select

    from backend.app.models.spool import Spool

    tag = str(tray.get("tag_uid") or "").strip().upper()
    uuid = str(tray.get("tray_uuid") or "").strip().upper()
    conditions = []
    if uuid.strip("0"):
        conditions.append(func.upper(Spool.tray_uuid) == uuid)
    if tag.strip("0"):
        conditions.append(func.upper(Spool.tag_uid) == tag)
    holders = (await db.execute(select(Spool).where(or_(*conditions)).limit(2))).scalars().all()
    return not any(_tray_shows_spool(tray, holder, colors_similar) for holder in holders)


async def _unlink_stale_assignments(printer_id: int, ams_data: list, printing_now: bool) -> None:
    """Unlink built-in inventory assignments whose slot no longer holds their spool.

    Runs from ``on_ams_change`` and, for removals held by ``slot_unlink_grace``,
    from the delayed re-check -- which is why it takes the AMS data and print
    state as arguments instead of reading them from the push (#3186).
    """
    logger = logging.getLogger(__name__)

    from backend.app.utils.ams_slot_colors import slot_colors
    from backend.app.utils.color_utils import colors_similar as _colors_similar

    # Auto-unlink spool assignments with stale fingerprints. Under the
    # per-printer assignment lock since #3186: the held-removal re-check runs
    # this outside any MQTT push, so it can now overlap one.
    try:
        async with get_ams_assignment_lock(printer_id), async_session() as db:
            from sqlalchemy.orm import selectinload

            from backend.app.api.routes.inventory import _find_tray_in_ams_data
            from backend.app.models.spool import Spool as _Spool
            from backend.app.models.spool_assignment import SpoolAssignment as SA
            from backend.app.services.ams_slot_presence import spool_present
            from backend.app.services.inventory_mode import spoolman_owns_assignments

            # Built-in assignments only. Since #2812 they survive a switch to
            # Spoolman mode rather than being deleted by it, and this pass ends
            # in ``db.delete`` — left ungated it would unlink them one slot at a
            # time as the AMS contents changed under the other mode, undoing the
            # preservation more slowly but just as completely.
            assignments = []
            if not await spoolman_owns_assignments(db):
                result = await db.execute(
                    select(SA)
                    .where(SA.printer_id == printer_id)
                    .options(selectinload(SA.spool).selectinload(_Spool.k_profiles))
                )
                assignments = result.scalars().all()
            # ``printing_now`` (top of this function) keeps a runout from
            # unlinking the spool that fed the print — the next idle-time pass
            # unlinks it if the user really did take it out.
            stale = []
            # Removals this pass is holding rather than unlinking (#3186).
            held: set[tuple] = set()
            for assignment in assignments:
                # External spool assignments (ams_id=255) live in vt_tray, not AMS data
                if assignment.ams_id == 255:
                    ps = printer_manager.get_status(printer_id)
                    vt_tray_raw = ps.raw_data.get("vt_tray", []) if ps else []
                    ext_id = external_tray_id(assignment.tray_id)  # 0→254, 1→255, rack 2-8→247-253
                    current_tray = None
                    for vt in vt_tray_raw:
                        if isinstance(vt, dict) and int(vt.get("id", 254)) == ext_id:
                            current_tray = vt
                            break
                    if not current_tray:
                        # vt_tray data may not have arrived yet — keep assignment
                        continue
                else:
                    current_tray = _find_tray_in_ams_data(ams_data, assignment.ams_id, assignment.tray_id)
                    if not current_tray and not any(
                        isinstance(unit, dict) and str(unit.get("id")) == str(assignment.ams_id)
                        for unit in ams_data or []
                    ):
                        # The whole unit is missing, which an X2D reports after
                        # every power-on and sometimes for an hour (#4040). That
                        # says nothing about its slots: keep the assignment and
                        # let the first push that lists the unit decide.
                        continue
                if not current_tray:
                    if printing_now:
                        logger.info(
                            "Auto-unlink skipped: spool %d AMS%d-T%d — slot empty during a running print (runout?)",
                            assignment.spool_id,
                            assignment.ams_id,
                            assignment.tray_id,
                        )
                        continue
                    # A whole AMS unit can drop out of one push and come back in
                    # the next; only a slot that stays gone is a removal (#3186).
                    hold_key = ("inventory", assignment.ams_id, assignment.tray_id, assignment.spool_id)
                    if not slot_unlink_grace.removal_confirmed(printer_id, hold_key):
                        held.add(hold_key)
                        logger.info(
                            "Auto-unlink held: spool %d AMS%d-T%d — tray not found in AMS data; "
                            "unlinking if it is still gone in %ds",
                            assignment.spool_id,
                            assignment.ams_id,
                            assignment.tray_id,
                            int(slot_unlink_grace.GRACE_SECONDS),
                        )
                        continue
                    logger.info(
                        "Auto-unlink: spool %d AMS%d-T%d — tray not found in AMS data (slot empty?)",
                        assignment.spool_id,
                        assignment.ams_id,
                        assignment.tray_id,
                    )
                    stale.append(assignment)  # Slot empty
                elif _is_bambu_uuid(current_tray.get("tray_uuid", "")):
                    # A Bambu Lab spool is in this slot — check if it's the same spool
                    # that's currently assigned. If yes, keep the assignment (avoids
                    # unnecessary unlink/re-assign/ams_filament_setting cycle that clears
                    # the printer's filament preset on every startup).
                    tray_uuid = current_tray.get("tray_uuid", "")
                    tag_uid = current_tray.get("tag_uid", "")
                    spool = assignment.spool
                    spool_matches = False
                    if spool:
                        if (spool.tray_uuid and spool.tray_uuid.upper() == tray_uuid.upper()) or (
                            spool.tag_uid
                            and tag_uid
                            and tag_uid != "0000000000000000"
                            and spool.tag_uid.upper() == tag_uid.upper()
                        ):
                            spool_matches = True
                    if spool_matches:
                        # Same BL spool still in slot — keep assignment, update fingerprint if needed
                        cur_color = current_tray.get("tray_color", "")
                        cur_type = current_tray.get("tray_type", "")
                        fp_color = assignment.fingerprint_color or ""
                        fp_type = assignment.fingerprint_type or ""
                        if cur_color.upper() != fp_color.upper() or cur_type.upper() != fp_type.upper():
                            assignment.fingerprint_color = cur_color
                            assignment.fingerprint_type = cur_type
                            logger.debug(
                                "Auto-unlink: spool %d AMS%d-T%d — same BL spool, updated fingerprint",
                                assignment.spool_id,
                                assignment.ams_id,
                                assignment.tray_id,
                            )
                        # Reloaded: the tag set its own profile again. A spool
                        # with a preset of its own gets that back (#3514).
                        if not (printing_now and _slot_feeds_print(printer_id, assignment.ams_id, assignment.tray_id)):
                            from backend.app.services.tag_preset import apply_internal_spool_preset

                            await apply_internal_spool_preset(
                                db,
                                printer_id=printer_id,
                                ams_id=assignment.ams_id,
                                tray_id=assignment.tray_id,
                                spool=spool,
                                current_tray=current_tray,
                                new_load=False,
                                assigned_by_user_id=assignment.assigned_by_user_id,
                            )
                        continue
                    # A tag left from the spool before, while the slot shows the
                    # assigned spool without a tag: the assignment stays (#4160).
                    if spool and await _tag_left_from_another_spool(db, spool, current_tray, _colors_similar):
                        from backend.app.services.slot_filament_weight import forget_tray_tag

                        forget_tray_tag(current_tray)
                        logger.info(
                            "Auto-unlink skipped: spool %d AMS%d-T%d — the slot shows its material and colour, "
                            "the tag is left from the spool before; dropped the tag (uuid=%s)",
                            assignment.spool_id,
                            assignment.ams_id,
                            assignment.tray_id,
                            tray_uuid,
                        )
                        continue
                    # Different BL spool or unrecognized — unlink so auto-assign can match
                    logger.info(
                        "Auto-unlink: spool %d AMS%d-T%d — different Bambu Lab spool detected (uuid=%s)",
                        assignment.spool_id,
                        assignment.ams_id,
                        assignment.tray_id,
                        tray_uuid,
                    )
                    stale.append(assignment)
                else:
                    cur_color = current_tray.get("tray_color", "")
                    cur_type = current_tray.get("tray_type", "")
                    cur_state = current_tray.get("state")
                    fp_color = assignment.fingerprint_color or ""
                    fp_type = assignment.fingerprint_type or ""

                    # SpoolBuddy pre-config replay: fingerprint_type empty means
                    # the slot was empty when the user pre-assigned via SpoolBuddy
                    # (the firmware drops ams_filament_setting on empty slots, so
                    # MQTT was deferred). The moment any filament gets inserted
                    # — Bambu RFID, 3rd-party, or even an existing-but-now-
                    # reconfigured spool — fire the deferred configuration.
                    # The "loaded" signal is state == 11 (Bambu's "filament fed to
                    # extruder" code) OR, on firmwares that don't use the state
                    # enum meaningfully, a non-empty tray_type when state is
                    # NOT one of the firmware's explicit empty signals (9, 10).
                    # state-only was wrong for firmwares that never set 11 — A1
                    # Mini BMCU 01.07.02.00 and P1S Standard AMS 00.00.06.75 both
                    # always report state=3 — so the replay never fired for them
                    # (#1322). The state ∉ {9,10} guard keeps the firmware's
                    # explicit "empty" signals authoritative over any stale
                    # tray_type that might survive the relay's auto-clearing.
                    #
                    # tray_exist_bits comes first because that guard cannot tell
                    # a firmware "empty" from Bambuddy's own: apply_tray_exist_bits
                    # writes state=9 when the bit is 0 and leaves it there when the
                    # bit returns. A non-RFID spool inserted into a pre-assigned
                    # slot brings no tray_type with it, so the stale 9 made this
                    # expression false forever and the deferred config never fired
                    # — the deadlock #1322 removed from the assign path, still in
                    # place here (#3084, #3100).
                    loaded = spool_present(current_tray) is True or (
                        cur_state == 11 or (cur_state not in (9, 10) and cur_type.strip())
                    )
                    # Not into the slot feeding a running print: the printer refuses
                    # the setting for it (``ams_filament_setting refused``), and a
                    # spool swapped in after a runout sat through one refused send
                    # per AMS change. Held, it fires on the first change once the
                    # print is over (#3434).
                    if (
                        not fp_type.strip()
                        and loaded
                        and assignment.spool
                        and printing_now
                        and _slot_feeds_print(printer_id, assignment.ams_id, assignment.tray_id)
                    ):
                        logger.debug(
                            "Pre-config held for spool %d AMS%d-T%d: the slot is feeding the print",
                            assignment.spool_id,
                            assignment.ams_id,
                            assignment.tray_id,
                        )
                        continue
                    if not fp_type.strip() and loaded and assignment.spool:
                        # The fingerprint ends this replay. Not recorded when nothing
                        # could be sent (no MQTT client, or a printer not connected),
                        # so the next AMS change tries again. An attempt that raised is
                        # recorded as before: it may have sent part of the commands and
                        # would raise again on every change, remain% steps included.
                        configured: bool | None = False
                        try:
                            from backend.app.api.routes.inventory import (
                                apply_spool_to_slot_via_mqtt,
                                load_preset_lookup_user,
                            )
                            from backend.app.core.auth import is_auth_enabled

                            # Whoever made the assignment: their cloud sign-in
                            # resolves a custom preset, which nobody's did here,
                            # so the slot got Generic PLA on insert (#3519). With
                            # login off the shared sign-in applies, as before.
                            replay_user = None
                            if assignment.assigned_by_user_id is not None and await is_auth_enabled(db):
                                replay_user = await load_preset_lookup_user(db, assignment.assigned_by_user_id)

                            configured = await apply_spool_to_slot_via_mqtt(
                                db=db,
                                current_user=replay_user,
                                spool=assignment.spool,
                                printer_id=printer_id,
                                ams_id=assignment.ams_id,
                                tray_id=assignment.tray_id,
                                current_tray_info_idx=current_tray.get("tray_info_idx", ""),
                                current_tray_type=cur_type,
                                current_tray_sub_brands=current_tray.get("tray_sub_brands", ""),
                            )
                        except Exception:
                            logger.exception(
                                "Pre-config apply failed for spool %d on printer %d AMS%d-T%d",
                                assignment.spool_id,
                                printer_id,
                                assignment.ams_id,
                                assignment.tray_id,
                            )
                            configured = None
                        if configured is False:
                            logger.warning(
                                "Pre-config not sent for spool %d on printer %d AMS%d-T%d (printer not connected); "
                                "retrying on the next AMS change",
                                assignment.spool_id,
                                printer_id,
                                assignment.ams_id,
                                assignment.tray_id,
                            )
                        else:
                            if configured:
                                logger.info(
                                    "SpoolBuddy pre-config applied on insert: spool %d → printer %d AMS%d-T%d",
                                    assignment.spool_id,
                                    printer_id,
                                    assignment.ams_id,
                                    assignment.tray_id,
                                )
                            assignment.fingerprint_color = cur_color
                            assignment.fingerprint_type = cur_type
                        continue

                    if not _colors_similar(cur_color, fp_color) or cur_type.upper() != fp_type.upper():
                        # Blank tray data mid-print is a runout, not a swap: the
                        # firmware clears colour and type when it unloads a spool
                        # it just emptied. Unlinking here would erase the record
                        # of which spool fed the print so far.
                        if printing_now and _tray_reports_no_filament(cur_color, cur_type):
                            logger.info(
                                "Auto-unlink skipped: spool %d AMS%d-T%d — tray data cleared during a running print "
                                "(runout?)",
                                assignment.spool_id,
                                assignment.ams_id,
                                assignment.tray_id,
                            )
                            continue
                        # Same reasoning off the print, on firmware's own say-so:
                        # a blank tray report from a slot whose tray_exist_bits
                        # bit is set describes a spool the AMS cannot identify —
                        # a non-RFID one, or one whose slot was reset — not a
                        # spool that was taken out. Deleting the assignment there
                        # threw away the identity the user had supplied, which is
                        # the only place it existed (#3100). A slot the bit calls
                        # empty, or one that carries no bit at all, still unlinks.
                        #
                        # Unless the slot was reported empty first: a removal
                        # already held means a spool came out and another went
                        # in, so the blank report keeps the hold running below
                        # rather than cancelling it (#3186).
                        if (
                            spool_present(current_tray) is True
                            and _tray_reports_no_filament(cur_color, cur_type)
                            and not slot_unlink_grace.is_held(
                                printer_id,
                                ("inventory", assignment.ams_id, assignment.tray_id, assignment.spool_id),
                            )
                        ):
                            logger.info(
                                "Auto-unlink skipped: spool %d AMS%d-T%d — slot still occupied, "
                                "tray reports no filament data yet",
                                assignment.spool_id,
                                assignment.ams_id,
                                assignment.tray_id,
                            )
                            continue
                        # A blank report the presence bit does not vouch for is
                        # still only one push. An idle X1C cleared a whole AMS
                        # unit's bits, colour and type for a moment and lost
                        # four saved assignments that way (#3186); unlink only
                        # if the slot is still blank after the grace period.
                        if _tray_reports_no_filament(cur_color, cur_type):
                            hold_key = ("inventory", assignment.ams_id, assignment.tray_id, assignment.spool_id)
                            if not slot_unlink_grace.removal_confirmed(printer_id, hold_key):
                                held.add(hold_key)
                                logger.info(
                                    "Auto-unlink held: spool %d AMS%d-T%d — tray reports no filament data; "
                                    "unlinking if it is still blank in %ds",
                                    assignment.spool_id,
                                    assignment.ams_id,
                                    assignment.tray_id,
                                    int(slot_unlink_grace.GRACE_SECONDS),
                                )
                                continue
                        # Fingerprint mismatch — but check if tray now matches the
                        # assigned spool (e.g. auto-configure changed the tray).
                        # Both sides are reduced to the type the slot can carry
                        # before comparing: the assign path writes that rather
                        # than the spool's raw material (#2902), so a spool whose
                        # material is a product line — "PLA+", "HTPLA" — reports
                        # back as "PLA" and would otherwise fail this check and
                        # be auto-unlinked from the slot it was just assigned to.
                        # Reducing the printer's side too keeps slots configured
                        # by an older Bambuddy, still reporting "PLA+", matching.
                        spool = assignment.spool
                        if spool:
                            spool_color = (spool.rgba or "FFFFFFFF").upper()
                            # Two ways the assign path can have arrived at the
                            # slot's type, so both count as "we wrote this".
                            # The material column is one; the spool's preset is
                            # the other, and it outranks the material when the
                            # spool has one -- a spool whose material says PLA
                            # and whose preset is "Bambu PLA Aero" puts
                            # PLA-AERO in the slot (#2902). Read from the stored
                            # preset name rather than resolving the preset,
                            # because this runs on every AMS push and a cloud
                            # lookup here would be both slow and unavailable on
                            # the unauthenticated replay path.
                            spool_types = {printer_filament_type(spool.material).upper()}
                            if spool.slicer_filament_name:
                                spool_types.add(printer_filament_type(spool.slicer_filament_name).upper())
                            # An imported local preset stores its type outright,
                            # which is what the assign path used -- and the name
                            # above may be unset. One keyed read, and only on a
                            # mismatch, which is rare.
                            #
                            # slicer_filament is free text up to fifty characters,
                            # so the digits have to be checked against the range
                            # of the integer primary key they are about to be
                            # compared with. Postgres raises on an out-of-range
                            # integer rather than simply not matching, and that
                            # would poison this session and abandon the rest of
                            # the cleanup pass.
                            lp_ref = (spool.slicer_filament or "").strip()
                            if lp_ref.isdigit() and int(lp_ref) <= 2147483647:
                                from backend.app.models.local_preset import LocalPreset as _LP

                                lp_type = await db.scalar(select(_LP.filament_type).where(_LP.id == int(lp_ref)))
                                if lp_type:
                                    spool_types.add(printer_filament_type(lp_type).upper())
                            # A support spool went in with the slicer's suffix
                            # ("PLA-S") that none of the above carries (#3559).
                            # A spool made from a support RFID tray has its
                            # material as "Support For PLA", so that counts too.
                            support_name = (
                                f"{spool.slicer_filament_name or ''} {spool.material or ''} {spool.subtype or ''}"
                            )
                            spool_types |= {
                                support_filament_type(t, spool.slicer_filament, support_name).upper()
                                for t in spool_types
                            }
                            # A multi-colour spool goes to a printer that reads
                            # cols with all its colours (#3767); the slot may
                            # report any of them. Other printers get rgba only,
                            # so there a stop is another spool.
                            spool_colors = [spool_color]
                            if getattr(printer_manager.get_status(printer_id), "manual_multi_color", False) is True:
                                spool_colors += slot_colors(spool.rgba, spool.extra_colors)[0]
                            if (
                                any(_colors_similar(cur_color, c) for c in spool_colors)
                                and printer_filament_type(cur_type).upper() in spool_types
                            ):
                                logger.info(
                                    "Auto-unlink: spool %d AMS%d-T%d — fingerprint mismatch but tray matches spool, updating fp",
                                    assignment.spool_id,
                                    assignment.ams_id,
                                    assignment.tray_id,
                                )
                                assignment.fingerprint_color = cur_color
                                assignment.fingerprint_type = cur_type
                                continue
                        logger.info(
                            "Auto-unlink: spool %d AMS%d-T%d — fingerprint mismatch (cur=%s/%s fp=%s/%s spool=%s/%s)",
                            assignment.spool_id,
                            assignment.ams_id,
                            assignment.tray_id,
                            cur_color,
                            cur_type,
                            fp_color,
                            fp_type,
                            spool.rgba if spool else "?",
                            spool.material if spool else "?",
                        )
                        stale.append(assignment)  # Spool changed
            slot_unlink_grace.settle(printer_id, "inventory", held)
            # Snapshot slots before delete — ORM attribute access after the
            # commit would refresh against a deleted row.
            unlinked_slots = [(a.ams_id, a.tray_id) for a in stale]
            for a in stale:
                await db.delete(a)
            if stale:
                logger.info("Auto-unlinked %d stale spool assignments for printer %d", len(stale), printer_id)
            # Commit any changes (stale deletions and/or fingerprint updates)
            await db.commit()
            # Tell open browsers the assignment is gone (#2575). Only the manual
            # REST assign/unassign endpoints broadcast this event; without it the
            # frontend's spool-assignments cache keeps rendering the unlinked
            # spool on the slot until an unrelated refetch — which reads exactly
            # like "the fix didn't work" (reporter verified: a browser refresh
            # after the swap showed the correct state all along).
            for ams_id, tray_id in unlinked_slots:
                await ws_manager.broadcast(
                    {
                        "type": "spool_assignment_changed",
                        "printer_id": printer_id,
                        "ams_id": ams_id,
                        "tray_id": tray_id,
                    }
                )
    except Exception as e:
        logger.warning("Spool assignment cleanup failed: %s", e, exc_info=True)


async def _expire_spoolman_empty_slots(printer_id: int, ams_data: list, printing_now: bool) -> None:
    """Delete Spoolman slot rows whose held removal has run its grace period.

    The Spoolman half of the #3186 re-check. The full sync in ``on_ams_change``
    talks to Spoolman for every tray; this only needs the local rows, so it
    repeats that pass's empty-slot decision -- a tray with no type or no colour
    (``parse_ams_tray`` returns None for exactly those), not during a print, and
    not in a slot the presence bit calls occupied -- and nothing else.
    """
    logger = logging.getLogger(__name__)
    try:
        async with async_session() as db:
            from backend.app.api.routes.settings import get_setting
            from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
            from backend.app.services.ams_slot_presence import spool_present

            enabled = await get_setting(db, "spoolman_enabled")
            if not enabled or enabled.lower() != "true":
                return
            sync_mode = await get_setting(db, "spoolman_sync_mode")
            if sync_mode and sync_mode != "auto":
                return

            trays: dict[tuple[int, int], dict] = {}
            for ams_unit in ams_data or []:
                if not isinstance(ams_unit, dict):
                    continue
                for tray in ams_unit.get("tray", []):
                    if isinstance(tray, dict):
                        trays[(int(ams_unit.get("id", 0)), int(tray.get("id", 0)))] = tray

            rows = (
                (
                    await db.execute(
                        select(SpoolmanSlotAssignment).where(SpoolmanSlotAssignment.printer_id == printer_id)
                    )
                )
                .scalars()
                .all()
            )
            held: set[tuple] = set()
            expired: list[tuple[int, int]] = []
            for row in rows:
                tray = trays.get((row.ams_id, row.tray_id))
                if tray is None or printing_now:
                    continue
                if (tray.get("tray_type") or "").strip() and (tray.get("tray_color") or "").strip():
                    continue
                hold_key = ("spoolman", row.ams_id, row.tray_id, row.spoolman_spool_id)
                if spool_present(tray) is True and not slot_unlink_grace.is_held(printer_id, hold_key):
                    continue
                if slot_unlink_grace.removal_confirmed(printer_id, hold_key):
                    expired.append((row.ams_id, row.tray_id))
                else:
                    held.add(hold_key)
            slot_unlink_grace.settle(printer_id, "spoolman", held)
            if not expired:
                return
            # A statement rather than ORM deletes, like the sync pass: the two
            # can overlap, and a row the other already removed must not fail
            # this commit.
            for ams_id, tray_id in expired:
                await db.execute(
                    delete(SpoolmanSlotAssignment).where(
                        SpoolmanSlotAssignment.printer_id == printer_id,
                        SpoolmanSlotAssignment.ams_id == ams_id,
                        SpoolmanSlotAssignment.tray_id == tray_id,
                    )
                )
            await db.commit()
            logger.info("Unlinked %d Spoolman slot(s) that stayed empty for printer %d", len(expired), printer_id)
            for ams_id, tray_id in expired:
                await ws_manager.broadcast(
                    {
                        "type": "spool_assignment_changed",
                        "printer_id": printer_id,
                        "ams_id": ams_id,
                        "tray_id": tray_id,
                    }
                )
    except Exception as e:
        logger.warning("Spoolman slot re-check failed for printer %s: %s", printer_id, e, exc_info=True)


async def _replay_spoolman_pending_configs(printer_id: int, ams_data: list, printing_now: bool) -> None:
    """Configure the Spoolman slots whose configuration did not reach the printer.

    The Spoolman half of the built-in replay in ``_unlink_stale_assignments``:
    a spool assigned while the printer was offline is marked ``pending_config``
    (#3771), and the first AMS report with the slot loaded sends what the
    assign could not. Not into the slot feeding a running print, which the
    printer refuses (#3434). Still pending when nothing could be sent again;
    an attempt that raised ends it, as the built-in replay does.
    """
    logger = logging.getLogger(__name__)
    try:
        async with async_session() as db:
            from backend.app.api.routes.settings import get_setting
            from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

            enabled = await get_setting(db, "spoolman_enabled")
            if not enabled or enabled.lower() != "true":
                return
            rows = (
                (
                    await db.execute(
                        select(SpoolmanSlotAssignment).where(
                            SpoolmanSlotAssignment.printer_id == printer_id,
                            SpoolmanSlotAssignment.pending_config.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )
            status = printer_manager.get_status(printer_id)
            if not rows or status is None or not status.connected:
                return

            from backend.app.api.routes.inventory import _find_tray_in_ams_data, load_preset_lookup_user
            from backend.app.api.routes.spoolman_inventory import (
                _get_client,
                _map_spoolman_spool,
                apply_spoolman_spool_to_slot,
            )
            from backend.app.core.auth import is_auth_enabled
            from backend.app.services.ams_slot_presence import spool_present

            auth_enabled = await is_auth_enabled(db)
            client = None
            for row in rows:
                if row.ams_id == 255:
                    ext_id = external_tray_id(row.tray_id)
                    tray = next(
                        (
                            vt
                            for vt in (status.raw_data or {}).get("vt_tray") or []
                            if isinstance(vt, dict) and int(vt.get("id", 254)) == ext_id
                        ),
                        None,
                    )
                else:
                    tray = _find_tray_in_ams_data(ams_data, row.ams_id, row.tray_id)
                if not tray:
                    continue
                # "Loaded" as the built-in replay reads it.
                tray_state = tray.get("state")
                loaded = spool_present(tray) is True or (
                    tray_state == 11 or (tray_state not in (9, 10) and (tray.get("tray_type") or "").strip())
                )
                if not loaded or (printing_now and _slot_feeds_print(printer_id, row.ams_id, row.tray_id)):
                    continue
                if client is None:
                    client = await _get_client(db)
                user = None
                if row.assigned_by_user_id is not None and auth_enabled:
                    user = await load_preset_lookup_user(db, row.assigned_by_user_id)
                configured: bool | None
                try:
                    spool = await client.get_spool(row.spoolman_spool_id)
                    configured = await apply_spoolman_spool_to_slot(
                        db,
                        current_user=user,
                        mapped=_map_spoolman_spool(spool),
                        spoolman_spool_id=row.spoolman_spool_id,
                        printer_id=printer_id,
                        ams_id=row.ams_id,
                        tray_id=row.tray_id,
                        spool=spool,
                        client=client,
                    )
                except Exception:
                    logger.exception(
                        "Pending config failed for Spoolman spool %d on printer %d AMS%d-T%d",
                        row.spoolman_spool_id,
                        printer_id,
                        row.ams_id,
                        row.tray_id,
                    )
                    configured = None
                if configured is False:
                    continue
                if configured:
                    logger.info(
                        "Pending config sent: Spoolman spool %d → printer %d AMS%d-T%d",
                        row.spoolman_spool_id,
                        printer_id,
                        row.ams_id,
                        row.tray_id,
                    )
                # Only while the slot still holds that spool: an assign made
                # meanwhile has its own pending state.
                await db.execute(
                    update(SpoolmanSlotAssignment)
                    .where(
                        SpoolmanSlotAssignment.id == row.id,
                        SpoolmanSlotAssignment.spoolman_spool_id == row.spoolman_spool_id,
                    )
                    .values(pending_config=False)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
    except Exception as e:
        logger.warning("Spoolman pending-config replay failed for printer %s: %s", printer_id, e)


async def _recheck_held_unlinks(printer_id: int) -> None:
    """Re-run just the slot cleanup against the printer's current AMS state.

    Scheduled by ``slot_unlink_grace`` when it holds a removal. The unlink
    passes otherwise run only when the AMS hash changes, and a slot that went
    empty and stayed empty may never change it again.
    """
    status = printer_manager.get_status(printer_id)
    # A disconnected printer's state is its last report, not a new one: acting
    # on it would "confirm" a removal nobody has seen for the whole grace
    # period. Leave the holds; the first push after reconnecting decides.
    if status is None or not status.connected:
        return
    ams_raw = status.raw_data.get("ams")
    ams_data = ams_raw.get("ams", []) if isinstance(ams_raw, dict) else ams_raw if isinstance(ams_raw, list) else []
    printing_now = (getattr(status, "state", "") or "").upper() in ("RUNNING", "PAUSE")
    await _unlink_stale_assignments(printer_id, ams_data, printing_now)
    await _expire_spoolman_empty_slots(printer_id, ams_data, printing_now)


slot_unlink_grace.set_recheck(_recheck_held_unlinks)


def _tagged_external_units(printer_id: int) -> list[dict]:
    """The printer's external inputs whose spool has an RFID tag, as one unit (#3992).

    An external input could not read tags until the H3C: a spool in an AMS 3H
    dryer slot that feeds its hotend through the bypass inlet is reported on
    that hotend's external input, tag and all, and the AMS slot reads empty.
    The unit has id 255 and each tray the index the input is stored under, as
    every external assignment is, so the AMS tray loops treat it like an AMS
    slot. Inputs without a tag stay out: on every other printer they never
    carry one, and matching untagged inventory spools to them is not wanted.
    """
    from backend.app.services.spool_tag_matcher import is_valid_tag

    state = printer_manager.get_status(printer_id)
    vt_tray = (getattr(state, "raw_data", None) or {}).get("vt_tray") if state else None
    if isinstance(vt_tray, dict):
        vt_tray = [vt_tray]
    if not isinstance(vt_tray, list):
        return []
    trays = []
    for vt in vt_tray:
        if not isinstance(vt, dict) or not vt.get("tray_type"):
            continue
        try:
            vt_id = int(vt.get("id", ""))
        except (TypeError, ValueError):
            continue
        if not is_external_tray(vt_id, rack=True):
            continue
        if not is_valid_tag(vt.get("tag_uid") or "", vt.get("tray_uuid") or ""):
            continue
        trays.append({**vt, "id": external_slot_index(vt_id)})
    return [{"id": EXTERNAL_AMS_ID, "tray": trays}] if trays else []


async def on_ams_change(printer_id: int, ams_data: list):
    """Handle AMS data changes - sync to Spoolman if enabled and auto mode."""
    logger = logging.getLogger(__name__)

    # Snapshot BEFORE any await: if a print is active, or a finished one is
    # still being charged, skip weight sync later. on_print_complete may pop
    # _active_sessions during our awaits (#880).
    from backend.app.services.usage_tracker import printer_is_charging

    _print_active = printer_is_charging(printer_id)

    # A slot that reports empty while a print is running is a filament runout,
    # not a spool swap: the spool is still physically in the AMS, just
    # consumed. Dropping either inventory backend's slot link there loses the
    # only record of which spool fed the print, so the completion path can't
    # charge the runout segment to anything. Both cleanup passes below consult
    # this; computed once, up front, so neither depends on the other having run.
    _unlink_state = printer_manager.get_status(printer_id)
    printing_now = (getattr(_unlink_state, "state", "") or "").upper() in ("RUNNING", "PAUSE")
    # The session alone is not enough: a restart that finds a stale persisted
    # session registers none for the print that is running.
    _print_active = _print_active or printing_now

    # A slot that reports empty starts a new load for the preset-over-tag check (#3514).
    from backend.app.services.tag_preset import forget_empty_slots

    forget_empty_slots(printer_id, ams_data)

    # MQTT relay - publish AMS change
    try:
        printer_info = printer_manager.get_printer(printer_id)
        if printer_info:
            await mqtt_relay.on_ams_change(printer_id, printer_info.name, printer_info.serial_number, ams_data)
    except Exception:
        pass  # Don't fail AMS callback if MQTT fails

    # Broadcast AMS change via WebSocket (bypasses status_key deduplication)
    # This ensures frontend gets immediate updates when AMS slots are configured
    try:
        state = printer_manager.get_status(printer_id)
        if state:
            logger.info("[Printer %s] Broadcasting AMS change via WebSocket", printer_id)
            await ws_manager.send_printer_status(
                printer_id,
                printer_state_to_dict(
                    state,
                    printer_id,
                    printer_manager.get_model(printer_id),
                    printer_manager.get_drying_targets(printer_id),
                ),
            )
    except Exception as e:
        logger.warning("Failed to broadcast AMS change for printer %s: %s", printer_id, e)

    await _unlink_stale_assignments(printer_id, ams_data, printing_now)
    await _replay_spoolman_pending_configs(printer_id, ams_data, printing_now)

    # Spools whose tag this pass assigned to a slot; their other slots are
    # released below, once this printer's lock is let go (#3427).
    rfid_assigned: list[tuple[int, tuple[int, int, int]]] = []

    # Auto-manage inventory spools from AMS tray data (skip if Spoolman manages AMS).
    # Serialised per-printer via services/ams_assignment_lock: MQTT bursts can deliver
    # two AMS pushes ~30 ms apart, and without the lock both callbacks read
    # "no existing assignment" for the same (printer, ams, tray) and race to
    # INSERT, hitting the spool_assignment_printer_id_ams_id_tray_id_key
    # unique constraint on Postgres. SQLite's WAL serialises writes so the
    # bug stayed latent there. See services/ams_assignment_lock for details.
    try:
        async with get_ams_assignment_lock(printer_id), async_session() as db:
            from sqlalchemy.orm import selectinload

            from backend.app.api.routes.settings import get_setting
            from backend.app.models.spool import Spool
            from backend.app.models.spool_assignment import SpoolAssignment as SA
            from backend.app.services.spool_tag_matcher import (
                auto_assign_spool,
                create_spool_from_tray,
                find_untagged_candidates,
                get_spool_by_tag,
                is_bambu_tag,
                is_valid_tag,
                link_tag_to_inventory_spool,
                tag_belongs_to_archived_spool,
                untagged_match_is_ambiguous,
            )

            _spoolman_on = await get_setting(db, "spoolman_enabled")
            _auto_add_raw = await get_setting(db, "auto_add_unknown_rfid")
            _auto_add_unknown = _auto_add_raw is None or _auto_add_raw.lower() == "true"
            if not _spoolman_on or _spoolman_on.lower() != "true":
                for ams_unit in [*ams_data, *_tagged_external_units(printer_id)]:
                    if not isinstance(ams_unit, dict):
                        continue
                    ams_id = int(ams_unit.get("id", 0))
                    for tray in ams_unit.get("tray", []):
                        if not isinstance(tray, dict):
                            continue
                        tray_id = int(tray.get("id", 0))
                        tag_uid = tray.get("tag_uid", "")
                        tray_uuid = tray.get("tray_uuid", "")
                        tray_info_idx = tray.get("tray_info_idx", "")
                        if not tray.get("tray_type"):
                            # Slot reported empty — drop any cached unknown-tag
                            # broadcast so reinserting the same spool re-prompts.
                            _clear_unknown_tag_dedup(printer_id, ams_id, tray_id)
                            continue  # Empty slot
                        # Check if assignment already exists for this slot
                        existing = await db.execute(
                            select(SA)
                            .options(selectinload(SA.spool).selectinload(Spool.k_profiles))
                            .where(SA.printer_id == printer_id, SA.ams_id == ams_id, SA.tray_id == tray_id)
                        )
                        existing_assignment = existing.scalar_one_or_none()
                        if existing_assignment:
                            # Sync spool weight_used from AMS remain — only INCREASE, never decrease.
                            # The AMS remain% is low-resolution (integer %, i.e. 10g steps for 1kg spool)
                            # and must not overwrite precise values from the usage tracker (3MF/G-code).
                            # Skip during active prints: the usage tracker handles deduction
                            # precisely via 3MF data on print completion. Without this guard the
                            # AMS remain% SET and the usage tracker ADD both fire from the same
                            # MQTT message, doubling the deduction (#880).
                            if _print_active:
                                continue
                            remain_raw = tray.get("remain")
                            if (
                                remain_raw is not None
                                and existing_assignment.spool
                                and not existing_assignment.spool.weight_locked
                            ):
                                try:
                                    remain_val = int(remain_raw)
                                except (TypeError, ValueError):
                                    remain_val = -1
                                if 1 <= remain_val <= 100:
                                    from backend.app.services import slot_filament_weight as slot_weights
                                    from backend.app.services.slot_filament_weight import is_rfid_tray, reads_as
                                    from backend.app.utils.printer_models import supports_filament_remain_edit

                                    # A slot whose weight is due, or was sent and has not
                                    # shown yet, reports the printer's own estimate or the
                                    # spool before, not this spool: the pass after this
                                    # sends the inventory's weight instead.
                                    if supports_filament_remain_edit(
                                        printer_manager.get_model(printer_id)
                                    ) and not slot_weights.reads_spool(
                                        (printer_id, ams_id, tray_id),
                                        (slot_weights.INVENTORY, existing_assignment.spool_id),
                                        tray,
                                    ):
                                        continue
                                    lw = existing_assignment.spool.label_weight or 1000
                                    new_used = round(lw * (100 - remain_val) / 100.0, 1)
                                    current_used = existing_assignment.spool.weight_used or 0
                                    # The printer rounds its percentage down, so a figure
                                    # that already comes to it is no sign of more use: the
                                    # weight Bambuddy sent the slot reads back up to 1 % low.
                                    if new_used > current_used + 1 and not reads_as(
                                        lw, lw - current_used, remain_val, rfid=is_rfid_tray(tray)
                                    ):
                                        # Rechecked in the statement: the spool was loaded
                                        # before this, and a weight set by hand (or weighed)
                                        # and locked since then must stay (WL-6).
                                        result = cast(
                                            CursorResult,
                                            await db.execute(
                                                update(Spool)
                                                .where(
                                                    Spool.id == existing_assignment.spool_id,
                                                    Spool.weight_locked.is_not(True),
                                                    func.coalesce(Spool.weight_used, 0) < new_used - 1,
                                                )
                                                .values(weight_used=new_used)
                                            ),
                                        )
                                        await db.commit()
                                        if result.rowcount:
                                            logger.info(
                                                "Weight sync: spool %d weight_used %s -> %s (remain=%d)",
                                                existing_assignment.spool_id,
                                                current_used,
                                                new_used,
                                                remain_val,
                                            )
                                            await ws_manager.broadcast({"type": "inventory_changed"})

                            # A K-profile the slot lost (the default K after a reset or
                            # power cycle) is put back by kprofile_drift on the next idle
                            # push; a different real profile was picked on purpose and
                            # stays (#3219, item 44).
                            continue

                        if is_bambu_tag(tag_uid, tray_uuid, tray_info_idx):
                            # BL spool with RFID tag: auto-match → inventory match → auto-create
                            spool = await get_spool_by_tag(db, tag_uid, tray_uuid)
                            # Only a spool already known by this tag is proven to be
                            # here; a material/colour match or a new spool is not
                            # grounds to take it out of other slots (#3427).
                            known_by_tag = spool is not None
                            if not spool and await tag_belongs_to_archived_spool(db, tag_uid, tray_uuid):
                                # An archived spool still in the AMS: the slot
                                # stays free rather than adopting its tag.
                                continue
                            if not spool:
                                # Try matching an untagged inventory spool (same material/color)
                                candidates = await find_untagged_candidates(db, tray)
                                if untagged_match_is_ambiguous(candidates):
                                    # Several spools match and they differ: only the
                                    # user knows which one is in the slot. Ask, whatever
                                    # the auto-add setting says, and leave the slot
                                    # unassigned until they answer (#3658).
                                    await _broadcast_unknown_tag(
                                        printer_id=printer_id,
                                        ams_id=ams_id,
                                        tray_id=tray_id,
                                        tag_uid=tag_uid,
                                        tray_uuid=tray_uuid,
                                        tray_type=tray.get("tray_type"),
                                        tray_color=tray.get("tray_color"),
                                        tray_sub_brands=tray.get("tray_sub_brands"),
                                        tray_info_idx=tray_info_idx,
                                        tray_count=len(ams_unit.get("tray", [])),
                                        candidate_spool_ids=[s.id for s in candidates],
                                    )
                                    continue
                                spool = candidates[0] if candidates else None
                                if spool:
                                    await link_tag_to_inventory_spool(db, spool, tray)
                                elif _auto_add_unknown:
                                    spool = await create_spool_from_tray(db, tray)
                                else:
                                    # Auto-add disabled: surface the slot so the
                                    # user can add it manually via the UI.
                                    await _broadcast_unknown_tag(
                                        printer_id=printer_id,
                                        ams_id=ams_id,
                                        tray_id=tray_id,
                                        tag_uid=tag_uid,
                                        tray_uuid=tray_uuid,
                                        tray_type=tray.get("tray_type"),
                                        tray_color=tray.get("tray_color"),
                                        tray_sub_brands=tray.get("tray_sub_brands"),
                                        tray_info_idx=tray_info_idx,
                                        tray_count=len(ams_unit.get("tray", [])),
                                    )
                                    continue
                            # Slot matched (existing tag, untagged inventory
                            # match, or freshly auto-created spool) — drop any
                            # stale dedup so a future tag swap re-prompts.
                            _clear_unknown_tag_dedup(printer_id, ams_id, tray_id)
                            await auto_assign_spool(
                                printer_id,
                                ams_id,
                                tray_id,
                                spool,
                                printer_manager,
                                db,
                                tray_info_idx=tray_info_idx,
                            )
                            await db.commit()
                            # The tag set its own profile; a spool with a preset of
                            # its own gets that one, as on a manual assign (#3514).
                            # Into the slot feeding the print, once it is over (#4037).
                            if printing_now and _slot_feeds_print(printer_id, ams_id, tray_id):
                                from backend.app.services.tag_preset import hold_for_print

                                hold_for_print(printer_id, ams_id, tray_id)
                            else:
                                from backend.app.services.tag_preset import apply_internal_spool_preset

                                await apply_internal_spool_preset(
                                    db,
                                    printer_id=printer_id,
                                    ams_id=ams_id,
                                    tray_id=tray_id,
                                    spool=spool,
                                    current_tray=tray,
                                    new_load=True,
                                )
                            if known_by_tag:
                                rfid_assigned.append((spool.id, (printer_id, ams_id, tray_id)))
                            await ws_manager.broadcast(
                                {
                                    "type": "spool_auto_assigned",
                                    "printer_id": printer_id,
                                    "ams_id": ams_id,
                                    "tray_id": tray_id,
                                    "spool_id": spool.id,
                                }
                            )
                            logger.info(
                                "RFID auto-assigned spool %d to printer %d AMS%d-T%d",
                                spool.id,
                                printer_id,
                                ams_id,
                                tray_id,
                            )
                        elif is_valid_tag(tag_uid, tray_uuid) and not await tag_belongs_to_archived_spool(
                            db, tag_uid, tray_uuid
                        ):
                            # Non-BL spool with some tag — let user choose (not
                            # an archived one's, whose slot stays free)
                            await _broadcast_unknown_tag(
                                printer_id=printer_id,
                                ams_id=ams_id,
                                tray_id=tray_id,
                                tag_uid=tag_uid,
                                tray_uuid=tray_uuid,
                                tray_type=tray.get("tray_type"),
                                tray_color=tray.get("tray_color"),
                                tray_sub_brands=tray.get("tray_sub_brands"),
                                tray_info_idx=tray_info_idx,
                                tray_count=len(ams_unit.get("tray", [])),
                            )
                        # No-tag slots (generic non-RFID filament) are left alone:
                        # nothing to identify, prompting "+ Add" would just create
                        # ghost spools with empty tags on every confirm.
    except Exception as e:
        logger.warning("RFID spool auto-assign failed: %s", e, exc_info=True)

    if rfid_assigned:
        from backend.app.services.spool_relocation import INTERNAL, release_other_slots

        for spool_id, slot in rfid_assigned:
            try:
                await release_other_slots(INTERNAL, spool_id, slot)
            except Exception as e:
                logger.warning("Releasing spool %s from its other slots failed: %s", spool_id, e, exc_info=True)

    try:
        async with async_session() as db:
            from backend.app.api.routes.settings import get_setting
            from backend.app.models.printer import Printer

            # Check if Spoolman is enabled
            spoolman_enabled = await get_setting(db, "spoolman_enabled")
            if not spoolman_enabled or spoolman_enabled.lower() != "true":
                return

            # Check sync mode
            sync_mode = await get_setting(db, "spoolman_sync_mode")
            if sync_mode and sync_mode != "auto":
                return  # Only sync on auto mode

            _auto_add_raw_sm = await get_setting(db, "auto_add_unknown_rfid")
            auto_add_unknown_rfid = _auto_add_raw_sm is None or _auto_add_raw_sm.lower() == "true"

            # `spoolman_disable_weight_sync` is deprecated (#1119) — weight is now
            # always owned by per-print tracking, never by AMS auto-sync. The
            # setting is still read by the settings UI for backwards compat but
            # has no effect on the sync path here.

            # Get Spoolman URL
            spoolman_url = await get_setting(db, "spoolman_url")
            if not spoolman_url:
                return

            # Get or create Spoolman client
            client = await get_spoolman_client()
            if not client:
                try:
                    client = await init_spoolman_client(spoolman_url)
                except ValueError as exc:
                    logger.warning("Spoolman URL %r rejected by SSRF guard: %s", spoolman_url, exc)
                    return

            # Check if Spoolman is reachable
            if not await client.health_check():
                logger.warning("Spoolman not reachable at %s", spoolman_url)
                return

            # Get printer name for location
            result = await db.execute(select(Printer).where(Printer.id == printer_id))
            printer = result.scalar_one_or_none()
            printer_name = printer.name if printer else f"Printer {printer_id}"

            # OPTIMIZATION: Fetch all spools once before processing trays
            # This eliminates redundant API calls (one per tray) when syncing multiple trays
            logger.debug("[Printer %s] Fetching spools cache for AMS sync...", printer_id)
            try:
                cached_spools = await client.get_spools()
                logger.debug("[Printer %s] Cached %d spools for batch sync", printer_id, len(cached_spools))
            except Exception as e:
                logger.error(
                    "[Printer %s] Failed to fetch spools cache after retries, aborting AMS sync: %s",
                    printer_id,
                    e,
                )
                return

            # Load inventory weights as fallback (when AMS MQTT data lacks remain values)
            from sqlalchemy.orm import selectinload

            from backend.app.models.spool_assignment import SpoolAssignment
            from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
            from backend.app.services.ams_slot_presence import spool_present
            from backend.app.services.inventory_mode import spoolman_owns_assignments

            # Built-in remaining weight, used by sync_ams_tray only when the
            # firmware reports an unusable remain%/tray_weight for a slot.
            #
            # Left empty since #2812. This block runs in Spoolman mode only,
            # and until then the built-in table was emptied on the switch, so
            # there was never anything here to read and the fallback was inert.
            # Preserving those rows makes it live again, and it is keyed by slot
            # rather than by spool: after a mode switch the tray may well hold
            # different filament, and ``create_spool`` writes ``remaining_weight``
            # unconditionally, so a stale figure would be seeded into a brand new
            # Spoolman spool. Deliberately kept inert rather than deleted, so the
            # intent survives for whoever revisits the cross-mode fallback.
            inventory_weights: dict[tuple[int, int], float] = {}
            if not await spoolman_owns_assignments(db):
                try:
                    assign_result = await db.execute(
                        select(SpoolAssignment)
                        .options(selectinload(SpoolAssignment.spool))
                        .where(SpoolAssignment.printer_id == printer_id)
                    )
                    for assignment in assign_result.scalars().all():
                        spool = assignment.spool
                        if spool and spool.label_weight > 0:
                            remaining = max(0.0, spool.label_weight - (spool.weight_used or 0))
                            inventory_weights[(assignment.ams_id, assignment.tray_id)] = remaining
                except Exception as e:
                    logger.warning("Could not load inventory weights for printer %s: %s", printer_id, e)

            # Load existing Spoolman slot assignments for the no-RFID fallback path
            spoolman_slot_map: dict[tuple[int, int], int] = {}
            slot_map_read = False
            try:
                slot_result = await db.execute(
                    select(SpoolmanSlotAssignment).where(SpoolmanSlotAssignment.printer_id == printer_id)
                )
                for slot in slot_result.scalars().all():
                    spoolman_slot_map[(slot.ams_id, slot.tray_id)] = slot.spoolman_spool_id
                slot_map_read = True
            except Exception as e:
                logger.warning("Could not load Spoolman slot assignments for printer %s: %s", printer_id, e)

            # Sync each AMS tray and collect slot changes for DB persistence
            synced = 0
            slot_changes: list[tuple[int, int, int]] = []  # (ams_id, tray_id, spoolman_spool_id) to upsert
            empty_slots: list[tuple[int, int]] = []  # (ams_id, tray_id) whose tray is now empty
            spoolman_held: set[tuple] = set()  # removals held for the grace period (#3186)
            for ams_unit in [*ams_data, *_tagged_external_units(printer_id)]:
                if not isinstance(ams_unit, dict):
                    continue
                ams_id = int(ams_unit.get("id", 0))
                trays = ams_unit.get("tray", [])

                for tray_data in trays:
                    if not isinstance(tray_data, dict):
                        continue
                    tray_id_raw = int(tray_data.get("id", 0))
                    tray = client.parse_ams_tray(ams_id, tray_data)
                    if not tray:
                        # Empty tray slot — record for local assignment cleanup
                        # and drop any cached unknown-tag broadcast so a
                        # reinserted spool re-prompts.
                        #
                        # Not during a running print: a slot that empties there
                        # is a filament runout, and the spool is still in the
                        # AMS. `spoolman_slot_assignments` is how a tag-less
                        # spool assigned through the Bambuddy UI is resolved at
                        # completion (#1459), so deleting the row mid-print
                        # loses the runout segment's usage — the same failure
                        # the internal inventory's auto-unlink had.
                        #
                        # Nor when firmware's presence bit says the slot is
                        # occupied. parse_ams_tray calls a tray with no type or
                        # no colour empty, and a spool the AMS cannot read has
                        # neither until something configures it — so a tag-less
                        # spool assigned through the UI had its row deleted by
                        # the first idle push after it was inserted. Same
                        # deletion as the internal inventory's in #3100, same
                        # answer, so the two modes stay in step.
                        #
                        # And only once the slot has stayed empty for the grace
                        # period -- the internal inventory's #3186 answer, for
                        # the same one-push blank.
                        linked_spool = spoolman_slot_map.get((ams_id, tray_id_raw))
                        hold_key = ("spoolman", ams_id, tray_id_raw, linked_spool)
                        if not printing_now and (
                            spool_present(tray_data) is not True or slot_unlink_grace.is_held(printer_id, hold_key)
                        ):
                            if linked_spool is None or slot_unlink_grace.removal_confirmed(printer_id, hold_key):
                                empty_slots.append((ams_id, tray_id_raw))
                            else:
                                spoolman_held.add(hold_key)
                                logger.info(
                                    "Spoolman slot unlink held: AMS%d-T%d (spool %d) reports empty; "
                                    "unlinking if it is still empty in %ds",
                                    ams_id,
                                    tray_id_raw,
                                    linked_spool,
                                    int(slot_unlink_grace.GRACE_SECONDS),
                                )
                        _clear_unknown_tag_dedup(printer_id, ams_id, tray_id_raw)
                        continue

                    spool_tag = (
                        tray.tray_uuid
                        if tray.tray_uuid and tray.tray_uuid != "00000000000000000000000000000000"
                        else tray.tag_uid
                    )

                    # Provide the hint only when no RFID is available
                    hint = spoolman_slot_map.get((ams_id, tray.tray_id)) if not spool_tag else None

                    try:
                        inv_remaining = inventory_weights.get((ams_id, tray.tray_id))
                        result = await client.sync_ams_tray(
                            tray,
                            printer_name,
                            db,
                            # Per-print tracking is the only weight writer (#1119).
                            # AMS auto-sync still maintains spool metadata / slot
                            # assignments but no longer touches remaining_weight.
                            disable_weight_sync=True,
                            cached_spools=cached_spools,
                            inventory_remaining=inv_remaining,
                            spoolman_spool_id_hint=hint,
                            auto_add_unknown_rfid=auto_add_unknown_rfid,
                        )
                        if result is None and spool_tag and not auto_add_unknown_rfid:
                            # Spoolman skipped auto-create per user setting — surface
                            # the slot so the UI can offer "+ Add to inventory".
                            await _broadcast_unknown_tag(
                                printer_id=printer_id,
                                ams_id=ams_id,
                                tray_id=tray.tray_id,
                                tag_uid=tray.tag_uid or "",
                                tray_uuid=tray.tray_uuid or "",
                                tray_type=tray.tray_type,
                                tray_color=tray.tray_color,
                                tray_sub_brands=tray.tray_sub_brands,
                                tray_count=len(trays),
                            )
                            # The tag is no Spoolman spool's, so not the assigned
                            # spool's either: another spool went straight into the
                            # slot, which never read empty (#4005). Its usage would
                            # be booked to a spool that is no longer there. Not
                            # while a print runs or is being charged: the
                            # assignment books its usage (#1459).
                            if not _print_active and (ams_id, tray.tray_id) in spoolman_slot_map:
                                logger.info(
                                    "Spoolman slot unlinked: AMS%d-T%d (spool %d) reports a tag no spool has",
                                    ams_id,
                                    tray.tray_id,
                                    spoolman_slot_map[(ams_id, tray.tray_id)],
                                )
                                empty_slots.append((ams_id, tray.tray_id))
                        elif result:
                            _clear_unknown_tag_dedup(printer_id, ams_id, tray.tray_id)
                        if result:
                            synced += 1
                            if result.get("id"):
                                slot_changes.append((ams_id, tray.tray_id, result["id"]))
                                # If a new spool was created, add it to the cache
                                # so subsequent trays can find it if they reference the same tag
                                spool_exists = any(s.get("id") == result["id"] for s in cached_spools)
                                if not spool_exists:
                                    cached_spools.append(result)
                                    logger.debug(
                                        "[Printer %s] Added newly created spool %s to cache",
                                        printer_id,
                                        result["id"],
                                    )
                                # Reconcile slot_preset_mappings (the same row internal
                                # mode keeps in sync via inventory + spool_tag_matcher).
                                # Without this the slot card surfaces the previous spool's
                                # preset name — same bug shape, different inventory mode.
                                from backend.app.services.slot_preset_writer import (
                                    upsert_slot_preset_for_spoolman_spool,
                                )

                                await upsert_slot_preset_for_spoolman_spool(
                                    db=db,
                                    spoolman_spool=result,
                                    tray_info_idx=tray.tray_info_idx or "",
                                    tray_sub_brands=tray.tray_sub_brands or "",
                                    tray_type=tray.tray_type or "",
                                    printer_id=printer_id,
                                    ams_id=ams_id,
                                    tray_id=tray.tray_id,
                                )
                                # A tag read: the spool's own preset over the
                                # tag's profile, once per load (#3514).
                                # A spool new to this slot was just loaded.
                                new_load = spoolman_slot_map.get((ams_id, tray.tray_id)) != result["id"]
                                feeds_print = printing_now and _slot_feeds_print(printer_id, ams_id, tray.tray_id)
                                if spool_tag and feeds_print and new_load:
                                    # Into the slot feeding the print, once it is over (#4037).
                                    from backend.app.services.tag_preset import hold_for_print

                                    hold_for_print(printer_id, ams_id, tray.tray_id)
                                elif spool_tag and not feeds_print:
                                    from backend.app.services.tag_preset import apply_spoolman_spool_preset

                                    await apply_spoolman_spool_preset(
                                        db,
                                        printer_id=printer_id,
                                        ams_id=ams_id,
                                        tray_id=tray.tray_id,
                                        spoolman_spool=result,
                                        current_tray_info_idx=tray.tray_info_idx or "",
                                        new_load=new_load,
                                    )
                    except Exception as e:
                        logger.error("Error syncing AMS %s tray %s: %s", ams_id, tray.tray_id, e)

            slot_unlink_grace.settle(printer_id, "spoolman", spoolman_held)

            if synced > 0:
                logger.info("Auto-synced %s AMS trays to Spoolman for printer %s", synced, printer_id)

            # Persist slot assignment changes to the local table: only slots
            # whose spool this pass changed, and only while they still hold what
            # it read before awaiting Spoolman, so a spool assigned by hand in
            # between stays (SSA-3). The changed slots are announced: the slot
            # card reads slot_preset_mappings (rewritten above) ahead of the live
            # tray, so with no event it kept the previous spool's preset name.
            if slot_changes or empty_slots:
                from backend.app.services.spoolman_slot_sync import write_slot_results

                try:
                    await write_slot_results(
                        db,
                        {(printer_id, a_id, t_id): spool_id for (a_id, t_id), spool_id in spoolman_slot_map.items()}
                        if slot_map_read
                        else None,
                        [(printer_id, a_id, t_id, spool_id) for a_id, t_id, spool_id in slot_changes],
                        [(printer_id, a_id, t_id) for a_id, t_id in empty_slots],
                    )
                except Exception as e:
                    await db.rollback()
                    logger.error("Error persisting Spoolman slot assignments for printer %s: %s", printer_id, e)

    except Exception as e:
        logging.getLogger(__name__).error("Spoolman AMS sync failed for printer %s: %s", printer_id, e)
    finally:
        # After the sync, which may just have linked a spool to its slot. In a
        # finally because the sync returns early with the built-in inventory,
        # in manual mode, or when it can't reach Spoolman, and the weight is
        # wanted all the same.
        await _sync_slot_weights(printer_id, ams_data, _print_active)


async def _sync_slot_weights(printer_id: int, ams_data: list, printing: bool) -> None:
    """Give a refilled slot its spool's remaining weight again, from the inventory in use.

    The printer doesn't always keep a slot's weight when its spool comes out:
    an untagged tray has come back as ``remain: -1``, a Bambu Lab spool with
    the printer's own estimate. A slot seen empty, or just linked to a spool by
    the AMS sync, gets its spool's weight on its next fill, and so does one
    reporting no weight at all (services/slot_filament_weight). Only on a model
    that takes it, only once per fill, and never while a print runs or is
    still being charged: the empty slot is noted then, and the pass runs again
    once the print's completion has charged it (on_print_complete). When
    Spoolman can't be read, the weight goes out once it answers again. A tray with
    an RFID tag gets it only when the tag is the assigned spool's: a slot keeps
    its spool after it reads empty, for a while and for the rest of a print,
    so the spool back in it may be another one. The built-in inventory's spools
    are read from the database, Spoolman's from Spoolman.
    """
    logger = logging.getLogger(__name__)
    try:
        from backend.app.api.routes._spoolman_helpers import spoolman_net_weight
        from backend.app.services import slot_filament_weight as weights
        from backend.app.services.ams_slot_presence import spool_present
        from backend.app.services.inventory_mode import spoolman_owns_assignments
        from backend.app.services.spoolman import SpoolmanNotFoundError, SpoolmanUnavailableError
        from backend.app.utils.printer_models import supports_filament_remain_edit

        mqtt_client = printer_manager.get_client(printer_id)
        if mqtt_client is None or not supports_filament_remain_edit(getattr(mqtt_client, "model", None)):
            return

        filled: dict[tuple[int, int], dict] = {}
        for ams_unit in ams_data or []:
            if not isinstance(ams_unit, dict):
                continue
            ams_id = int(ams_unit.get("id", 0))
            for tray in ams_unit.get("tray", []) or []:
                if not isinstance(tray, dict):
                    continue
                tray_id = int(tray.get("id", 0))
                if spool_present(tray) is False:
                    weights.mark_pending((printer_id, ams_id, tray_id))
                # Only a slot with a filament set: like Bambu Studio, the weight
                # follows a filament setting.
                elif (tray.get("tray_type") or "").strip():
                    filled[(ams_id, tray_id)] = tray
        if printing and filled:
            weights.held_for_print(printer_id)
        if printing or not filled:
            return

        async with async_session() as db:
            if not await spoolman_owns_assignments(db):
                await _sync_inventory_slot_weights(db, printer_id, mqtt_client, filled)
                return

            from backend.app.api.routes.settings import get_setting
            from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

            rows = (
                (
                    await db.execute(
                        select(SpoolmanSlotAssignment).where(SpoolmanSlotAssignment.printer_id == printer_id)
                    )
                )
                .scalars()
                .all()
            )
            due = [
                (row.ams_id, row.tray_id, row.spoolman_spool_id)
                for row in rows
                if (row.ams_id, row.tray_id) in filled
                and weights.needs_weight(
                    (printer_id, row.ams_id, row.tray_id),
                    (weights.SPOOLMAN, row.spoolman_spool_id),
                    filled[(row.ams_id, row.tray_id)],
                )
            ]
            if not due:
                return
            client = await get_spoolman_client()
            if client is None:
                spoolman_url = await get_setting(db, "spoolman_url")
                if not spoolman_url:
                    return
                client = await init_spoolman_client(spoolman_url)

        for ams_id, tray_id, spool_id in due:
            slot = (printer_id, ams_id, tray_id)
            key = (weights.SPOOLMAN, spool_id)
            tray = filled[(ams_id, tray_id)]
            try:
                spool = await client.get_spool(spool_id)
            except SpoolmanUnavailableError as e:
                # Not marked: the pass runs again once Spoolman answers. The
                # other slots wait too, and an outage is logged once, not per
                # slot and push.
                if weights.spoolman_failed(printer_id):
                    logger.warning("Spoolman is unreachable, slot weights wait until it answers: %s", e)
                break
            except SpoolmanNotFoundError:
                spool = None
            except Exception as e:
                # Not marked: the next push tries again.
                logger.warning("Could not read Spoolman spool %s for its slot weight: %s", spool_id, e)
                continue
            if weights.spoolman_answered(printer_id):
                logger.info("Spoolman answers again, sending the slot weights that waited")
            if spool is None:
                # Deleted in Spoolman: asking again on every AMS change gets the same answer.
                logger.info(
                    "Spoolman spool %d in printer %d AMS%d-T%d: not sending its weight, the spool is not in Spoolman",
                    spool_id,
                    printer_id,
                    ams_id,
                    tray_id,
                )
                weights.weight_handled(slot, key)
                continue
            weight = weights.filament_weight(
                spoolman_net_weight(spool), spool.get("remaining_weight"), rfid=weights.is_rfid_tray(tray)
            )
            tags = weights.tray_tags(tray)
            if (
                weight is not None
                and weights.tray_remain(tray) != weight.percent
                and tags
                and not weights.spool_tags(spool) & tags
            ):
                # The slot keeps its spool after it reads empty, for a while and
                # for the rest of a print, so a tagged spool in it now may be
                # another one. Only its own tag says it is the assigned spool.
                try:
                    holder = weights.tag_holder(await client.get_spools(), tags)
                except Exception as e:
                    logger.warning("Could not search Spoolman for the tag in AMS%d-T%d: %s", ams_id, tray_id, e)
                    holder = None
                    whose = "could not be looked up"
                else:
                    whose = f"is spool {holder.get('id')}'s" if holder else "is not in Spoolman"
                if holder is None or holder.get("id") != spool_id:
                    _skip_slot_weight("Spoolman spool", slot, (weights.SPOOLMAN, spool_id), whose)
                    continue
            _send_slot_weight(mqtt_client, "Spoolman spool", slot, (weights.SPOOLMAN, spool_id), tray, weight)
    except Exception as e:
        logger.warning("Slot weight sync failed for printer %s: %s", printer_id, e, exc_info=True)


async def _sync_inventory_slot_weights(db, printer_id: int, mqtt_client, filled: dict[tuple[int, int], dict]) -> None:
    """The built-in inventory's part of _sync_slot_weights: its spools' weights are in the database."""
    from sqlalchemy.orm import selectinload

    from backend.app.models.spool_assignment import SpoolAssignment
    from backend.app.services import slot_filament_weight as weights
    from backend.app.services.spool_tag_matcher import get_spool_by_tag

    rows = (
        (
            await db.execute(
                select(SpoolAssignment)
                .where(SpoolAssignment.printer_id == printer_id)
                .options(selectinload(SpoolAssignment.spool))
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        slot = (printer_id, row.ams_id, row.tray_id)
        key = (weights.INVENTORY, row.spool_id)
        tray = filled.get((row.ams_id, row.tray_id))
        if tray is None or row.spool is None or not weights.needs_weight(slot, key, tray):
            continue
        weight = weights.inventory_weight(
            row.spool.label_weight, row.spool.weight_used, rfid=weights.is_rfid_tray(tray)
        )
        if weight is not None and weights.tray_remain(tray) != weight.percent and weights.tray_tags(tray):
            # As with Spoolman: only the spool's own tag says it is the one back in the slot.
            holder = await get_spool_by_tag(db, tray.get("tag_uid") or "", tray.get("tray_uuid") or "")
            if holder is None or holder.id != row.spool_id:
                whose = f"is spool {holder.id}'s" if holder else "is not in the inventory"
                _skip_slot_weight("Spool", slot, key, whose)
                continue
        _send_slot_weight(mqtt_client, "Spool", slot, key, tray, weight)


def _skip_slot_weight(label: str, slot: tuple[int, int, int], spool: tuple[str, int], whose: str) -> None:
    """Leave a refilled slot without its assigned spool's weight: the tag in the tray says another spool is in it."""
    from backend.app.services import slot_filament_weight as weights

    printer_id, ams_id, tray_id = slot
    logging.getLogger(__name__).info(
        "%s %d in printer %d AMS%d-T%d: not sending its weight, the tag in the tray %s",
        label,
        spool[1],
        printer_id,
        ams_id,
        tray_id,
        whose,
    )
    weights.weight_handled(slot, spool)


def _send_slot_weight(
    mqtt_client, label: str, slot: tuple[int, int, int], spool: tuple[str, int], tray: dict, weight
) -> None:
    """Send a refilled slot its spool's weight, unless the tray already shows it, and note the fill as done."""
    from backend.app.services import slot_filament_weight as weights

    printer_id, ams_id, tray_id = slot
    sent = None
    if weight is not None and weights.tray_remain(tray) != weight.percent:
        logging.getLogger(__name__).info(
            "%s %d in printer %d AMS%d-T%d: sending its weight, %d of %d g",
            label,
            spool[1],
            printer_id,
            ams_id,
            tray_id,
            weight.remain,
            weight.total,
        )
        if not mqtt_client.ams_set_filament_weight(ams_id, tray_id, weight) and not mqtt_client.state.connected:
            return  # Not marked: tried again once the printer is back.
        sent = weight
    weights.weight_handled(slot, spool, sent)


async def _rerun_slot_weights(printer_id: int) -> None:
    """Run the slot-weight pass against the printer's current AMS state.

    The pass runs on AMS changes. A weight it held back while a print ran, or
    while Spoolman didn't answer, would wait for an unrelated change (a tray
    at remain -1 never changes), so slot_filament_weight re-runs it when the
    print is over or Spoolman answers again.
    """
    from backend.app.services.usage_tracker import printer_is_charging

    status = printer_manager.get_status(printer_id)
    # A disconnected printer's state is its last report; its next push after
    # reconnecting runs the pass.
    if status is None or not getattr(status, "connected", False):
        return
    raw = status.raw_data if isinstance(status.raw_data, dict) else {}
    ams_raw = raw.get("ams")
    ams_data = ams_raw.get("ams", []) if isinstance(ams_raw, dict) else ams_raw if isinstance(ams_raw, list) else []
    printing = printer_is_charging(printer_id) or (getattr(status, "state", "") or "").upper() in ("RUNNING", "PAUSE")
    await _sync_slot_weights(printer_id, ams_data, printing)


async def _spoolman_answers() -> bool:
    """Whether Spoolman answers, asked quietly: the slot-weight pass logs the outage itself."""
    from backend.app.api.routes.settings import get_setting
    from backend.app.services.inventory_mode import spoolman_owns_assignments

    async with async_session() as db:
        # Nothing waits for Spoolman once it is no longer the inventory.
        if not await spoolman_owns_assignments(db):
            return True
        client = await get_spoolman_client()
        if client is None:
            spoolman_url = await get_setting(db, "spoolman_url")
            if not spoolman_url:
                return True
            client = await init_spoolman_client(spoolman_url)
    return await client.health_check(log_failure=False)


slot_filament_weight.set_rerun(_rerun_slot_weights, _spoolman_answers)


# Largest finish photo attached to a notification; a bigger one is still linked.
_FINISH_PHOTO_ATTACH_MAX_BYTES = 2_500_000


async def _finish_photo_for_notification(
    db, archive, archive_id: int, filename: str
) -> tuple[str | None, bytes | None]:
    """The ``{finish_photo_url}`` link and the bytes to attach, for a print's finish photo.

    With authentication off the link is the archive's own photo route, as it
    always was: it opens without a login and doesn't expire. With
    authentication on that route needs a media token, which nothing tapping a
    link in Telegram, CallMeBot or a Home Assistant notification has, so the
    link only ever answered 401. The photo is then saved as a notification
    photo as well (utils/notification_photos.py) and the link points there: an
    unguessable name that opens this one photo and nothing else, for 3 days.

    The link is relative when no External URL is set. Bytes over
    ``_FINISH_PHOTO_ATTACH_MAX_BYTES`` are linked but not attached. Returns
    ``(None, None)`` when the photo can't be found.
    """
    from backend.app.api.routes.settings import get_setting
    from backend.app.core.auth import is_auth_enabled
    from backend.app.utils.archive_paths import find_archive_photo
    from backend.app.utils.notification_photos import save_notification_photo

    log = logging.getLogger(__name__)
    base = ((await get_setting(db, "external_url")) or "").strip().rstrip("/")
    url: str | None = f"{base}/api/v1/archives/{archive_id}/photos/{filename}"

    photo_bytes: bytes | None = None
    try:
        photo_path = find_archive_photo(archive, filename)
        if photo_path is not None:
            photo_bytes = await asyncio.to_thread(photo_path.read_bytes)
    except Exception as e:
        log.warning("[NOTIFY-BG] Failed to read finish photo bytes: %s", e)

    try:
        auth_on = await is_auth_enabled(db)
    except Exception:
        auth_on = True  # Unknown: the archive link may need a login, so don't rely on it.
    if auth_on:
        url = None
        if photo_bytes:
            try:
                name = await asyncio.to_thread(save_notification_photo, photo_bytes, "print_complete")
                url = f"{base}/api/v1/notifications/photos/{name}"
            except Exception as e:
                log.warning("[NOTIFY-BG] Failed to save finish photo for its link: %s", e)

    if photo_bytes is not None and len(photo_bytes) > _FINISH_PHOTO_ATTACH_MAX_BYTES:
        log.warning("[NOTIFY-BG] Finish photo too large for attachment: %s bytes", len(photo_bytes))
        return url, None
    if photo_bytes:
        log.info("[NOTIFY-BG] Loaded finish photo bytes: %s bytes", len(photo_bytes))
    return url, photo_bytes


async def _capture_snapshot_for_notification(printer_id: int, printer, logger, *, light: bool = True) -> bytes | None:
    """Capture a camera snapshot for notification image attachment.

    Returns JPEG bytes (max 2.5MB) or None if capture fails or is unavailable.
    Uses: external camera > buffered frame > fresh capture.

    Turns the chamber light on for the picture when the printer asks for it
    (#1655). ``light=False`` is for callers that capture all through a print,
    where the light would flash with every frame.
    """
    if not printer:
        return None

    async with camera_light(printer if light else None):
        return await _capture_snapshot_frame(printer_id, printer, logger)


async def _capture_snapshot_frame(printer_id: int, printer, logger) -> bytes | None:
    """The capture behind ``_capture_snapshot_for_notification``."""

    try:
        from backend.app.api.routes.settings import get_setting

        async with async_session() as db:
            capture_enabled = await get_setting(db, "capture_finish_photo")

        if capture_enabled is not None and capture_enabled.lower() != "true":
            return None

        # Try external camera first
        if printer.external_camera_enabled and printer.external_camera_url:
            logger.info("[SNAPSHOT] Capturing from external camera for printer %s", printer_id)
            from backend.app.api.routes.camera import live_frame_for_capture
            from backend.app.services.external_camera import capture_frame

            # An external camera allows one reader, so capturing while a viewer
            # is attached fails (#2707). A None here falls through to the paths
            # below exactly as a failed capture did.
            defer, buffered = live_frame_for_capture(printer_id)
            if defer:
                frame_data = buffered
            else:
                frame_data = await capture_frame(
                    printer.external_camera_url,
                    printer.external_camera_type or "mjpeg",
                    snapshot_url=printer.external_camera_snapshot_url,
                )
            if frame_data and len(frame_data) <= 2_500_000:
                logger.info("[SNAPSHOT] External camera frame: %s bytes", len(frame_data))
                return _apply_camera_rotation(frame_data, printer, logger)

        # A live view is running: its frame, waiting for the first while it
        # starts. A capture of our own would open a second camera connection,
        # and the view then gets no frames (#4063).
        from backend.app.api.routes.camera import wait_for_live_frame

        streaming, buffered_frame = await wait_for_live_frame(printer_id)
        if streaming:
            if buffered_frame and len(buffered_frame) <= 2_500_000:
                logger.info("[SNAPSHOT] Using buffered frame for printer %s: %s bytes", printer_id, len(buffered_frame))
                return _apply_camera_rotation(buffered_frame, printer, logger)
            logger.info(
                "[SNAPSHOT] Live view for printer %s has no frame yet; not opening a second connection", printer_id
            )
            return None

        # Fresh capture from printer camera
        logger.info("[SNAPSHOT] Capturing fresh frame for printer %s", printer_id)
        from backend.app.services.camera import capture_camera_frame_bytes

        frame_data = await capture_camera_frame_bytes(
            printer.ip_address, printer.access_code, printer.model, timeout=15
        )
        if frame_data and len(frame_data) <= 2_500_000:
            logger.info("[SNAPSHOT] Fresh camera frame: %s bytes", len(frame_data))
            return _apply_camera_rotation(frame_data, printer, logger)

    except Exception as e:
        logger.warning("[SNAPSHOT] Failed to capture snapshot for printer %s: %s", printer_id, e)

    return None


async def _maybe_bank_inprint_frame(printer_id: int, layer_num: int) -> None:
    """#1867: bank a recent in-print camera frame for the finish photo.

    Called on every layer change and (#2547) on every print-progress advance.
    Grabs one frame (throttled) into ``_inprint_frame_bank`` so the finish-photo
    path has a pre-End-G-code image for prints that end with a plate swap.

    Both drivers are print telemetry that stops the instant printing ends: no
    further layers, and progress freezes before the End G-code (e.g. SwapMod
    plate swap) executes. So the last banked frame is always the finished print,
    never the swapped plate — that property is what the #1867 path relies on and
    it must survive any change to the throttle below.

    Layer changes alone were not enough: they stop when the *final* layer
    begins, which on a three-minute last layer left the bank stale by the whole
    length of that layer (#2547). Progress keeps ticking through it.

    Best-effort: any failure just leaves the previous banked frame.
    """
    logger = logging.getLogger(__name__)
    client = printer_manager.get_client(printer_id)
    state = client.state if client else None
    if not state or state.state != "RUNNING":
        return
    # Only during actual extrusion — firmware ticks layer_num during the
    # pre-print calibration sequence, whose sub-stages are non-zero.
    if state.mc_print_sub_stage not in (None, 0):
        return

    # #2547: throttled uniformly, with no last-layer exemption. The old code
    # bypassed the throttle on the final layer to guarantee a fresh frame there;
    # now that progress advances also drive banking, that exemption would fire a
    # camera grab on every percent tick of the last layer. Bambu printers accept
    # one RTSP client at a time, so each grab contends with the live view.
    now = time.monotonic()
    last = _inprint_frame_bank_ts.get(printer_id, 0.0)
    if (now - last) < _INPRINT_BANK_MIN_INTERVAL:
        return
    total = state.total_layers or 0

    try:
        async with async_session() as db:
            from backend.app.models.printer import Printer

            result = await db.execute(select(Printer).where(Printer.id == printer_id))
            printer = result.scalar_one_or_none()
        if not printer:
            return
        # Reuses the notification snapshot path, which honours the
        # `capture_finish_photo` setting (returns None when disabled) so we
        # don't bank frames the user never asked for. Without the chamber light
        # (#1655): this runs every 25 seconds for the whole print.
        frame = await _capture_snapshot_for_notification(printer_id, printer, logger, light=False)
        if frame:
            _inprint_frame_bank[printer_id] = frame
            _inprint_frame_bank_ts[printer_id] = now
            logger.debug(
                "[FINISH-PHOTO-BANK] banked in-print frame for printer %s at layer %s/%s (%d bytes)",
                printer_id,
                layer_num,
                total,
                len(frame),
            )
    except Exception as e:
        logger.debug("[FINISH-PHOTO-BANK] bank failed for printer %s: %s", printer_id, e)


def _apply_camera_rotation(image_data: bytes, printer, logger) -> bytes:
    """Apply camera rotation to snapshot image if configured."""
    from backend.app.services.camera import apply_camera_rotation

    return apply_camera_rotation(image_data, getattr(printer, "camera_rotation", 0), logger)


async def _send_print_start_notification(
    printer_id: int,
    data: dict,
    archive_data: dict | None = None,
    logger=None,
):
    """Helper to send print start notification with optional archive data."""
    if logger is None:
        logger = logging.getLogger(__name__)

    try:
        async with async_session() as db:
            from backend.app.models.printer import Printer

            result = await db.execute(select(Printer).where(Printer.id == printer_id))
            printer = result.scalar_one_or_none()
            printer_name = printer.name if printer else f"Printer {printer_id}"

            # Capture camera snapshot for notification image attachment
            image_data = await _capture_snapshot_for_notification(printer_id, printer, logger)
            if image_data:
                if archive_data is None:
                    archive_data = {}
                archive_data["image_data"] = image_data

            await notification_service.on_print_start(printer_id, printer_name, data, db, archive_data=archive_data)

            # Send user-specific email notification for print start
            if archive_data and archive_data.get("created_by_id"):
                await notification_service.send_user_print_email(
                    event_type="user_print_start",
                    created_by_id=archive_data["created_by_id"],
                    printer_name=printer_name,
                    filename=data.get("subtask_name") or data.get("filename", "Unknown"),
                    db=db,
                )
    except Exception as e:
        logger.warning("Notification on_print_start failed: %s", e)


async def _dispatch_user_print_email(
    status: str,
    created_by_id: int | None,
    printer_name: str,
    filename: str,
    db,
    image_data: bytes | None = None,
    finish_photo_url: str | None = None,
) -> None:
    """Send a user-specific print-completion email based on print status.

    Maps the normalised print status to the correct event type and delegates
    to :meth:`NotificationService.send_user_print_email`.  A single helper
    avoids duplicating the ``if status == "completed" / elif "failed" / elif
    "stopped"`` dispatch block at every call site.

    Does nothing if *created_by_id* is ``None``.
    """
    if created_by_id is None:
        return
    if status == "completed":
        event_type = "user_print_complete"
    elif status == "failed":
        event_type = "user_print_failed"
    elif status in ("stopped", "aborted", "cancelled"):
        event_type = "user_print_stopped"
    else:
        return
    await notification_service.send_user_print_email(
        event_type=event_type,
        created_by_id=created_by_id,
        printer_name=printer_name,
        filename=filename,
        db=db,
        image_data=image_data,
        finish_photo_url=finish_photo_url,
    )


def _load_objects_from_archive(archive, printer_id: int, logger, *, keep_skipped: bool = False) -> None:
    """Extract printable objects from an archive's 3MF file and store in printer state.

    A new print starts with no skipped objects, so the list is emptied: a P1S
    sends ``s_obj`` only in a full status, and the last print's skips would
    otherwise stay until the next one. ``keep_skipped`` is for the same print
    picked up again (a restart mid-print, a resume on its subtask_id): the
    printer has already reported what it skips, and that stands (#3980).
    """
    try:
        from backend.app.services.archive import extract_printable_objects_from_archive

        client = printer_manager.get_client(printer_id)
        if not client:
            return

        # Extract with positions for UI overlay, scoped to the plate that
        # is printing — resolve_plate_id is the same resolver /cover uses,
        # so the object list can't disagree with the thumbnail it is drawn
        # over (#2522).
        printable_objects, bbox_all = extract_printable_objects_from_archive(
            app_settings.base_dir / archive.file_path,
            plate_number=resolve_plate_id(client.state),
        )
        if printable_objects:
            client.state.printable_objects = printable_objects
            client.state.printable_objects_bbox_all = bbox_all
            if not keep_skipped:
                client.state.skipped_objects = []
            logger.info("Loaded %s printable objects for printer %s", len(printable_objects), printer_id)
    except Exception as e:
        logger.debug("Failed to extract printable objects from archive: %s", e)


def _load_pauses_from_3mf(threemf_path, printer_id: int, *, warned_layers=(), passed_through_layer: int = 0) -> None:
    """Read the running print's slicer pauses from its 3MF, in the background (#2984).

    In a thread: a plate's G-code runs to tens of MB, and the print-start
    handler must not wait for it. Kept only while the printer is still on
    the print they were read for: a new print replaces the list.
    ``warned_layers``: pauses this print was already warned about, kept on its
    archive, so a restart does not send the heads-up again.
    ``passed_through_layer``: for a print resumed after a restart, the layer it
    is on. Its pauses up to there are behind it, though the printer's layer
    reads 0 until it reports the next one.
    """
    client = printer_manager.get_client(printer_id)
    if not client:
        return
    state = client.state
    read_for = state.pause_points
    try:
        plate_id = resolve_plate_id(state)
    except Exception:
        # Never at the cost of the print-start handler this runs inside.
        logging.getLogger(__name__).warning("[Printer %s] Could not tell the plate to read pauses for", printer_id)
        return

    async def _load() -> None:
        from backend.app.utils.threemf_tools import extract_pause_points_from_3mf

        points = await asyncio.to_thread(extract_pause_points_from_3mf, Path(threemf_path), plate_id)
        if state.pause_points is not read_for:
            return
        state.pause_points = [p for p in points if p.layer > passed_through_layer]
        state.pause_warned_layers = set(state.pause_warned_layers) | set(warned_layers)
        if points:
            logging.getLogger(__name__).info(
                "Loaded %s slicer pause(s) for printer %s at layer(s) %s",
                len(points),
                printer_id,
                [p.layer for p in points],
            )

    spawn_background_task(_load(), name=f"load-pauses-{printer_id}")


def _load_pauses_from_resumed_archive(archive, printer_id: int) -> None:
    """Pauses for a print start taken as the resumption of a running print.

    A restart while the print was paused makes its resume look like a new
    print (#2984): the pauses warned about and passed are kept from before.
    """
    client = printer_manager.get_client(printer_id)
    state = client.state if client else None
    _load_pauses_from_3mf(
        app_settings.base_dir / archive.file_path,
        printer_id,
        warned_layers=pause_eta.warned_layers_of(archive, state) if state is not None else (),
        passed_through_layer=getattr(client, "layer_before_new_print", 0) if client else 0,
    )


async def _restore_printable_objects(printer_id: int, state, db, logger) -> None:
    """Put the skip-objects list back after a restart mid-print.

    ``PrinterState.printable_objects`` is in-memory only, and the only thing
    that fills it is ``_load_objects_from_archive`` on the print-start paths —
    which the #1304 guard suppresses on the first RUNNING push after startup.
    Everything else this hook restores (the archive, the usage-tracking session,
    the timelapse baseline) was already handled; the object list was not, so a
    restart mid-print took skip-objects away for the rest of that print.

    Nothing recovered it either: the printer card gates its Skip button on the
    object count, and the one endpoint that can rebuild the list is reachable
    only from the modal that button opens.

    The archive is the running print's as ``running_print_archive`` finds it:
    by subtask_id, or for a print that reports none by the archive bound to it
    (#3327), never by name: a leftover ``status="printing"`` row from a
    completion we never saw must not hand this print someone else's objects.
    After a restart that binding exists only for Bambuddy's own prints, so a
    print that reports no subtask_id loads nothing rather than a guess; the
    reload path on ``GET /print/objects`` covers that case on demand.
    """
    client = printer_manager.get_client(printer_id)
    if client is None or (client.state.printable_objects and client.state.pause_points):
        return

    archive = await running_print_archive(db, printer_id, state, printing_only=True, by_name=False)
    if archive is not None and archive.file_path:
        if not client.state.printable_objects:
            # The same print: keep what the printer reports skipped (#3980).
            _load_objects_from_archive(archive, printer_id, logger, keep_skipped=True)
        # The slicer's pauses are in-memory only as well (#2984).
        if not client.state.pause_points:
            _load_pauses_from_3mf(
                app_settings.base_dir / archive.file_path,
                printer_id,
                warned_layers=pause_eta.warned_layers_of(archive, state),
            )


# Retry ladder for a fallback archive created while the printer's FTPS cool-off
# was running (#2957). The cool-off is 300s, so the first attempt is placed just
# past it; the second covers a handshake that failed again on the way back and
# armed a fresh one. Module-level so tests can shrink them.
_FALLBACK_3MF_RETRY_DELAYS_SECONDS: tuple[float, ...] = (310.0, 620.0)

# Retry ladder for the other temporary give-up: the file service answered and
# the transfer still did not finish, which at print start is usually the printer
# serving MQTT, the camera and a job upload at the same time (#3063). Nothing has
# to expire here, so the first attempt comes early -- #3063's reporter had the
# same 19MB file complete 48 seconds after the download budget ran out. The later
# two cover a printer that stays busy well into the print.
_FALLBACK_3MF_TRANSFER_RETRY_DELAYS_SECONDS: tuple[float, ...] = (60.0, 240.0, 600.0)

# printer_id -> the in-flight retry task, so print completion can cancel it.
_fallback_3mf_retry_tasks: dict[int, asyncio.Task] = {}

# printer_id -> lock serialising recovery attempts for that printer. Three callers
# can reach one archive at once: the cover endpoint (whose single-flight coalesces
# by view, so two views race), the cool-off retry task, and print completion.
# Without this they each read file_path == "" and each run a full copy, so the row
# ends up pointing at one timestamped directory while the others sit orphaned.
#
# Keyed by printer rather than archive because a printer runs one print at a time,
# which makes the two equally strong here — and it bounds the dict by printer
# count instead of needing a cleanup pass. Popping a per-archive entry cannot be
# done safely: `Lock.locked()` reads False between release and the queued waiter
# resuming, so "no waiters" is not a question this API can answer.
_fallback_recovery_locks: dict[int, asyncio.Lock] = {}


# How many of a printer's newest archives a touchscreen reprint is compared
# against (#3307). A repeat is usually of a recent job; the bound keeps a
# print start from reading a long history's extra_data.
_REPEAT_LOOKBACK = 200


async def _archived_3mf_for_repeat(
    db, printer_id: int, subtask_name: str | None, gcode_file: str | None, total_layers: int | None
):
    """The newest archive of the job this printer is running again, with its 3MF.

    A "Print again" on the printer's screen never names the file on the card:
    it reports its own history copy under a generic name
    (``file:///userdata/project_file.gcode.3mf``), the 3MF's internal title as
    ``subtask_name`` and the plate as ``gcode_file`` -- and the title is often
    not the card file's name, so every lookup built from it misses (#3307).
    An earlier run that was archived recorded that same title and plate in its
    ``_print_data``, and holds the 3MF.

    Same printer, same title, same plate, a 3MF still on disk. A layer count
    known on both sides must agree: the same title and plate re-sliced is
    another job. None when nothing matches.
    """
    from backend.app.models.archive import PrintArchive

    if not subtask_name or not gcode_file:
        return None
    rows = (
        (
            await db.execute(
                select(PrintArchive)
                .where(
                    PrintArchive.printer_id == printer_id,
                    PrintArchive.deleted_at.is_(None),
                    PrintArchive.file_path.isnot(None),
                    PrintArchive.file_path != "",
                )
                .order_by(PrintArchive.created_at.desc(), PrintArchive.id.desc())
                .limit(_REPEAT_LOOKBACK)
            )
        )
        .scalars()
        .all()
    )
    for archive in rows:
        extra = archive.extra_data if isinstance(archive.extra_data, dict) else {}
        run = extra.get("_print_data")
        if not isinstance(run, dict):
            continue
        if run.get("subtask_name") != subtask_name or run.get("filename") != gcode_file:
            continue
        if total_layers and archive.total_layers and archive.total_layers != total_layers:
            continue
        if not (app_settings.base_dir / archive.file_path).is_file():
            continue
        return archive
    return None


async def _recover_fallback_archive(archive_id: int, source_3mf: Path, printer_id: int, *, price: bool = True) -> bool:
    """Fill in a no-3MF archive from a 3MF that turned up later.

    Returns True when the row was upgraded. Safe to call speculatively: it
    verifies the archive still exists, is still a fallback, and that the file
    is a readable 3MF before touching anything.

    Serialised per printer — see ``_fallback_recovery_locks``.
    """
    lock = _fallback_recovery_locks.setdefault(printer_id, asyncio.Lock())
    async with lock:
        return await _recover_fallback_archive_locked(archive_id, source_3mf, printer_id, price=price)


async def _recover_fallback_archive_locked(
    archive_id: int, source_3mf: Path, printer_id: int, *, price: bool = True
) -> bool:
    """The body of :func:`_recover_fallback_archive`, under its per-printer lock.

    ``price`` is False when the print's end is being handled: the archive
    still reads "printing" then, and its end prices it.
    """
    import zipfile

    from backend.app.models.archive import PrintArchive
    from backend.app.services.archive import ArchiveService

    logger = logging.getLogger(__name__)

    if not source_3mf.exists() or source_3mf.stat().st_size == 0:
        return False
    if not await asyncio.to_thread(zipfile.is_zipfile, source_3mf):
        # A truncated or half-written download is worse than no download: it
        # would replace an honest empty archive with wrong metadata.
        logger.warning("[RECOVER] %s is not a readable 3MF; leaving archive %s as-is", source_3mf, archive_id)
        return False

    async with async_session() as db:
        archive = (await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))).scalar_one_or_none()
        if archive is None or archive.deleted_at is not None:
            return False
        if archive.file_path:
            # Already recovered, or never was a fallback. Either way there is a
            # real 3MF attached and overwriting it is not this function's job.
            return False

        print_data = (archive.extra_data or {}).get("_print_data") or {}
        service = ArchiveService(db)
        recovered = await service.archive_print(
            printer_id=printer_id,
            source_file=source_3mf,
            print_data={**print_data, "status": archive.status or "printing"},
            subtask_id=archive.subtask_id,
            update_archive_id=archive.id,
        )
        if recovered is None:
            return False

        logger.info(
            "[RECOVER] Archive %s filled in from %s (%s bytes) — it started as a no-3MF fallback",
            archive_id,
            source_3mf,
            recovered.file_size,
        )
        # Spoolman's tracking stored no 3MF usage at print start and would
        # charge the AMS remain% change; the built-in tracker reads the archive
        # at completion and needs nothing. Also at the print's end (``price``
        # False): that recovery runs inside the close-out, before the charge.
        try:
            from backend.app.services.spoolman_tracking import attach_recovered_3mf
            from backend.app.services.usage_tracker import is_completing

            await attach_recovered_3mf(
                printer_id,
                recovered.id,
                recovered.file_path,
                db,
                printer_manager,
                plate_id=_get_start_plate_id(printer_id, recovered.id) or recovered.plate_id,
                may_start=not price or (recovered.status == "printing" and not is_completing(printer_id)),
            )
        except Exception:
            logger.warning(
                "[RECOVER] Archive %s: could not add the 3MF to Spoolman's usage tracking", archive_id, exc_info=True
            )
        if price and recovered.status == "printing" and recovered.file_path:
            # Print start had no 3MF to read the slicer's pauses from (#2984).
            _load_pauses_from_3mf(app_settings.base_dir / recovered.file_path, printer_id)
        if price and recovered.status == "printing":
            # Print start priced it from the default rate, having no 3MF to
            # estimate from; now it has one. An ended print is left alone: its
            # end prices it. A print Bambuddy didn't dispatch has no start
            # plate; the one the archive just read from the 3MF stands in.
            _schedule_archive_cost_estimate(
                printer_id,
                recovered.id,
                printer_manager,
                ams_mapping=_get_start_ams_mapping(print_data, printer_id, recovered.id),
                plate_id=_get_start_plate_id(printer_id, recovered.id) or recovered.plate_id,
                session_factory=async_session,
            )
        # `archive_updated`, not `archive_created` — the row was already on the
        # Archives page as an empty card and is now filled in, not new.
        await ws_manager.send_archive_updated(
            {
                "id": recovered.id,
                "printer_id": recovered.printer_id,
                "filename": recovered.filename,
                "print_name": recovered.print_name,
                "status": recovered.status,
            }
        )
        return True


async def try_recover_fallback_archive(printer_id: int, name: str, path: Path, *, price: bool = True) -> bool:
    """Offer a freshly-downloaded 3MF to this printer's running fallback archive.

    Called from the paths that pull a 3MF for a print that is already under way
    — chiefly the cover endpoint, which downloads the very file the archive flow
    could not get and, before #2957, used it for a thumbnail and nothing else.
    The bytes are already local, so this costs a parse and a row update.

    No-op when the running print has a real archive, which is the common case.
    """
    from backend.app.models.archive import PrintArchive

    logger = logging.getLogger(__name__)

    # `_active_prints` is keyed on the raw names seen at print start — the
    # dispatch filename, the subtask name, and the subtask name plus ".3mf".
    # Callers here arrive with whichever variant their own path produced, so
    # match on the same normalization the download cache uses rather than on an
    # exact string; that is what makes "Desktop_Goose.gcode.3mf" from the cover
    # endpoint find an archive registered under "Desktop_Goose".
    wanted = normalize_3mf_name(name)
    archive_id = None
    for (key_printer_id, key_name), value in list(_active_prints.items()):
        if key_printer_id == printer_id and normalize_3mf_name(key_name) == wanted:
            archive_id = value
            break
    if archive_id is None:
        return False

    async with async_session() as db:
        archive = (await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))).scalar_one_or_none()
        # Cheap pre-check so the common case (a normal archive) does no work.
        if archive is None or archive.file_path or archive.deleted_at is not None:
            return False

    try:
        return await _recover_fallback_archive(archive_id, path, printer_id, price=price)
    except Exception as e:
        # Recovery is opportunistic. A failure here must never take down the
        # caller, which is usually just trying to render a thumbnail.
        logger.warning("[RECOVER] Could not fill in archive %s from %s: %s", archive_id, path, e)
        return False


def _schedule_fallback_3mf_retry(
    printer_id: int,
    archive_id: int,
    filenames: list[str],
    delays: tuple[float, ...] | None = None,
    reason: str = REASON_FTPS_COOLOFF,
) -> None:
    """Re-attempt the 3MF download after a temporary give-up.

    ``reason`` says which give-up this is, and picks the default ladder: an
    FTPS cool-off has to be waited out, while a transfer that timed out under
    contention is worth asking about again straight away (#3063). It is only
    read for the ladder and the log line -- the retry itself is identical, since
    in both cases the file is on the printer and the last attempt at it failed
    for a reason that does not last.
    """

    logger = logging.getLogger(__name__)
    if delays is None:
        delays = (
            _FALLBACK_3MF_TRANSFER_RETRY_DELAYS_SECONDS
            if reason == REASON_FTP_TRANSFER_FAILED
            else _FALLBACK_3MF_RETRY_DELAYS_SECONDS
        )

    async def _retry() -> None:
        from backend.app.models.archive import PrintArchive
        from backend.app.models.printer import Printer

        for delay in delays:
            await asyncio.sleep(delay)

            async with async_session() as db:
                archive = (
                    await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
                ).scalar_one_or_none()
                if archive is None or archive.deleted_at is not None or archive.file_path:
                    return
                printer = (await db.execute(select(Printer).where(Printer.id == printer_id))).scalar_one_or_none()
                if printer is None:
                    return
                # Read the fields while the session is open rather than touching
                # a detached instance minutes later, mid-download.
                printer_ip = printer.ip_address
                printer_code = printer.access_code
                printer_model = printer.model

            # Someone else may have fetched it in the meantime — the cover
            # endpoint routinely does, and its copy is the same bytes.
            for name in filenames:
                cached = get_cached_3mf(printer_id, name)
                if cached and await _recover_fallback_archive(archive_id, cached, printer_id):
                    return

            if ftps_handshake_blocked(printer_ip):
                logger.info(
                    "[RECOVER] Printer %s is still in its FTPS cool-off; archive %s retry deferred",
                    printer_id,
                    archive_id,
                )
                continue

            _, _, _, ftp_timeout = await get_ftp_retry_settings()
            for candidate in filenames:
                # Bare name only. These come from the print-start flow, which
                # already strips the path, but the local temp write must not
                # depend on that holding for every future caller — a name that
                # is absolute or contains ".." would otherwise escape the data
                # volume via the `/` operator.
                name = Path(candidate).name
                if not name or name in (".", ".."):
                    continue
                if not name.endswith(".3mf"):
                    name = f"{name}.3mf"
                temp_path = app_settings.archive_dir / "temp" / name
                temp_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    hit = await download_file_try_paths_async(
                        printer_ip,
                        printer_code,
                        ftp_probe_paths(name),
                        temp_path,
                        socket_timeout=ftp_timeout,
                        printer_model=printer_model,
                        max_total_timeout=RECOVERY_DOWNLOAD_MAX_TIMEOUT,
                    )
                except Exception as e:
                    logger.debug("[RECOVER] Retry download of %s failed: %s", name, e)
                    continue
                if not hit:
                    continue
                cache_3mf_download(printer_id, name, temp_path)
                if await _recover_fallback_archive(archive_id, temp_path, printer_id):
                    return

            logger.info("[RECOVER] Archive %s still has no 3MF after a retry", archive_id)

    async def _guarded() -> None:
        try:
            await _retry()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[RECOVER] Retry task for archive %s failed: %s", archive_id, e)
        finally:
            if _fallback_3mf_retry_tasks.get(printer_id) is asyncio.current_task():
                _fallback_3mf_retry_tasks.pop(printer_id, None)

    existing = _fallback_3mf_retry_tasks.pop(printer_id, None)
    if existing and not existing.done():
        existing.cancel()
    task = asyncio.create_task(_guarded())
    _fallback_3mf_retry_tasks[printer_id] = task
    logger.info(
        "[RECOVER] Archive %s has no 3MF (%s) and the file should still be on printer %s; will retry in %s",
        archive_id,
        reason,
        printer_id,
        ", ".join(f"{d:g}s" for d in delays),
    )


async def _ask_outcome_for_external_print(db, printer_id: int, observed_name: str | None = None) -> bool:
    """Whether an archive created here should ask for the print's outcome (#1898).

    Only a print Bambuddy did not dispatch reaches the archive-*creating*
    branches below: a queued job already has its archive and takes the
    expected-print branch, where the queue item's own ``confirm_outcome``
    decides. The queue is still consulted, because a restart mid-print empties
    ``_expected_prints`` — without the check the setting could override a queue
    item that deliberately has the flag off. Any failure answers "don't ask":
    an unwanted prompt is worse than a missing one, and this must never be the
    reason a print goes unarchived.

    A ``printing`` row is not proof on its own, though: Bambuddy deliberately
    leaves one behind when a completion cannot be matched to it
    (``_completion_belongs_to_queue_item``), and the scheduler's stranded sweep
    only takes it back once the printer has sat connected and terminal for
    minutes. Until then every screen-started print on that printer would
    silently lose its prompt, so the row is held against ``observed_name`` by
    the same comparison a completion uses: a positive disagreement means the row
    is about some other run and this print is external after all.
    """
    logger = logging.getLogger(__name__)
    try:
        # A savepoint rather than a rollback of the caller's transaction on
        # failure: a failed statement leaves the transaction unusable, but a
        # full rollback also expires every object the caller has loaded (the
        # printer, the archive it just created), and on an async session the
        # next attribute read then raises instead of reloading. Everything here
        # is a read, so undoing the savepoint loses nothing.
        async with db.begin_nested():
            return await _decide_outcome_for_external_print(db, printer_id, observed_name, logger)
    except Exception as e:
        logger.warning("[CALLBACK] Could not decide the outcome prompt for printer %s: %s", printer_id, e)
        return False


async def _decide_outcome_for_external_print(db, printer_id: int, observed_name: str | None, logger) -> bool:
    """The reads behind ``_ask_outcome_for_external_print``; see there."""
    from backend.app.api.routes.settings import get_setting, setting_is_true

    if not setting_is_true(await get_setting(db, "confirm_outcome_external_prints")):
        return False

    from backend.app.models.print_queue import PrintQueueItem

    dispatched_here = await db.scalar(
        select(PrintQueueItem)
        .where(
            PrintQueueItem.printer_id == printer_id,
            PrintQueueItem.status == "printing",
        )
        .limit(1)
    )
    if dispatched_here is None:
        return True

    expected = await _queue_item_dispatched_name(db, dispatched_here)
    observed = (observed_name or "").strip()
    if not expected or not observed or _dispatched_name_matches_echo(expected, observed):
        logger.info(
            "[CALLBACK] Not asking for the outcome on printer %s: queue item %s is still printing, so "
            "Bambuddy dispatched this run and the item's own ask-for-outcome flag decides.",
            printer_id,
            dispatched_here.id,
        )
        return False

    logger.info(
        "[CALLBACK] Queue item %s is still marked printing on printer %s but was dispatched as %r, not "
        "%r; treating this as an externally started print.",
        dispatched_here.id,
        printer_id,
        expected,
        observed,
    )
    return True


async def _dispatch_outcome_confirmation_safely(
    db,
    printer_id: int,
    printer_name: str,
    data: dict,
    archive_id: int,
    archive_data: dict | None = None,
    run_id: int | None = None,
) -> None:
    """``dispatch_outcome_confirmation`` for a caller that has more to do on ``db``.

    The completion task sends the per-user print email on the same session
    right after the prompt. A failed statement in the prompt leaves that
    session needing a rollback, and without one the email step fails with
    PendingRollbackError; the prompt is the optional part, so it must not be
    the reason the email never goes out.
    """
    try:
        await dispatch_outcome_confirmation(db, printer_id, printer_name, data, archive_id, archive_data, run_id=run_id)
    except Exception as e:
        logging.getLogger(__name__).error("[NOTIFY-BG] Outcome-confirmation dispatch failed: %s", e, exc_info=True)
        try:
            await db.rollback()
        except Exception:
            pass


async def _outcome_answerers(db, owner_id: int | None) -> set[int] | None:
    """Who may answer a print's outcome prompt in the app: its owner and anyone
    who may change everyone's archives. None (everyone on the printer) with auth
    off, or for a print nobody owns."""
    from sqlalchemy.orm import selectinload

    from backend.app.core.auth import is_auth_enabled
    from backend.app.core.permissions import Permission
    from backend.app.models.user import User

    if owner_id is None or not await is_auth_enabled(db):
        return None
    users = (await db.execute(select(User).options(selectinload(User.groups)).where(User.is_active))).scalars().all()
    return {owner_id} | {u.id for u in users if u.has_permission(Permission.ARCHIVES_UPDATE_ALL.value)}


async def dispatch_outcome_confirmation(
    db,
    printer_id: int,
    printer_name: str,
    data: dict,
    archive_id: int,
    archive_data: dict | None = None,
    *,
    run_id: int | None = None,
) -> bool:
    """Emit the post-print outcome prompt for a completed print (#1898).

    Gated on the run that ended (``run_id``): ``confirm_requested`` is the
    opt-in (from the queue item, or from ``confirm_outcome_external_prints``
    for a print Bambuddy did not start, copied onto the run at its start) and
    ``user_verdict`` being unset is what makes the question still open. Mints
    the run's capability token the one-tap verdict links carry: plates of one
    archive each have their own question. Without a run, the archive's, as
    before runs.

    Lives here rather than inline in ``on_print_complete``'s notification task
    because that task swallows every exception: extracted, the gate and the two
    emissions can be driven by a test, which is the only thing standing between
    a regression here and a farm that quietly stops asking.

    Returns whether a prompt was sent.
    """
    logger = logging.getLogger(__name__)
    from backend.app.models.archive import PrintArchive
    from backend.app.models.print_log import PrintLogEntry

    confirm_archive = (await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))).scalar_one_or_none()
    if confirm_archive is None:
        return False
    run = await db.get(PrintLogEntry, run_id) if run_id is not None else None
    if run is not None and run.archive_id != archive_id:
        run = None
    # The run carries the opt-in from its start; one logged before it did
    # (None) asks as its archive does.
    asks = confirm_archive if run is None or run.confirm_requested is None else run
    holder = run if run is not None else confirm_archive
    if not (asks.confirm_requested and holder.user_verdict is None):
        return False

    import secrets as _secrets

    # A spent token stays on the row so the one-tap route can recognise it, so
    # "has a token" no longer means "answerable". A prompt going out now needs a
    # live one: mint a new token whenever the stored one is already spent, or
    # every button in the new message would land on the already-answered page.
    if not holder.confirm_token or holder.confirm_token_used_at is not None:
        holder.confirm_token = _secrets.token_urlsafe(32)
        holder.confirm_token_used_at = None
        await db.commit()

    from backend.app.api.routes.settings import get_external_base_url, get_setting

    base = await get_external_base_url(db)
    if not await get_setting(db, "external_url"):
        # Both the Telegram inline keyboard and the ntfy action buttons need an
        # absolute URL, so an unconfigured install used to get a message body
        # with two unusable relative paths and no buttons at all. The shared
        # fallback at least produces tappable links; say which setting makes
        # them resolve from a phone.
        logger.warning(
            "[#1898] No external_url configured — the outcome prompt's Good/Reject links point at %s. "
            "Set Settings → External URL so they resolve away from this host.",
            base,
        )
    token = holder.confirm_token
    good_url = f"{base}/api/v1/archives/confirm/{token}/good"
    reject_url = f"{base}/api/v1/archives/confirm/{token}/reject"
    confirm_url = f"{base}/archives?confirm={archive_id}" + (f"&run={run.id}" if run is not None else "")

    await ws_manager.send_print_confirm_request(
        printer_id,
        {
            "archive_id": archive_id,
            "run_id": run.id if run is not None else None,
            "print_name": confirm_archive.print_name or confirm_archive.filename,
        },
        user_ids=await _outcome_answerers(db, confirm_archive.created_by_id),
    )
    await notification_service.on_print_confirm_request(
        printer_id,
        printer_name,
        data,
        db,
        archive_data=archive_data,
        good_url=good_url,
        reject_url=reject_url,
        confirm_url=confirm_url,
        archive_id=archive_id,
        run_id=run.id if run is not None else None,
    )
    return True


async def _printer_gone(db, printer_id: int) -> bool:
    """Whether the printer was deleted. A column read: the session's loaded
    Printer would otherwise answer for the database."""
    from backend.app.models.printer import Printer

    return await db.scalar(select(Printer.id).where(Printer.id == printer_id)) is None


async def _drop_archive_of_deleted_printer(db, printer_id: int, archive_id: int) -> bool:
    """Remove the archive just written if its printer was deleted meanwhile.

    The delete route sweeps the printer's archives before it commits, so a row
    committed after that sweep (the check before writing passed while the
    delete was still uncommitted) is left for a printer that will never report
    the print's end. A row the sweep reached is the route's: deleted with the
    printer's archives, or detached (printer_id NULL) when the user kept them,
    and then left as it is. Either way nothing is registered for it. Run after
    the archive's commit, before anything is registered for it.
    """
    from backend.app.models.archive import PrintArchive

    if not await _printer_gone(db, printer_id):
        return False
    owner = await db.scalar(select(PrintArchive.printer_id).where(PrintArchive.id == archive_id))
    if owner == printer_id:
        logging.getLogger(__name__).info(
            "Printer %s was deleted while archive %s was written; removing it", printer_id, archive_id
        )
        await ArchiveService(db).delete_archive(archive_id)
    await forget_printer(printer_id)
    return True


async def _refused_for_deleted_printer(db, printer_id: int, what: str) -> bool:
    """After an IntegrityError on a print start's archive write: whether it was
    the printer being deleted, forgotten then (the caller returns).

    PostgreSQL: the delete route locks the printer from its archive sweep to its
    commit, so an archive written or adopted for it meanwhile (one that sets
    printer_id) waits and the printer's foreign key then refuses it. That is
    the printer being deleted, not an error; anything else is re-raised by the
    caller.
    """
    await db.rollback()
    if not await _printer_gone(db, printer_id):
        return False
    logging.getLogger(__name__).info("Printer %s was deleted while %s; refused", printer_id, what)
    await forget_printer(printer_id)
    return True


async def _forget_if_printer_gone(printer_id: int) -> None:
    """At the end of a print start: the slow steps after the last check (smart
    plug, notifications, the timelapse baseline's FTP listing) can outlast the
    printer's delete and its forget_printer, and then wrote state back.
    (An ActivePrintSpoolman row written then is the init_db orphan sweep's on
    SQLite; PostgreSQL refuses it.)

    Its own session: those steps can leave the handler's needing a rollback (a
    write to the archive the delete removed). Never raises: it runs inside the
    fallback branch's try, whose except reports the archive as failed.
    """
    try:
        async with async_session() as db:
            gone = await _printer_gone(db, printer_id)
        if gone:
            await forget_printer(printer_id)
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not check whether printer %s was deleted during its print start", printer_id, exc_info=True
        )


async def _announce_plate_check_failed(printer_id: int, printer_name: str, reason: str) -> None:
    """Tell the UI a plate check could not run. It does not block the print,
    but an unchecked plate is not an empty one."""
    try:
        await ws_manager.broadcast(
            {"type": "plate_check_failed", "printer_id": printer_id, "printer_name": printer_name, "reason": reason}
        )
    except Exception as e:
        logging.getLogger(__name__).warning("[PLATE CHECK] Could not announce the failed check: %s", e)


def _expected_print_keys(printer_id: int, filename: str | None, subtask_name: str | None) -> list[tuple[int, str]]:
    """The ``_expected_prints`` keys a print start may be registered under."""
    keys: list[tuple[int, str]] = []
    if subtask_name:
        keys.append((printer_id, subtask_name))
        keys.append((printer_id, f"{subtask_name}.3mf"))
        keys.append((printer_id, f"{subtask_name}.gcode.3mf"))
    if filename:
        fname = filename.split("/")[-1] if "/" in filename else filename
        keys.append((printer_id, fname))
        # Strip extensions to match
        base = fname.replace(".gcode", "").replace(".3mf", "")
        keys.append((printer_id, base))
        keys.append((printer_id, f"{base}.3mf"))
    return keys


async def _dispatched_by_bambuddy(db, printer_id: int, filename: str | None, subtask_name: str | None) -> bool:
    """Whether this print start is one Bambuddy sent to the printer."""
    if any(key in _expected_prints for key in _expected_print_keys(printer_id, filename, subtask_name)):
        return True
    from backend.app.models.archive import PrintArchive
    from backend.app.models.print_queue import PrintQueueItem

    # The queue row the scheduler sets to printing before it sends -- but only
    # when it was sent as this print: a row left printing by a run whose end
    # was missed names another file.
    dispatched_names = (
        await db.execute(
            select(PrintArchive.filename)
            .join(PrintQueueItem, PrintQueueItem.archive_id == PrintArchive.id)
            .where(PrintQueueItem.printer_id == printer_id, PrintQueueItem.status == "printing")
        )
    ).scalars()
    observed = [name for name in (subtask_name, (filename or "").rsplit("/", 1)[-1]) if name]
    return any(
        _subtask_names_match(_subtask_name_from_filename(dispatched), _subtask_name_from_filename(seen))
        for dispatched in dispatched_names
        if dispatched
        for seen in observed
    )


async def _adopt_archive_for_run(
    db: AsyncSession,
    archive,
    printer_id: int,
    *,
    starting_plate_id: int | None,
    effective_subtask_id: str | None,
    logger: logging.Logger,
    started_at: datetime | None = None,
) -> bool:
    """Start a print's run on an archive that already exists: a reprint, a
    queue print of a file printed before, or the same slice sent again from the
    slicer (#1634). The archive says "printing" from now, without the previous
    run's outcome, answer or timelapse, and on this printer with this print's
    job id. False when the printer was deleted meanwhile: the adoption is
    undone or was refused, the printer is forgotten, and the caller stops.
    """
    from backend.app.models.archive import PrintArchive

    # As it was before this adoption: put back if the printer turns
    # out to have been deleted while it was adopted (below).
    before_adoption = {
        attr.columns[0].name: getattr(archive, attr.key)
        for attr in sa_inspect(PrintArchive).column_attrs
        if attr.key != "id"
    }

    # Update archive status to printing
    archive.status = "printing"
    archive.started_at = started_at or datetime.now(timezone.utc)
    # The previous run's outcome is not this one's: a reprint that
    # completes must not keep showing why the last one failed.
    archive.failure_reason = None
    archive.completed_at = None

    # The previous run's answer is still on this row and the
    # completion prompt is gated on ``user_verdict is None`` (#1898),
    # so without a reset the second run inherits the first run's
    # verdict: no prompt at all, and a green "good" badge on a run
    # nobody ever judged.
    if archive.confirm_requested:
        archive.user_verdict = None
        archive.user_verdict_source = None
        archive.user_verdict_at = None
        archive.confirm_token = None
        archive.confirm_token_used_at = None

    # Reprint of an archive reuses the source row. Without resetting
    # ``timelapse_path`` _scan_for_timelapse_with_retries early-returns
    # ("already has timelapse") and _capture_finish_photo_from_timelapse
    # extracts the *original* print's last frame, which then ships in
    # the completion notification (#1707). Clear the path so the
    # scanner runs fresh; also unlink the old video file so reprints
    # don't accumulate orphans in the archive directory. Photos list
    # is left alone — accumulating one finish photo per run is fine.
    # The print-start baseline (#2704) is stale for the same reason:
    # it describes the printer before the previous run. The capture
    # below overwrites it, but clear it here too so an early failure
    # can't leave the scan diffing against the wrong snapshot.
    #
    # Unlinked only when it is the same plate printing again. Every
    # plate of a Send All shares this archive, and the video on it
    # can be the only copy of another plate's run -- the printer's
    # was deleted once it attached (#3275). That one is left in the
    # archive directory, which goes with the archive. A video whose
    # plate is not on record (attached by hand, or before the
    # column existed) is kept too where the 3MF has other plates,
    # or cannot be read: nothing tells it apart from another plate's,
    # and keeping costs one file where deleting can cost the only
    # copy. On an archive with exactly one plate it is that plate's.
    archive.timelapse_baseline = None
    stale_timelapse_relpath = archive.timelapse_path
    stale_timelapse_plate_id = archive.timelapse_plate_id
    if stale_timelapse_relpath:
        archive.timelapse_path = None
        archive.timelapse_plate_id = None
    stale_is_this_plates = stale_timelapse_plate_id == starting_plate_id
    if stale_timelapse_relpath and stale_timelapse_plate_id is None and archive.file_path:
        from backend.app.services.archive import plate_indexes_in_3mf

        plates = await asyncio.to_thread(
            plate_indexes_in_3mf,
            app_settings.base_dir / archive.file_path,  # SEC-PATH-OK: stored relative archive path
        )
        stale_is_this_plates = len(plates) == 1
    if stale_timelapse_relpath and not stale_is_this_plates:
        logger.info(
            "Kept timelapse %s of plate %s on archive %s: plate %s is starting",
            stale_timelapse_relpath,
            stale_timelapse_plate_id,
            archive.id,
            starting_plate_id,
        )
    # The video is deleted once the adoption stands (below).
    delete_stale_video = bool(stale_timelapse_relpath) and stale_is_this_plates
    # Update on first-set OR on reprint (the queue dispatcher mints
    # a fresh subtask_id per dispatch in bambu_mqtt:3647). Skipping
    # the rewrite for reprints leaves the archive holding the FIRST
    # run's id; if MQTT then reconnects mid-print, the reconciler
    # (#1542) compares the stale stored id against the printer's
    # live id, sees a mismatch, and synthesises a bogus PRINT
    # COMPLETE — exactly the false-positive "Print Stopped" reported
    # in #1807. Inequality check preserves the noop-on-stable-push
    # behaviour the earlier `not archive.subtask_id` guard provided.
    if effective_subtask_id and archive.subtask_id != effective_subtask_id:
        archive.subtask_id = effective_subtask_id
    # #1403 follow-up: VP-queue archives are created with
    # printer_id=None at queue-add time (we don't know which
    # printer will run the job yet). When the print actually
    # starts on a specific printer the expected-archive lookup
    # used to skip this assignment, leaving printer_id=None
    # forever — which then disables the "Scan for timelapse"
    # button in ArchivesPage (gated on !archive.printer_id).
    if archive.printer_id != printer_id:
        archive.printer_id = printer_id
    adopting_id = archive.id  # a rollback expires the object
    try:
        await db.commit()
    except (IntegrityError, StaleDataError):
        # The archive stays unchanged, or is gone: "delete archives"
        # removed the row under the adoption, which then matched no
        # row (StaleDataError) rather than being refused.
        if await _refused_for_deleted_printer(db, printer_id, f"archive {adopting_id} was adopted"):
            return False
        raise

    # The printer can be deleted between the check above and this
    # commit (the route's transaction lasts seconds), and the commit
    # then adopted the archive anyway: status, verdict and timelapse
    # changed, and the deleted printer's id written on a row the
    # route had detached or never touched. Undo the adoption.
    if await _printer_gone(db, printer_id):
        logger.info(
            "Printer %s was deleted while archive %s was adopted; undoing the adoption",
            printer_id,
            archive.id,
        )
        # Everything as before this adoption. The printer it had
        # then stays, unless it was the deleted one: the route
        # detached that row (kept) or deleted it (no row matches).
        previous_printer = before_adoption["printer_id"]
        await db.execute(
            update(PrintArchive)
            .where(PrintArchive.id == archive.id)
            .values(
                {
                    **before_adoption,
                    "printer_id": None if previous_printer == printer_id else previous_printer,
                }
            )
        )
        await db.commit()
        await forget_printer(printer_id)
        return False

    await _drop_replaced_plate_videos(
        db,
        archive.id,
        starting_plate_id,
        stale_timelapse_relpath if delete_stale_video else None,
        logger,
    )
    return True


async def _claim_slicer_resend_archive(db: AsyncSession, printer_id: int, source: Path):
    """The archive a print sent from the slicer adds its run to, or None for a
    new one (#1634): the same G-code, so the same slice sent again in a new 3MF.

    As a queue print of a file printed before (``_claim_reusable_archive`` in
    the scheduler): the same owner (who started the print, nobody for a print
    from the slicer) and no project, and no File Manager file, whose own prints
    find its archive by the file's bytes. Not one a merge is moving. Held in
    ``archive_work`` from here, with no await between, until the caller
    releases it once the run is open.

    Returns the archive and whether something else holds it already: a queue
    dispatch uploading or printing its file, which the file must stay for.
    """
    from backend.app.models.archive import PrintArchive
    from backend.app.services import archive_work
    from backend.app.services.archive_gcode_hash import gcode_fingerprint

    # Unzipping a large 3MF takes seconds: off the event loop.
    fingerprint = await asyncio.to_thread(gcode_fingerprint, source)
    if not fingerprint:
        return None
    owner_id = await _print_user_id_if_still_there(db, printer_manager.get_current_print_user(printer_id))
    owner = PrintArchive.created_by_id.is_(None) if owner_id is None else PrintArchive.created_by_id == owner_id
    candidates = (
        await db.scalars(
            select(PrintArchive)
            .where(
                PrintArchive.gcode_hash == fingerprint,
                owner,
                PrintArchive.project_id.is_(None),
                PrintArchive.library_file_id.is_(None),
                PrintArchive.deleted_at.is_(None),
            )
            .order_by(PrintArchive.id.desc())
        )
    ).all()
    for candidate in candidates:
        if archive_work.is_merging(candidate.id):
            continue
        in_use = archive_work.is_held(candidate.id)
        archive_work.hold(candidate.id)
        return candidate, in_use
    return None


async def _start_slicer_resend_run(
    db: AsyncSession,
    archive,
    printer_id: int,
    *,
    source: Path,
    print_data: dict,
    subtask_id: str | None,
    started_at: datetime | None,
    original_filename: str | None,
    logger: logging.Logger,
    file_in_use: bool = False,
):
    """Start this print's run on the archive ``_claim_slicer_resend_archive``
    found (#1634). The archive takes the new file in place of its own, unless
    another print of it is running, or a queue dispatch holds it
    (``file_in_use``): that one still reads the file (its upload, pauses,
    objects and estimate), and the G-code is the same. None when the printer
    was deleted meanwhile; the caller stops.
    """
    from backend.app.models.print_log import INCLUDE_OPEN_RUNS, RUN_OPEN, PrintLogEntry

    printing_elsewhere = file_in_use or (
        await db.scalar(
            select(PrintLogEntry.id)
            .where(PrintLogEntry.archive_id == archive.id, PrintLogEntry.status == RUN_OPEN)
            .limit(1)
            .execution_options(**{INCLUDE_OPEN_RUNS: True})
        )
        is not None
    )
    if not printing_elsewhere:
        replaced = await ArchiveService(db).archive_print(
            printer_id=printer_id,
            source_file=source,
            print_data=print_data,
            subtask_id=subtask_id,
            original_filename=original_filename,
            replace_archive_id=archive.id,
        )
        if replaced is not None:
            archive = replaced
        else:
            # The copy failed its check, or the printer is gone (the adoption
            # below says so): the run still joins, on the file it has.
            logger.warning("Archive %s keeps its file: the one sent again could not be taken", archive.id)
    client = printer_manager.get_client(printer_id)
    if not await _adopt_archive_for_run(
        db,
        archive,
        printer_id,
        starting_plate_id=resolve_plate_id(client.state) if client else None,
        effective_subtask_id=subtask_id,
        logger=logger,
        started_at=started_at,
    ):
        return None
    return archive


async def _switch_to_detection_camera(printer_id: int, printer, logger) -> None:
    """Put the live view on the camera failure detection reads, once (#3870).

    Opt-in per printer (``detection_camera_at_print_start``): detection pauses
    while the other camera is live, so a view left on it in Studio or Handy
    would leave the print unwatched. This is the switch at print start; during
    the print the same opt-in switches back once nobody has watched the other
    camera for a minute (services/detection_camera_keeper.py). The command is
    sent and not waited on, so it never holds up the start; the MQTT callback
    picks up the confirming report like any switch.
    Not for an external camera (failure detection's rule: enabled and a URL),
    which the live-view switch does not move, nor for a printer no active
    detection provider watches: the keeper's rule (``detection_watches``).
    """
    try:
        if printer.detection_camera_at_print_start is not True:
            return
        if printer.external_camera_enabled and printer.external_camera_url:
            return
        state = printer_manager.get_status(printer_id)
        live = live_camera_for(state)
        if state is None or not state.connected or live is None:
            return
        wanted = printer.detection_camera or CHAMBER
        target = camera_id(wanted)
        if live == wanted or target is None or target not in state.liveview_cameras:
            return
        # Last: it reads both providers' settings.
        if not (await detection_watches())(printer_id):
            return
        client = printer_manager.get_client(printer_id)
        sent = bool(client and client.set_liveview_camera(target))
        logger.info(
            "[DETECTION CAMERA] Print start on printer %s: %s -> %s, %s",
            printer_id,
            live,
            wanted,
            "switch sent" if sent else "switch could not be sent",
        )
    except Exception:
        logger.warning("[DETECTION CAMERA] Switch at print start failed for printer %s", printer_id, exc_info=True)


# camera:view_own streams (#3854) end with every print start and end, whoever
# calls the handler (the printer manager, reconcile_stale_active_prints).
@ends_own_camera_views(starts_print=True)
async def on_print_start(printer_id: int, data: dict):
    """Handle print start - archive the 3MF file immediately."""
    logger = logging.getLogger(__name__)
    # The print's start, before the 3MF download that the archive waits for
    # (#3327): a minute of it would otherwise be missing from the print time.
    detected_at = datetime.now(timezone.utc)

    logger.info("[CALLBACK] on_print_start called for printer %s, data keys: %s", printer_id, list(data.keys()))

    octoeverywhere_detection_service.reset_printer(printer_id)

    try:
        notify_live_activities.print_started(printer_id, printer_manager.get_status(printer_id), data)
    except Exception:
        logger.exception("Notify Live Activity start hook failed for printer %s", printer_id)

    # Clear any stale user-stopped flag from previous print cycles
    _user_stopped_printers.discard(printer_id)
    _kill_switch_stopped.discard(printer_id)
    # A new print starts its milestones from zero (#3211). The status path only
    # resets on progress below 5 while not printing, which a printer that goes
    # from FINISH at 100% straight into a new print at a preparation-phase 85%
    # never shows. This callback does not fire after a Bambuddy restart (#1304)
    # or on resume from pause, so it cannot repeat a milestone mid-print.
    _last_progress_milestone[printer_id] = 0
    _kill_switch_notification_tasks.pop(printer_id, None)

    # #1721: drop any leftover pre-captured finish frame from a prior print
    # so a never-consumed cache entry can't bleed into the new print's photo.
    _stage22_finish_frames.pop(printer_id, None)
    # #1867: same for the in-print frame bank — a queued print must not reuse
    # the previous job's banked frame.
    _inprint_frame_bank.pop(printer_id, None)
    _inprint_frame_bank_ts.pop(printer_id, None)
    # #2547: bind (or clear) the "this print ends with injected End G-code" flag.
    # Unconditional, so a print Bambuddy didn't dispatch drops the previous
    # print's flag instead of inheriting it.
    print_dispatch_context.adopt(printer_id)

    # Cancel any active bed cooldown waiter for this printer
    if _bed_cool_waiters.pop(printer_id, None):
        logger.info("[BED-COOL] Cancelled bed cooldown waiter for printer %s (new print started)", printer_id)

    # Clear cached cover images so the new print's thumbnail is fetched fresh
    from backend.app.api.routes.printers import clear_cover_cache

    clear_cover_cache(printer_id)

    await ws_manager.send_print_start(printer_id, data)

    # Notify when the print-start AMS mapping references tray slots without spool assignments.
    await notify_missing_spool_assignments_on_print_start(printer_id, data, logger)

    # MQTT relay - publish print start
    try:
        printer_info = printer_manager.get_printer(printer_id)
        if printer_info:
            await mqtt_relay.on_print_start(
                printer_id,
                printer_info.name,
                printer_info.serial_number,
                data.get("filename", ""),
                data.get("subtask_name", ""),
            )
    except Exception:
        pass  # Don't fail print start callback if MQTT fails

    # Capture AMS tray remain%, the assignment snapshot, the dispatched plate
    # and mapping, and the seeded tray-change log.
    #
    # Unconditional, for both inventory backends. This only *captures* — the
    # writing is still split, with the internal tracker skipped at completion
    # when Spoolman owns usage. Spoolman's own durable row (#1820) already
    # carries its plate-scoped 3MF figures and stored mapping, but not the
    # tray-change log, and that log is the only record of which spool fed
    # which layers when AMS Filament Backup swaps trays mid-print. Capturing
    # it on one side only would leave Spoolman users with the mid-print
    # restart bug this fixes for everyone else.
    try:
        async with async_session() as db:
            from backend.app.api.routes.settings import get_setting
            from backend.app.services.usage_tracker import on_print_start as usage_on_print_start

            _spoolman_on = await get_setting(db, "spoolman_enabled")
            await usage_on_print_start(
                printer_id,
                data,
                printer_manager,
                db=db,
                spoolman_owns_usage=bool(_spoolman_on) and _spoolman_on.lower() == "true",
            )
    except Exception as e:
        logger.warning("Usage tracker on_print_start failed: %s", e)

    # Track if notification was sent (to avoid sending twice)
    notification_sent = False

    # Smart plug automation: turn on plug when print starts
    try:
        async with async_session() as db:
            await smart_plug_manager.on_print_start(printer_id, db)
    except Exception as e:
        logger.warning("Smart plug on_print_start failed: %s", e)

    async with async_session() as db:
        from backend.app.models.printer import Printer
        from backend.app.services.bambu_ftp import list_files_async

        result = await db.execute(select(Printer).where(Printer.id == printer_id))
        printer = result.scalar_one_or_none()

        # Plate detection check - pause if objects detected on build plate
        logger.info(
            f"[PLATE CHECK] printer_id={printer_id}, plate_detection_enabled={printer.plate_detection_enabled if printer else 'NO PRINTER'}"
        )
        # Objects found on the plate paused the print (#3870: then the view is
        # left alone, see _switch_to_detection_camera below).
        plate_check_paused = False
        if printer and printer.plate_detection_enabled:
            logger.info("[PLATE CHECK] ENTERING plate detection code for printer %s", printer_id)
            # Release the pooled DB connection before the plate-detection camera
            # work (a 2.5s light-settle sleep + FTP/camera capture). Only the
            # printer SELECT has run so far — nothing to persist — so this commit
            # is a data-noop that ends the read transaction and returns the
            # connection to the pool during the I/O (issue #2572). expire_on_commit
            # =False keeps printer.* readable; on_plate_not_empty (rare) and the
            # archive lookups below re-acquire a fresh connection on next execute.
            await db.commit()
            try:
                from backend.app.services.plate_detection import check_plate_empty

                # The light is held, not switched, so a live view opened
                # meanwhile keeps it when the check lets go (SP-C11). Every
                # printer, whatever the camera light mode: detection needs it.
                plate_photo_data = None
                objects_detected = False
                check_failure: str | None = None
                async with camera_light(printer, any_mode=True, settle=2.5):
                    logger.info("[PLATE CHECK] Running plate detection for printer %s", printer_id)
                    # References are per camera; an external camera has no BirdsEye.
                    # The manual check's rule: the camera the capture really reads (#3870).
                    use_external = captures_from_external_camera(printer)
                    plate_camera = None if use_external else live_camera_for(printer_manager.get_status(printer_id))
                    plate_result = await check_plate_empty(
                        printer_id=printer_id,
                        ip_address=printer.ip_address,
                        access_code=printer.access_code,
                        model=printer.model,
                        include_debug_image=False,
                        external_camera_url=printer.external_camera_url,
                        external_camera_type=printer.external_camera_type,
                        use_external=use_external,
                        roi=plate_roi_for(printer, plate_camera),  # the camera's own area (#3870)
                        external_camera_snapshot_url=printer.external_camera_snapshot_url,
                        camera=plate_camera,
                    )

                    # No reference to compare against is a check that did not
                    # run either: say so rather than call the plate empty.
                    check_failure = getattr(plate_result, "failure_reason", None) or (
                        "not_calibrated" if plate_result.needs_calibration else None
                    )
                    objects_detected = not check_failure and not plate_result.is_empty
                    if objects_detected:
                        # Objects detected - pause the print!
                        logger.warning(
                            f"[PLATE CHECK] Objects detected on plate for printer {printer_id}! "
                            f"Confidence: {plate_result.confidence:.0%}, Diff: {plate_result.difference_percent:.1f}%"
                        )
                        pause_client = printer_manager.get_client(printer_id)
                        if pause_client:
                            pause_client.pause_print()
                            logger.info("[PLATE CHECK] Print paused for printer %s", printer_id)

                        # Snapshot while the light's still on — restoring it first
                        # would leave the notification with a dark photo.
                        try:
                            plate_photo_data = await _capture_snapshot_for_notification(printer_id, printer, logger)
                        except Exception as snap_err:
                            logger.warning(
                                "[PLATE CHECK] Failed to capture snapshot for printer %s: %s", printer_id, snap_err
                            )

                if objects_detected:
                    plate_check_paused = True
                    # Send notification about plate not empty
                    await ws_manager.broadcast(
                        {
                            "type": "plate_not_empty",
                            "printer_id": printer_id,
                            "printer_name": printer.name,
                            "message": f"Objects detected on build plate! Print paused. (Diff: {plate_result.difference_percent:.1f}%)",
                        }
                    )

                    # Also send push notification
                    try:
                        await notification_service.on_plate_not_empty(
                            printer_id=printer_id,
                            printer_name=printer.name,
                            db=db,
                            difference_percent=plate_result.difference_percent,
                            image_data=plate_photo_data,
                        )
                    except Exception as notif_err:
                        logger.warning("[PLATE CHECK] Failed to send notification: %s", notif_err)
                elif check_failure:
                    logger.warning(
                        "[PLATE CHECK] Plate check could not run for printer %s (%s): %s; proceeding with print",
                        printer_id,
                        check_failure,
                        plate_result.message,
                    )
                    await _announce_plate_check_failed(printer_id, printer.name, check_failure)
                else:
                    logger.info("[PLATE CHECK] Plate is empty for printer %s, proceeding with print", printer_id)
            except Exception as plate_err:
                # Don't block print on plate detection errors
                logger.warning(
                    "[PLATE CHECK] Plate check could not run for printer %s: %s; proceeding with print",
                    printer_id,
                    plate_err,
                )
                await _announce_plate_check_failed(printer_id, printer.name, "error")

        if not printer:
            logger.info("[CALLBACK] Skipping archive - printer not found in database")
            if not notification_sent:
                await _send_print_start_notification(printer_id, data, logger=logger)
            return

        # Skip the printer's own jobs — a calibration run is not a user's print.
        # See is_internal_printer_job for what counts and why both fields are
        # tested; the pressure-advance line reports as a subtask name with no
        # /usr/ path, which the old prefix-only test here missed entirely.
        #
        # No notification either. The event describes the printer calibrating
        # itself, so "Print started" is as wrong as the archive was, and the
        # matching completion is suppressed in on_print_complete for the same
        # reason. Checked before the auto-archive switches, whose "off" path
        # still notifies.
        # A /usr/ path is the printer's own file. A name alone is not proof: a
        # print Bambuddy dispatched is never one, whatever it is called.
        # Dispatched = an expected print, or, after a restart that lost those,
        # a queue job printing on the printer.
        if is_internal_printer_job(data.get("filename", ""), data.get("subtask_name", "")) and (
            (data.get("filename") or "").startswith("/usr/")
            or not await _dispatched_by_bambuddy(db, printer_id, data.get("filename", ""), data.get("subtask_name", ""))
        ):
            logger.info(
                "[CALLBACK] Skipping archive — internal printer job detected: filename=%s, subtask=%s",
                data.get("filename", ""),
                data.get("subtask_name", ""),
            )
            return

        # A user's print from here on: the detection camera keeper skips the
        # printer's own jobs by name alone, and needs this answer (#3870).
        detection_camera_keeper.note_user_print(printer_id)

        # After the plate check, which must not capture mid-switch, and only for
        # a user's print: the printer's own jobs keep their view. Not when the
        # check paused the print: someone is about to look at the plate (#3870).
        if not plate_check_paused:
            await _switch_to_detection_camera(printer_id, printer, logger)

        # The global switch is the master: off, no printer archives prints
        # started outside Bambuddy; on, each printer's own switch decides.
        from backend.app.api.routes.settings import get_setting

        _global_auto_archive = await get_setting(db, "auto_archive")
        _global_archives = _global_auto_archive is None or _global_auto_archive.lower() == "true"
        archives_prints = printer.auto_archive and _global_archives
        if not archives_prints:
            # auto-archive disabled — check if there's an expected print (dispatched
            # by BamBuddy via queue/reprint) that already has an archive to promote.
            # If so, fall through to the expected-print handling below so the archive
            # is tracked in _active_prints and usage tracking works at completion.
            _fn = data.get("filename", "")
            _sn = data.get("subtask_name", "")
            _check_keys: list[tuple[int, str]] = []
            if _sn:
                _check_keys += [
                    (printer_id, _sn),
                    (printer_id, f"{_sn}.3mf"),
                    (printer_id, f"{_sn}.gcode.3mf"),
                ]
            if _fn:
                _base_fn = _fn.split("/")[-1] if "/" in _fn else _fn
                _check_keys.append((printer_id, _base_fn))
                _no_archive_base = _base_fn.replace(".gcode", "").replace(".3mf", "")
                _check_keys += [
                    (printer_id, _no_archive_base),
                    (printer_id, f"{_no_archive_base}.3mf"),
                ]

            _has_expected = any(k in _expected_prints for k in _check_keys)

            if not _has_expected:
                # No expected print — truly external print (started from slicer/touchscreen).
                # Say which switch it was: before 1.3.0 the global one was saved
                # and never read, so an install upgraded with it off stopped
                # archiving with nothing to point at it (#3477).
                if not _global_archives:
                    logger.info(
                        "[CALLBACK] Skipping archive: the global 'Auto-archive prints' switch "
                        "(Settings > General > Archive Settings) is off, and Bambuddy did not start this print"
                    )
                else:
                    logger.info(
                        "[CALLBACK] Skipping archive: auto-archive is off for printer %s, "
                        "and Bambuddy did not start this print",
                        printer_id,
                    )
                if not notification_sent:
                    _no_archive_creator: int | None = None
                    for _key in _check_keys:
                        _expected_prints.pop(_key, None)
                        _expected_print_registered_at.pop(_key, None)
                        popped_creator = _expected_print_creators.pop(_key, None)
                        if _no_archive_creator is None:
                            _no_archive_creator = popped_creator
                    _creator_data = {"created_by_id": _no_archive_creator} if _no_archive_creator else None
                    await _send_print_start_notification(printer_id, data, _creator_data, logger)
                return
            else:
                logger.info("[CALLBACK] auto_archive disabled but expected print found — promoting archive")

        # Get the filename and subtask_name
        filename = data.get("filename", "")
        subtask_name = data.get("subtask_name", "")

        # MQTT subtask_id uniquely identifies a print job on the printer. When
        # present, it lets us match an archive across a backend restart (#972):
        # same id → same print → resume the existing row instead of cancelling
        # it and recreating from scratch (which loses started_at). Treat "0"
        # and "" as absent — Bambu reports "0" for non-cloud / local prints.
        raw_mqtt = data.get("raw_data") or {}
        subtask_id = raw_mqtt.get("subtask_id")
        if subtask_id is not None:
            subtask_id = str(subtask_id).strip()
            if subtask_id in ("", "0"):
                subtask_id = None

        logger.info("[CALLBACK] Print start detected - filename: %s, subtask: %s", filename, subtask_name)

        if not filename and not subtask_name:
            # Send notification without archive data (no filename)
            logger.info("[CALLBACK] Skipping archive - no filename or subtask_name")
            if not notification_sent:
                await _send_print_start_notification(printer_id, data, logger=logger)
            return

        # Check if this is an expected print from reprint/scheduled
        expected_keys = _expected_print_keys(printer_id, filename, subtask_name)

        expected_archive_id = None
        # Who queued it, taken with the entries it was registered beside: left
        # behind once those are gone (the archive deleted mid-dispatch, or the
        # start notification already sent), the expiry never saw it, and an
        # unrelated later print of that name was attributed to that user (EP-2).
        fallback_creator = None
        for key in expected_keys:
            expected_archive_id = _expected_prints.pop(key, None)
            _expected_print_registered_at.pop(key, None)
            if expected_archive_id:
                # Clean up other possible keys for this print
                for other_key in expected_keys:
                    _expected_prints.pop(other_key, None)
                    _expected_print_registered_at.pop(other_key, None)
                    creator = _expected_print_creators.pop(other_key, None)
                    if fallback_creator is None:
                        fallback_creator = creator
                break

        if expected_archive_id:
            # This is a reprint/scheduled print - use existing archive, don't create new one
            logger.info("Using expected archive %s for print (skipping duplicate)", expected_archive_id)
            # Bambuddy dispatched it: the kill switch's fast path keeps it as
            # Bambuddy's once the expected entry is consumed here.
            _owned_print_archive_ids.add(expected_archive_id)
            from backend.app.models.archive import PrintArchive

            result = await db.execute(select(PrintArchive).where(PrintArchive.id == expected_archive_id))
            archive = result.scalar_one_or_none()

            # Deleted after this handler loaded it (the plate check waits
            # seconds) but before the route forgot the expected print: the
            # archive the route kept or deleted is left as the route left it.
            if archive and await _printer_gone(db, printer_id):
                logger.info(
                    "Printer %s was deleted before its print started; not adopting archive %s", printer_id, archive.id
                )
                await forget_printer(printer_id)
                return

            if archive:
                # Persist a restart-stable id so a later restart resumes this
                # archive by subtask_id instead of name-matching + duplicating
                # it (#1485). The printer often hasn't echoed subtask_id back
                # this soon after dispatch, so fall back to the id Bambuddy
                # minted when it sent the print command. Scoped to this
                # expected-print branch on purpose: an expected match means
                # Bambuddy dispatched this exact print in this process, so the
                # client's last-dispatch id genuinely belongs to it — using it
                # for an externally-started print could mis-tag the archive.
                effective_subtask_id = subtask_id
                if not effective_subtask_id:
                    _client = printer_manager.get_client(printer_id)
                    _dispatched = getattr(_client, "last_dispatch_subtask_id", None) if _client else None
                    if _dispatched:
                        effective_subtask_id = str(_dispatched).strip() or None
                starting_plate_id = _print_plate_ids.get((printer_id, expected_archive_id))
                if not await _adopt_archive_for_run(
                    db,
                    archive,
                    printer_id,
                    starting_plate_id=starting_plate_id,
                    effective_subtask_id=effective_subtask_id,
                    logger=logger,
                ):
                    return

                # Track as active print
                _bind_active_print(printer_id, archive.id, archive.filename, filename, subtask_name)
                await _open_run_for(archive.id, printer_id, subtask_id)

                # Start timelapse session if external camera is enabled (#1353).
                # Queue / VP-dispatched prints land here in the expected-archive
                # branch and used to skip start_session entirely — frames were
                # never captured and the post-print stitch silently returned None.
                _maybe_start_layer_timelapse(printer, printer_id, archive.id)

                # Inject ams_mapping into usage tracker session — the session was created
                # before expected-print promotion, so it may have ams_mapping=None when
                # the MQTT request topic subscription failed (common on P1S/A1).
                _stored_map = _print_ams_mappings.get((printer_id, expected_archive_id))
                _stored_plate_id = _print_plate_ids.get((printer_id, expected_archive_id))
                if _stored_map or _stored_plate_id is not None:
                    try:
                        from backend.app.services.usage_tracker import _active_sessions

                        _ut_session = _active_sessions.get(printer_id)
                        if _ut_session and _stored_map and not _ut_session.ams_mapping:
                            _ut_session.ams_mapping = _stored_map
                            logger.info("[CALLBACK] Injected ams_mapping into usage tracker session: %s", _stored_map)
                        # plate_id injection covers direct-Print of plate N of a multi-plate
                        # 3MF — queue prints already capture it via the on_print_start queue
                        # lookup, but direct-Print never goes through the queue (#1697).
                        if _ut_session and _stored_plate_id is not None and _ut_session.plate_id is None:
                            _ut_session.plate_id = _stored_plate_id
                            logger.info("[CALLBACK] Injected plate_id into usage tracker session: %s", _stored_plate_id)
                    except Exception:
                        pass

                # Set up energy tracking (#941: persist start on archive row)
                await _record_energy_start(archive, printer_id, db, context="expected-print")

                await ws_manager.send_archive_updated(
                    {
                        "id": archive.id,
                        "status": "printing",
                    }
                )

                # Send notification with archive data (reprint/scheduled)
                if not notification_sent:
                    # Use archive's created_by_id; fall back to the creator registered via
                    # register_expected_print (handles library-file-based queue items where
                    # the freshly-created archive has no created_by_id yet), taken above.
                    archive_data = {
                        "print_time_seconds": _run_print_time_seconds(archive, printer_id),
                        "created_by_id": archive.created_by_id or fallback_creator,
                    }
                    await _send_print_start_notification(printer_id, data, archive_data, logger)

                # Extract printable objects from the archived 3MF file
                _load_objects_from_archive(archive, printer_id, logger)
                if archive.file_path:
                    _load_pauses_from_3mf(app_settings.base_dir / archive.file_path, printer_id)

                # Store Spoolman tracking data for per-filament usage reporting
                try:
                    await _store_spoolman_print_data(
                        printer_id,
                        archive.id,
                        archive.file_path,
                        db,
                        printer_manager,
                        ams_mapping=_get_start_ams_mapping(data, printer_id, archive.id),
                        plate_id=_get_start_plate_id(printer_id, archive.id),
                    )
                except Exception as e:
                    logger.warning("[SPOOLMAN] Failed to store tracking data: %s", e)

                # Price the print from its spools now rather than only at completion (#3261)
                _schedule_archive_cost_estimate(
                    printer_id,
                    archive.id,
                    printer_manager,
                    ams_mapping=_get_start_ams_mapping(data, printer_id, archive.id),
                    plate_id=_get_start_plate_id(printer_id, archive.id),
                    session_factory=async_session,
                )

                # Capture timelapse file baseline for snapshot-diff on completion
                # (mirrors the new-archive branch). Queue / VP-dispatched prints
                # hit this branch — without the baseline the completion-time scan
                # falls into its "take baseline now" fallback, which snapshots
                # AFTER the new MP4 already exists and never matches a diff
                # (#1403 follow-up — see pwostran's 2026-05-18 support bundle).
                await _capture_timelapse_baseline_at_start(printer, printer_id, logger, archive_id=archive.id)
                await _forget_if_printer_gone(printer_id)
                return  # Skip creating a new archive

            # The archive was deleted after the job was queued.
            if not archives_prints:
                # Only the expected print brought a printer that does not
                # archive this far; with it gone, nothing is archived.
                return
            # Otherwise archive the print anew rather than drop it, so it still
            # gets its notification, usage tracking and history.
            logger.warning(
                "Expected archive %s for printer %s no longer exists; archiving the print anew",
                expected_archive_id,
                printer_id,
            )

        # Check if there's already a "printing" archive for this printer/file
        # This prevents duplicates when backend restarts during an active print
        from backend.app.models.archive import PrintArchive

        existing_archive: PrintArchive | None = None
        resumed_by_run = False

        # Best match: this job's run, open on the printer since the print
        # started. The archive row is shared by every plate of it, and its
        # printer, job id and status are the latest start's, which may be
        # another printer's.
        if subtask_id:
            from backend.app.services.print_log import open_run_on_printer

            run = await open_run_on_printer(db, printer_id, subtask_id=subtask_id)
            if run is not None and run.archive_id is not None:
                existing_archive = await db.scalar(
                    select(PrintArchive).where(PrintArchive.id == run.archive_id, PrintArchive.deleted_at.is_(None))
                )
                resumed_by_run = existing_archive is not None

        # Preferred match: subtask_id equality. MQTT reports the same subtask_id
        # across a backend restart for the same print, so this is the most
        # reliable way to reattach. Only a row still printing: a cancelled one
        # has been through completion (usage, history, notifications) already,
        # and reopening it would count the print twice.
        if subtask_id and existing_archive is None:
            by_id = await db.execute(
                select(PrintArchive)
                .where(PrintArchive.printer_id == printer_id)
                .where(PrintArchive.subtask_id == subtask_id)
                .where(PrintArchive.status == "printing")
                .order_by(PrintArchive.created_at.desc())
                .limit(1)
            )
            existing_archive = by_id.scalar_one_or_none()

        # Fallback match: name-based lookup. Kept as-is for prints whose
        # subtask_id is missing ("0" / local / non-cloud prints).
        if existing_archive is None:
            check_name = subtask_name or filename.split("/")[-1].replace(".gcode", "").replace(".3mf", "")
            archive_filenames = [f"{check_name}.3mf", f"{check_name}.gcode.3mf"]
            # A print started from the printer's screen names its file in full,
            # so the forms above double its extension. The file itself is the
            # one exact match, and nothing looser is added (#3009).
            if _subtask_is_the_file(subtask_name, filename):
                archive_filenames.append(subtask_name)
            existing = await db.execute(
                select(PrintArchive)
                .where(PrintArchive.printer_id == printer_id)
                .where(PrintArchive.status == "printing")
                .where(
                    or_(
                        PrintArchive.print_name == check_name,
                        PrintArchive.filename.in_(archive_filenames),
                    )
                )
                .order_by(PrintArchive.created_at.desc())
                .limit(1)
            )
            existing_archive = existing.scalar_one_or_none()

        if existing_archive:
            # subtask_id match → always resume, regardless of age. Same print,
            # just a backend restart.
            subtask_match = resumed_by_run or bool(subtask_id and existing_archive.subtask_id == subtask_id)

            if subtask_match:
                logger.info("Resuming archive %s on subtask_id match (%s)", existing_archive.id, subtask_id)
                _bind_active_print(printer_id, existing_archive.id, existing_archive.filename, filename, subtask_name)
                await _open_run_for(existing_archive.id, printer_id, subtask_id)
                _price_resumed_run(printer_id, existing_archive.id, data)
                _mark_owned_if_dispatched(existing_archive)
                if await _run_needs_energy_start(existing_archive, printer_id, db):
                    await _record_energy_start(existing_archive, printer_id, db, context="subtask-resume")
                if not notification_sent:
                    archive_data = {
                        "print_time_seconds": _run_print_time_seconds(existing_archive, printer_id),
                        "created_by_id": existing_archive.created_by_id,
                    }
                    await _send_print_start_notification(printer_id, data, archive_data, logger)
                # The same print: keep what the printer reports skipped (#3980).
                _load_objects_from_archive(existing_archive, printer_id, logger, keep_skipped=True)
                if existing_archive.file_path:
                    _load_pauses_from_resumed_archive(existing_archive, printer_id)
                return

            # Name-match only (no subtask_id to anchor on): decide resume vs.
            # stale from the printer's *current* progress, not wall-clock age.
            # A genuinely long print used to trip a blind 4h cutoff and have its
            # live archive cancelled + duplicated on every backend restart
            # (#1485). If the printer reports real progress, this name-matched
            # 'printing' archive IS that ongoing print — resume it whatever its
            # age. Only treat it as a stale leftover when the printer clearly
            # shows a different, freshly-started print: near-0% progress on an
            # archive far too old to still be at 0%. Unknown progress (printer
            # not connected) never cancels — resuming is the safe default.
            archive_age = datetime.now(timezone.utc) - existing_archive.created_at.replace(tzinfo=timezone.utc)
            live_status = printer_manager.get_status(printer_id)
            live_progress = getattr(live_status, "progress", None) if live_status else None
            looks_stale = (
                live_progress is not None and live_progress < 1.0 and archive_age.total_seconds() > 2 * 60 * 60
            )
            # Two subtask ids are two prints, however young the archive: one
            # whose completion was missed must not swallow the next print of
            # the same file. Except Bambuddy's own reprint, which reuses the
            # row and mints a fresh id (#1807): the id it last sent says so,
            # and after a restart, which forgets it, this printer's queue job
            # running the archive.
            if (
                not looks_stale
                and subtask_id
                and existing_archive.subtask_id
                and existing_archive.subtask_id != subtask_id
            ):
                _client = printer_manager.get_client(printer_id)
                _dispatched = str(getattr(_client, "last_dispatch_subtask_id", None) or "").strip()
                if _dispatched:
                    looks_stale = _dispatched != subtask_id
                else:
                    from backend.app.models.print_queue import PrintQueueItem as _PQI

                    queue_run = await db.scalar(
                        select(_PQI.id)
                        .where(_PQI.archive_id == existing_archive.id)
                        .where(_PQI.printer_id == printer_id)
                        .where(_PQI.status == "printing")
                        .limit(1)
                    )
                    looks_stale = queue_run is None
            if looks_stale:
                logger.warning(
                    "Found stale 'printing' archive %s (age: %s, printer progress %s%%, subtask %s, printer reports %s)"
                    " — marking cancelled and creating new archive",
                    existing_archive.id,
                    archive_age,
                    live_progress,
                    existing_archive.subtask_id,
                    subtask_id,
                )
                existing_archive.status = "cancelled"
                # Canonical key, not a sentence (issue #2974). "No status update
                # received" is what both stale paths actually observed; which of
                # the two it was is already carried by ``status`` -- cancelled
                # here, the reconciled outcome at the reconnect site -- so one
                # key loses no information and gives the Statistics breakdown a
                # single bucket instead of two untranslatable prose strings.
                existing_archive.failure_reason = "noStatusUpdate"
                # And its run, as before runs were opened at the start: a new
                # print starts on the printer, so whatever is open there ended
                # unseen. Left open, the next reconnect would close it again.
                from backend.app.services.print_log import discard_open_runs

                discarded = await discard_open_runs(db, printer_id)
                await db.commit()
                await _announce_discarded_runs(discarded, printer_id)
                # Its print keys go with it; the new archive registers its own.
                for _key in [k for k, v in _active_prints.items() if v == existing_archive.id and k[0] == printer_id]:
                    del _active_prints[_key]
                # Fall through to create new archive (don't return)
            else:
                logger.info(
                    f"Skipping duplicate - already have printing archive {existing_archive.id} for {check_name}"
                )
                # Track this as the active print
                _bind_active_print(printer_id, existing_archive.id, existing_archive.filename, filename, subtask_name)
                _mark_owned_if_dispatched(existing_archive)
                # Attach subtask_id retroactively so future restarts can resume.
                # Compare for inequality (not "is empty") to also pick up reprint
                # dispatches that mint a fresh id — see #1807 for the bogus
                # "Print Stopped" the strict-empty guard caused on reconnect.
                if subtask_id and existing_archive.subtask_id != subtask_id:
                    existing_archive.subtask_id = subtask_id
                    await db.commit()
                await _open_run_for(existing_archive.id, printer_id, subtask_id)
                _price_resumed_run(printer_id, existing_archive.id, data)
                # Also set up energy tracking if not already tracked (#941: persisted column)
                if await _run_needs_energy_start(existing_archive, printer_id, db):
                    await _record_energy_start(existing_archive, printer_id, db, context="existing-printing")
                # Send notification with archive data (existing archive)
                if not notification_sent:
                    archive_data = {
                        "print_time_seconds": _run_print_time_seconds(existing_archive, printer_id),
                        "created_by_id": existing_archive.created_by_id,
                    }
                    await _send_print_start_notification(printer_id, data, archive_data, logger)
                # Extract printable objects from the archived 3MF file
                _load_objects_from_archive(existing_archive, printer_id, logger)
                if existing_archive.file_path:
                    _load_pauses_from_resumed_archive(existing_archive, printer_id)
                return

        # Build list of possible 3MF filenames to try
        possible_names = []

        # Bambu printers typically store files as "Name.gcode.3mf"
        # The subtask_name is usually the best source for the filename
        if subtask_name:
            if _subtask_is_the_file(subtask_name, filename):
                # A print started from the printer's own screen reports the
                # file's full name, extension included. That is the file, so
                # no extension is appended to it (#3009).
                possible_names.append(subtask_name)
            else:
                # Try common Bambu naming patterns
                possible_names.append(f"{subtask_name}.gcode.3mf")
                possible_names.append(f"{subtask_name}.3mf")

        # Try original filename with .3mf extension
        if filename:
            # Extract just the filename part, not the full path
            fname = filename.split("/")[-1] if "/" in filename else filename
            if fname.endswith(".3mf"):
                possible_names.append(fname)
            elif fname.endswith(".gcode"):
                base = fname.rsplit(".", 1)[0]
                possible_names.append(f"{base}.gcode.3mf")
                possible_names.append(f"{base}.3mf")
            else:
                possible_names.append(f"{fname}.gcode.3mf")
                possible_names.append(f"{fname}.3mf")

        # A title with "&" can reach the report entity-encoded (#4024); the
        # file on the card carries the plain character.
        from backend.app.utils.filename import unescape_markup

        possible_names.extend(unescape_markup(name) for name in list(possible_names))

        # Also try with spaces converted to underscores (Bambu Studio may normalize filenames)
        space_variants = []
        for name in possible_names:
            if " " in name:
                space_variants.append(name.replace(" ", "_"))
        possible_names.extend(space_variants)

        # Remove duplicates while preserving order
        seen = set()
        possible_names = [x for x in possible_names if not (x in seen or seen.add(x))]

        logger.info("Trying filenames: %s", possible_names)

        # Release the pooled DB connection before the 3MF FTP download. Reaching
        # here means none of the expected-/existing-archive write branches ran
        # (they all return earlier) — only SELECTs have executed on this path, so
        # this commit persists nothing; it ends the read transaction so the
        # connection returns to the pool during the download. That download tries
        # up to five remote paths per candidate filename with retry/backoff and
        # can run for minutes under FTP contention; holding the session across it
        # pinned one pooled connection idle-in-transaction (issue #2572). No DB
        # work runs during the download — the new-archive writes below re-acquire
        # a fresh connection, and expire_on_commit=False keeps printer.* readable.
        await db.commit()

        # Try to find and download the 3MF file
        temp_path = None
        downloaded_filename = None

        # Cache check: cover endpoint may have already pulled this 3MF during
        # the print (frontend opens the card and shows the thumbnail) — reuse
        # that file instead of re-downloading 36MB over the same FTP link that
        # just served it (#972). The cache keys on a normalized filename so
        # variants like "X", "X.3mf", "X.gcode.3mf" all collapse to one entry.
        for try_filename in possible_names:
            if not try_filename.endswith(".3mf"):
                continue
            cached = get_cached_3mf(printer_id, try_filename)
            if cached:
                logger.info("Reusing cached 3MF from %s (avoided duplicate FTP)", cached)
                temp_path = cached
                downloaded_filename = try_filename
                break

        # Does this printer keep the sliced file somewhere FTPS can reach? On
        # H2-series and P2S the answer is routinely no — the file stays on
        # internal eMMC and port 990 only ever serves external storage — and
        # then the whole sweep below (six filenames x five directories x four
        # retries, then the directory walk) is ~110 connections that cannot
        # succeed. Skip it and say why (#2780).
        storage = print_file_reachable_over_ftp(printer_manager.get_status(printer_id))

        # Set when a lookup is abandoned because the printer's FTPS cool-off is
        # running rather than because the file is somewhere unreachable. The
        # distinction is the whole of #2957: one is permanent, the other clears
        # in minutes with the file still sitting on the printer.
        blocked_by_ftps_cooloff = False

        # Set when a probe reached the printer and still came back without the
        # file -- a timeout mid-transfer, a refused connection, anything that is
        # not a clean "not here". A 550 raises FileNotOnPrinterError and is
        # caught by name below, so a file that genuinely is not on the card
        # leaves this False and schedules nothing. Anything else means the
        # transfer, not the file, is what failed, and that does not last (#3063).
        ftp_transfer_failed = False
        # The narrower case of the above: the directory walk *listed* a file
        # for this print and could not fetch it, so the file is on the card
        # under a name that matches. The only failure that rules out an
        # earlier run's 3MF standing in for it (#3307).
        walk_transfer_failed = False
        # Paths the sweep reached and could not transfer -- a timeout, not a
        # 550. The directory walk lists the same folders and would download
        # the same file again: on a slow A1 that was a second 300 s on the
        # printer's one FTPS slot, at print start, for a file the recovery
        # retry fetches with a deadline twice as long (#3308).
        sweep_failed_paths: set[str] = set()

        # The print's name, for a fallback archive whose `subtask_name` the
        # plate guard below had to disown. Display only, and deliberately kept
        # apart from `subtask_name`: that variable is what every file lookup
        # here is built from, and once a name has been shown to fetch another
        # plate's 3MF it must not key `_active_prints` either, or the cover
        # endpoint hands the same contradicted file to
        # `_recover_fallback_archive` and fills the row in with it (#3126).
        display_name_after_plate_reject: str | None = None

        # Get FTP retry settings
        ftp_retry_enabled, ftp_retry_count, ftp_retry_delay, ftp_timeout = await get_ftp_retry_settings()

        # ...but "the printer put it on eMMC" is where it went, not whether we
        # can read it. An H2D with a card in mirrors the job to /cache and
        # serves it happily, and skipping on the URL alone cost that reporter
        # every archive for two days (#2856). So ask the printer instead of
        # guessing: the dispatch named the exact file, which is one connection
        # walking five paths rather than the sweep's ~110. Only when the probe
        # comes back empty does the verdict's reason stand.
        if not storage.reachable and not downloaded_filename and storage.probe_filename:
            if ftps_handshake_blocked(printer.ip_address):
                # Deliberately NOT recorded as a cool-off give-up. This branch
                # only runs on an unreachable verdict, and that verdict is the
                # honest, permanent reason the archive is empty — the probe was
                # a long shot on top of it. Blaming the cool-off here would
                # schedule a retry for a file sitting on internal eMMC, which is
                # the sweep #2780 removed (#2957).
                logger.debug(
                    "Not probing for %s on printer %s: its file service is not answering over TLS",
                    storage.probe_filename,
                    printer_id,
                )
            else:
                probe_path = app_settings.archive_dir / "temp" / storage.probe_filename
                probe_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    probe_hit = await download_file_try_paths_async(
                        printer.ip_address,
                        printer.access_code,
                        ftp_probe_paths(storage.probe_filename),
                        probe_path,
                        socket_timeout=ftp_timeout,
                        printer_model=printer.model,
                    )
                except Exception as e:
                    logger.debug("3MF probe for %s failed: %s", storage.probe_filename, e)
                    probe_hit = False
                if probe_hit:
                    downloaded_filename = storage.probe_filename
                    temp_path = probe_path
                    cache_3mf_download(printer_id, downloaded_filename, probe_path)
                    # Naming the path, not just the file: a printer that keeps
                    # uploads around for weeks can serve a same-named copy of an
                    # earlier slice, and without the directory in the log that
                    # mismatch is invisible rather than merely rare (#1820).
                    logger.info(
                        "Found %s at %s over FTPS for printer %s even though the printer reported %s",
                        downloaded_filename,
                        probe_hit,
                        printer_id,
                        storage.reason,
                    )

        if not storage.reachable and not downloaded_filename:
            # Same opening words whether or not a probe ran, because that is
            # the phrase support asks people to grep for — only the tail says
            # which of the two happened.
            logger.info(
                "Skipping the 3MF lookup for printer %s: %s — %s",
                printer_id,
                storage.reason,
                "no copy of it on external storage either"
                if storage.probe_filename
                else "the print file is not on storage Bambuddy can read over FTPS, so no path would find it",
            )

        for try_filename in possible_names if not downloaded_filename and storage.reachable else []:
            if not try_filename.endswith(".3mf"):
                continue

            # Root (/) is where BambuStudio/OrcaSlicer uploads land on A1/P1-series
            # printers, so try it first — deferring it to last cost #972's reporter
            # ~48 minutes of retries on /cache//model//data//data/Metadata before
            # landing on the path that actually had the file.
            remote_paths = [
                f"/{try_filename}",
                f"/cache/{try_filename}",
                f"/model/{try_filename}",
                f"/data/{try_filename}",
                f"/data/Metadata/{try_filename}",
            ]

            temp_path = app_settings.archive_dir / "temp" / try_filename
            temp_path.parent.mkdir(parents=True, exist_ok=True)

            for remote_path in remote_paths:
                if ftps_handshake_blocked(printer.ip_address):
                    # The printer's FTPS service is not completing a TLS
                    # handshake, so it has no path we could reach — walking the
                    # remaining candidates only re-runs the same failure
                    # (#2780). Fall through to the no-3MF archive now.
                    #
                    # Remember *why*, though. This is the one give-up that is
                    # temporary: the cool-off clears in minutes and the file was
                    # on the printer the whole time. The fallback archive is
                    # stamped with it so a retry can be scheduled, and so the
                    # Archives banner stops blaming storage (#2957).
                    blocked_by_ftps_cooloff = True
                    logger.warning(
                        "Giving up on the 3MF for printer %s: its file service is not answering over TLS",
                        printer_id,
                    )
                    break
                logger.debug("Trying FTP download: %s", remote_path)
                try:
                    if ftp_retry_enabled:
                        downloaded = await with_ftp_retry(
                            download_file_async,
                            printer.ip_address,
                            printer.access_code,
                            remote_path,
                            temp_path,
                            timeout=ftp_timeout,
                            socket_timeout=ftp_timeout,
                            printer_model=printer.model,
                            max_retries=ftp_retry_count,
                            retry_delay=ftp_retry_delay,
                            operation_name=f"Download 3MF from {remote_path}",
                            cooloff_ip=printer.ip_address,
                            non_retry_exceptions=(FileNotOnPrinterError,),
                        )
                    else:
                        downloaded = await download_file_async(
                            printer.ip_address,
                            printer.access_code,
                            remote_path,
                            temp_path,
                            timeout=ftp_timeout,
                            socket_timeout=ftp_timeout,
                            printer_model=printer.model,
                        )
                    if downloaded:
                        downloaded_filename = try_filename
                        logger.info("Downloaded: %s", remote_path)
                        # Populate shared cache so the cover endpoint (if it
                        # runs next) doesn't refetch the same 36MB over FTP.
                        cache_3mf_download(printer_id, try_filename, temp_path)
                        break
                    # with_ftp_retry returns None once it has spent its budget,
                    # and download_file_async returns False on a timeout, so an
                    # exhausted transfer arrives here rather than as an
                    # exception (#3063).
                    ftp_transfer_failed = True
                    sweep_failed_paths.add(remote_path)
                except FileNotOnPrinterError:
                    # 550 — file isn't at this path. Advance to next candidate
                    # without burning the retry budget.
                    logger.debug("3MF not at %s (550), trying next path", remote_path)
                except Exception as e:
                    ftp_transfer_failed = True
                    sweep_failed_paths.add(remote_path)
                    logger.debug("FTP download failed for %s: %s", remote_path, e)

            if downloaded_filename or ftps_handshake_blocked(printer.ip_address):
                break

        # If still not found, try listing directories to find matching file
        # Different printer models use different directory structures. Skipped
        # when the printer's FTPS handshake is failing — the directory walk is
        # five more connections that cannot get further than the download did.
        if (
            not downloaded_filename
            and storage.reachable
            and (filename or subtask_name)
            and not ftps_handshake_blocked(printer.ip_address)
        ):
            search_term = (subtask_name or filename).lower().replace(".gcode", "").replace(".3mf", "")
            logger.info("Direct FTP download failed, searching directories for '%s'", search_term)
            search_dirs = ["/cache", "/model", "/data", "/data/Metadata", "/"]
            # Every folder is listed before one file is picked, so a file named
            # for the print in a later folder wins over one that merely
            # contains the name in an earlier folder.
            listed_paths: list[str] = []
            for search_dir in search_dirs:
                try:
                    dir_files = await list_files_async(
                        printer.ip_address, printer.access_code, search_dir, printer_model=printer.model
                    )
                except Exception as e:
                    logger.debug("Failed to list %s: %s", search_dir, e)
                    continue
                threemf_files = [f.get("name") for f in dir_files if f.get("name", "").endswith(".3mf")]
                if threemf_files:
                    logger.info(
                        f"Found {len(threemf_files)} 3MF files in {search_dir}: {threemf_files[:5]}{'...' if len(threemf_files) > 5 else ''}"
                    )
                listed_paths += [
                    posixpath.join(search_dir, f.get("name", "")) for f in dir_files if not f.get("is_directory")
                ]
            for remote_full_path in _3mf_files_for_print(listed_paths, search_term):
                if remote_full_path in sweep_failed_paths:
                    # Listed for this print, and its transfer already failed:
                    # the same as a failed walk download, without spending a
                    # second deadline on it. Skipping it cannot hand the walk a
                    # look-alike: while a file of the print's own name is
                    # listed, files that merely contain the name are not.
                    logger.info(
                        "Not downloading %s again: its transfer already failed; the recovery retry will fetch it",
                        remote_full_path,
                    )
                    walk_transfer_failed = True
                    continue
                fname = posixpath.basename(remote_full_path)
                logger.info("Found matching file: %s", remote_full_path)
                temp_path = app_settings.archive_dir / "temp" / fname
                temp_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if ftp_retry_enabled:
                        downloaded = await with_ftp_retry(
                            download_file_async,
                            printer.ip_address,
                            printer.access_code,
                            remote_full_path,
                            temp_path,
                            timeout=ftp_timeout,
                            socket_timeout=ftp_timeout,
                            printer_model=printer.model,
                            max_retries=ftp_retry_count,
                            retry_delay=ftp_retry_delay,
                            operation_name=f"Download 3MF from {remote_full_path}",
                            cooloff_ip=printer.ip_address,
                        )
                    else:
                        downloaded = await download_file_async(
                            printer.ip_address,
                            printer.access_code,
                            remote_full_path,
                            temp_path,
                            timeout=ftp_timeout,
                            socket_timeout=ftp_timeout,
                            printer_model=printer.model,
                        )
                except Exception as e:
                    logger.debug("Failed to download %s: %s", remote_full_path, e)
                    continue
                if downloaded:
                    downloaded_filename = fname
                    logger.info("Found and downloaded: %s", remote_full_path)
                    cache_3mf_download(printer_id, fname, temp_path)
                    break
                # The listing named the file, so it is on the card;
                # only the transfer failed (#3063).
                ftp_transfer_failed = True
                walk_transfer_failed = True

        # A "Print again" on the printer's screen names no file Bambuddy can
        # find: only its history copy under a generic name, and the 3MF's
        # internal title (#3307). When an earlier run of the same job was
        # archived, its 3MF is the one being printed again. Not when the
        # directory walk listed a file for this print and only its transfer
        # failed: that file is on the card, and the retry fetches it. A
        # cool-off or a failed sweep path is no such evidence -- the retry
        # tries the same names, which this print's file never had.
        reused_3mf_from: int | None = None
        if not downloaded_filename and not walk_transfer_failed:
            reported_layers = raw_mqtt.get("total_layer_num")
            earlier = await _archived_3mf_for_repeat(
                db,
                printer_id,
                subtask_name,
                filename,
                reported_layers if isinstance(reported_layers, int) and reported_layers > 0 else None,
            )
            if earlier is not None:
                reuse_name = Path(earlier.filename or "").name or f"archive_{earlier.id}.3mf"
                # Per printer: two printers reprinting the same job at once
                # must not write one temp file (archive_print names the
                # archive after original_filename, not this path).
                reuse_path = app_settings.archive_dir / "temp" / f"reprint_{printer_id}_{reuse_name}"
                try:
                    reuse_path.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.to_thread(shutil.copyfile, app_settings.base_dir / earlier.file_path, reuse_path)
                except OSError as e:
                    # A copy that fails leaves the print the fallback archive
                    # it would have had, not no archive at all.
                    logger.warning("Could not copy the 3MF of archive %s for printer %s: %s", earlier.id, printer_id, e)
                else:
                    temp_path = reuse_path
                    downloaded_filename = reuse_name
                    reused_3mf_from = earlier.id
                    cache_3mf_download(printer_id, reuse_name, temp_path)
                    logger.info(
                        "No 3MF on printer %s for %s (%s); using the 3MF of archive %s, an earlier run of the same job",
                        printer_id,
                        subtask_name,
                        filename,
                        earlier.id,
                    )

        # Validate the downloaded 3MF actually matches the plate that's running
        # (#1204): subtask_name lags across consecutive plates of the same model,
        # so the first FTP candidate (built from subtask_name) can land on the
        # previous plate's still-resident upload. Cross-check the slice_info
        # plate index against the plate parsed from gcode_file (always fresh —
        # it's the field whose change triggered this callback).
        if downloaded_filename and temp_path:
            expected_plate = parse_plate_id(filename)
            actual_plate = peek_plate_index_in_3mf(temp_path) if expected_plate is not None else None
            if expected_plate is not None and actual_plate is not None and actual_plate != expected_plate:
                logger.warning(
                    "[CALLBACK] 3MF plate mismatch: downloaded %s reports plate %s but printer is "
                    "running plate %s — subtask_name=%r appears stale, retrying with corrected name",
                    downloaded_filename,
                    actual_plate,
                    expected_plate,
                    subtask_name,
                )
                corrected_subtask = swap_plate_suffix(subtask_name, expected_plate)
                retry_succeeded = False
                if corrected_subtask and corrected_subtask != subtask_name:
                    for try_filename in (f"{corrected_subtask}.gcode.3mf", f"{corrected_subtask}.3mf"):
                        retry_temp_path = app_settings.archive_dir / "temp" / try_filename
                        retry_temp_path.parent.mkdir(parents=True, exist_ok=True)
                        for remote_path in (
                            f"/{try_filename}",
                            f"/cache/{try_filename}",
                            f"/model/{try_filename}",
                            f"/data/{try_filename}",
                            f"/data/Metadata/{try_filename}",
                        ):
                            try:
                                if ftp_retry_enabled:
                                    downloaded = await with_ftp_retry(
                                        download_file_async,
                                        printer.ip_address,
                                        printer.access_code,
                                        remote_path,
                                        retry_temp_path,
                                        timeout=ftp_timeout,
                                        socket_timeout=ftp_timeout,
                                        printer_model=printer.model,
                                        max_retries=ftp_retry_count,
                                        retry_delay=ftp_retry_delay,
                                        operation_name=f"Re-download 3MF from {remote_path}",
                                        cooloff_ip=printer.ip_address,
                                        non_retry_exceptions=(FileNotOnPrinterError,),
                                    )
                                else:
                                    downloaded = await download_file_async(
                                        printer.ip_address,
                                        printer.access_code,
                                        remote_path,
                                        retry_temp_path,
                                        timeout=ftp_timeout,
                                        socket_timeout=ftp_timeout,
                                        printer_model=printer.model,
                                    )
                                if downloaded and peek_plate_index_in_3mf(retry_temp_path) == expected_plate:
                                    logger.info(
                                        "[CALLBACK] Re-download succeeded with corrected name %s "
                                        "(plate %s) — replacing wrong file",
                                        try_filename,
                                        expected_plate,
                                    )
                                    try:
                                        temp_path.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                    temp_path = retry_temp_path
                                    downloaded_filename = try_filename
                                    subtask_name = corrected_subtask
                                    cache_3mf_download(printer_id, try_filename, temp_path)
                                    retry_succeeded = True
                                    break
                                elif downloaded:
                                    # Wrong plate again — discard and keep trying
                                    try:
                                        retry_temp_path.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                            except FileNotOnPrinterError:
                                continue
                            except Exception as e:
                                logger.debug("Re-download failed for %s: %s", remote_path, e)
                        if retry_succeeded:
                            break
                # If the retry didn't find a matching file, drop the wrong 3MF
                # so the no-3MF fallback below creates an archive whose name
                # at least reflects the right plate.
                if not retry_succeeded:
                    logger.warning(
                        "[CALLBACK] Could not re-download correct plate %s — falling back to no-3MF archive",
                        expected_plate,
                    )
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    temp_path = None
                    downloaded_filename = None
                    # Whatever the sweep's transport did earlier, it is not why
                    # this archive ends up empty: a 3MF downloaded fine, it was
                    # just the wrong plate. Retrying would re-fetch that same
                    # contradicted file under the same stale names and hand it
                    # to _recover_fallback_archive, which checks that a
                    # candidate is a readable 3MF but not which plate it is --
                    # so the row would be filled in with another plate's
                    # filament and cost, the exact swap #2957 removed (#3063).
                    ftp_transfer_failed = False
                    # Disown the name for *lookups*: it has just been shown to
                    # fetch another plate's 3MF, and it keys `_active_prints`
                    # below, where the cover endpoint's own download of that
                    # same name would find this archive and fill it in with the
                    # file we are discarding here.
                    #
                    # Keep it for the *title*, which is a separate question.
                    # ``swap_plate_suffix`` returns None both for a name that
                    # carries no "- Plate N" / "_plate_N" suffix and for no
                    # name at all, and those are not the same situation: a name
                    # without a suffix holds no stale plate number to be wrong
                    # about. Blanking both uses at once dropped the project
                    # name too, and the row fell through to the gcode_file path
                    # titled "plate_1" though the real name was in hand.
                    # #1204's own premise is consecutive plates *of the same
                    # model*, so the project part is right either way (#3126).
                    display_name_after_plate_reject = corrected_subtask or subtask_name or None
                    subtask_name = corrected_subtask or ""

        # Deleted while the 3MF was being fetched (that can take minutes): no
        # archive, timelapse or tracking for a printer that will never report
        # the print's end. forget_printer again: the download registered its
        # 3MF cache entry after the delete cleared the id. (A delete committing
        # while the archive is written is caught after its commit.)
        if await _printer_gone(db, printer_id):
            logger.info("Printer %s was deleted during the print-start download; not archiving", printer_id)
            await forget_printer(printer_id)
            return

        if not downloaded_filename or not temp_path:
            logger.warning("Could not find 3MF file for print: %s", filename or subtask_name)
            # Create a fallback archive without 3MF data so the print is still tracked
            # This commonly happens with P1S/A1 printers where FTP has file size limitations
            try:
                from backend.app.models.archive import PrintArchive

                # Why the card is empty. The two temporary causes outrank the
                # storage verdict because they say the sweep never got a fair
                # answer: a cool-off skipped it at the transport, and a failed
                # transfer reached the printer but never finished. Either way
                # the file is still on the card, so reporting where the printer
                # files its jobs would describe a setting that is not the
                # problem (#2957, #3063).
                if blocked_by_ftps_cooloff:
                    no_3mf_reason = REASON_FTPS_COOLOFF
                elif storage.reachable and ftp_transfer_failed:
                    no_3mf_reason = REASON_FTP_TRANSFER_FAILED
                else:
                    no_3mf_reason = storage.reason

                # Derive print name from subtask_name or filename. The
                # plate guard's disowned name comes second: it is a real name
                # for a real print, and only the gcode_file path is left
                # otherwise -- which titles the row "plate_1" (#3126).
                print_name = subtask_name or display_name_after_plate_reject or filename
                if print_name:
                    # Clean up the name (remove extensions, path parts)
                    print_name = print_name.split("/")[-1]
                    print_name = print_name.replace(".gcode.3mf", "").replace(".gcode", "").replace(".3mf", "")
                    # Reported entity-encoded for a title with "&" (#4024).
                    from backend.app.utils.filename import unescape_markup

                    print_name = unescape_markup(print_name)
                else:
                    print_name = "Unknown Print"

                # Recover estimated print time from MQTT (best-effort for notifications)
                fallback_print_time = None
                mqtt_remaining = data.get("remaining_time")
                if mqtt_remaining and isinstance(mqtt_remaining, (int, float)) and mqtt_remaining > 0:
                    fallback_print_time = int(mqtt_remaining)
                if fallback_print_time is None:
                    mc_remaining = (data.get("raw_data") or {}).get("mc_remaining_time")
                    if mc_remaining and isinstance(mc_remaining, (int, float)) and mc_remaining > 0:
                        fallback_print_time = int(mc_remaining * 60)

                # Best-effort filament metadata from MQTT — see
                # _extract_filament_data_from_mqtt. Without this the fallback
                # archive's filament fields stayed NULL even though the AMS
                # state at print start was sitting right there in `data`.
                # The slicer's ams_mapping (when present) narrows the result
                # to slots actually used by the print (#1533).
                mqtt_filament_meta = _extract_filament_data_from_mqtt(
                    data, _get_start_ams_mapping(data, printer_id, None)
                )

                # Create minimal archive entry
                fallback_archive = PrintArchive(
                    printer_id=printer_id,
                    filename=filename or f"{print_name}.3mf",
                    file_path="",  # Empty - no 3MF file available
                    file_size=0,
                    print_name=print_name,
                    print_time_seconds=fallback_print_time,
                    status="printing",
                    started_at=detected_at,
                    subtask_id=subtask_id,
                    confirm_requested=await _ask_outcome_for_external_print(db, printer_id, subtask_name),
                    filament_type=mqtt_filament_meta.get("filament_type"),
                    filament_color=mqtt_filament_meta.get("filament_color"),
                    extra_data={
                        "no_3mf_available": True,
                        # Why the card is empty, when we know -- see above. The
                        # banner reads this to stop telling H2/P2 owners to
                        # switch on a setting that is already on and would not
                        # have helped (#2780).
                        "no_3mf_reason": no_3mf_reason,
                        "original_subtask": subtask_name or display_name_after_plate_reject or "",
                        "_print_data": data,
                    },
                )

                db.add(fallback_archive)
                try:
                    await db.commit()
                except IntegrityError:
                    # Not "Failed to create fallback archive" below, and no
                    # start notification for a printer that is gone.
                    if await _refused_for_deleted_printer(db, printer_id, "its fallback archive was written"):
                        return
                    raise
                await db.refresh(fallback_archive)

                logger.info("Created fallback archive %s for %s (no 3MF available)", fallback_archive.id, print_name)

                if await _drop_archive_of_deleted_printer(db, printer_id, fallback_archive.id):
                    return

                _maybe_start_layer_timelapse(printer, printer_id, fallback_archive.id)

                # Track as active print
                _bind_active_print(printer_id, fallback_archive.id, fallback_archive.filename, filename, subtask_name)
                await _open_run_for(fallback_archive.id, printer_id, subtask_id)

                # Record starting energy if smart plug available (#941: persisted column)
                await _record_energy_start(fallback_archive, printer_id, db, context="fallback")

                # Send WebSocket notification
                await ws_manager.send_archive_created(
                    {
                        "id": fallback_archive.id,
                        "printer_id": fallback_archive.printer_id,
                        "filename": fallback_archive.filename,
                        "print_name": fallback_archive.print_name,
                        "status": fallback_archive.status,
                    }
                )

                # MQTT relay - publish archive created
                try:
                    await mqtt_relay.on_archive_created(
                        archive_id=fallback_archive.id,
                        print_name=fallback_archive.print_name,
                        printer_name=printer.name,
                        status=fallback_archive.status,
                    )
                except Exception:
                    pass  # Don't fail if MQTT fails

                # Store Spoolman tracking data (may not work for fallback since no 3MF)
                try:
                    await _store_spoolman_print_data(
                        printer_id,
                        fallback_archive.id,
                        fallback_archive.file_path,
                        db,
                        printer_manager,
                        ams_mapping=_get_start_ams_mapping(data, printer_id, fallback_archive.id),
                        plate_id=_get_start_plate_id(printer_id, fallback_archive.id),
                    )
                except Exception as e:
                    logger.debug("[SPOOLMAN] Could not store tracking for fallback archive: %s", e)

                # Both temporary give-ups are worth coming back for, and for
                # the same reason: the file is on the printer and the last look
                # failed at the transport rather than finding nothing. One waits
                # out the handshake block (#2957), the other waits for the
                # printer to stop being busy (#3063). Deliberately not scheduled
                # for a storage verdict: a file on internal eMMC will not appear
                # at any FTPS path however long we wait, and retrying it is
                # exactly the sweep #2780 removed.
                if no_3mf_reason in (REASON_FTPS_COOLOFF, REASON_FTP_TRANSFER_FAILED) and possible_names:
                    # `possible_names`, not the raw MQTT strings: it is the exact
                    # list this flow just tried, already stripped of any path
                    # (`filename` arrives as "/data/Metadata/plate_1.gcode" on
                    # some firmware) and deduped.
                    _schedule_fallback_3mf_retry(
                        printer_id=printer_id,
                        archive_id=fallback_archive.id,
                        filenames=list(possible_names),
                        reason=no_3mf_reason,
                    )

                # Send notification without archive data (file not found)
                if not notification_sent:
                    await _send_print_start_notification(printer_id, data, logger=logger)

                # The same baseline the other two on_print_start branches take
                # (#2704), and last for the same reason they are: it lists the
                # printer's timelapse directory, so a slow card must not delay
                # the _active_prints registration, the energy reading, the
                # archive-created event or the start notification above it.
                #
                # This branch never took one, so every no-3MF archive reached
                # completion with no baseline in memory and none on the row, and
                # the completion scan fell into its "snapshot now" fallback --
                # which runs after the printer has written the video, so the new
                # file landed inside the baseline and no diff ever matched
                # (#2957 follow-up).
                #
                # Skipped when the FTPS cool-off is what produced this fallback:
                # the listing needs the same connection that just failed, so it
                # could only record that the card was unreadable. The scan
                # handles that case by refusing to choose between candidates.
                if not blocked_by_ftps_cooloff:
                    await _capture_timelapse_baseline_at_start(
                        printer, printer_id, logger, archive_id=fallback_archive.id
                    )
                await _forget_if_printer_gone(printer_id)
                return
            except Exception as e:
                logger.error("Failed to create fallback archive: %s", e)
                # Send notification without archive data (file not found)
                if not notification_sent:
                    await _send_print_start_notification(printer_id, data, logger=logger)
                return

        # The archive of the same slice sent before, which this print adds a
        # run to instead of a new archive (#1634). Held until its run is open.
        joined_archive_id: int | None = None
        try:
            # Archive the file with status "printing"
            service = ArchiveService(db)
            start_print_data = {
                **data,
                "status": "printing",
                # Where the 3MF came from when the printer had none to
                # give (#3307), for whoever reads this archive later.
                **({"_3mf_from_archive": reused_3mf_from} if reused_3mf_from is not None else {}),
            }
            # The reused copy's temp name carries the printer id; a
            # download's is the file's own name, as before.
            start_filename = downloaded_filename if reused_3mf_from is not None else None
            try:
                claimed = await _claim_slicer_resend_archive(db, printer_id, temp_path)
                if claimed is not None:
                    joined, file_in_use = claimed
                    joined_archive_id = joined.id
                    archive = await _start_slicer_resend_run(
                        db,
                        joined,
                        printer_id,
                        source=temp_path,
                        print_data=start_print_data,
                        subtask_id=subtask_id,
                        started_at=detected_at,
                        original_filename=start_filename,
                        logger=logger,
                        file_in_use=file_in_use,
                    )
                    if archive is None:
                        return
                else:
                    archive = await service.archive_print(
                        printer_id=printer_id,
                        source_file=temp_path,
                        print_data=start_print_data,
                        subtask_id=subtask_id,
                        started_at=detected_at,
                        original_filename=start_filename,
                    )
            except IntegrityError:
                # archive_print removed the folder it had copied the 3MF into.
                if await _refused_for_deleted_printer(db, printer_id, "its archive was written"):
                    return
                raise

            if archive:
                # Ask-for-outcome for a print Bambuddy did not dispatch (#1898).
                # Set on the row rather than passed to archive_print, which also
                # serves the queue dispatcher — there the queue item decides.
                # Guarded because this branch has no ``except``: an unhandled
                # write error would take the _active_prints registration, the
                # start notification, the energy reading and the timelapse
                # baseline below it with it, and a missing prompt is by far the
                # cheaper failure.
                archive_id = archive.id
                try:
                    if await _ask_outcome_for_external_print(db, printer_id, subtask_name):
                        archive.confirm_requested = True
                        await db.commit()
                except Exception as e:
                    logger.warning("Could not flag archive %s for the outcome prompt: %s", archive_id, e)
                    # The rollback expires every loaded object, and on an async
                    # session reading one afterwards raises instead of
                    # reloading, so the two this branch goes on to use are
                    # fetched again. The archive itself was committed by
                    # archive_print; only the flag is lost.
                    try:
                        await db.rollback()
                        archive = await db.get(PrintArchive, archive_id)
                        printer = await db.get(Printer, printer_id)
                    except Exception as reload_error:
                        logger.warning(
                            "Could not reload archive %s after the failed flag write: %s", archive_id, reload_error
                        )
                    if archive is None:
                        # Deleted meanwhile: nothing to register the print for.
                        return

                # Not a joined archive: it is not this print's to remove, and
                # its adoption already checked the printer.
                if joined_archive_id is None and await _drop_archive_of_deleted_printer(db, printer_id, archive_id):
                    return

                # Track this active print (use both original filename and downloaded filename)
                _bind_active_print(printer_id, archive_id, downloaded_filename, filename, subtask_name)
                await _open_run_for(archive_id, printer_id, subtask_id)

                if joined_archive_id is not None:
                    logger.info(
                        "Added the print of %s to archive %s: the same G-code was sent again",
                        downloaded_filename,
                        archive_id,
                    )
                else:
                    logger.info("Created archive %s for %s", archive.id, downloaded_filename)

                _maybe_start_layer_timelapse(printer, printer_id, archive.id)

                # Record starting energy from smart plug if available (#941: persisted column)
                await _record_energy_start(archive, printer_id, db, context="auto-archive")

                archive_event = {
                    "id": archive.id,
                    "printer_id": archive.printer_id,
                    "filename": archive.filename,
                    "print_name": archive.print_name,
                    "status": archive.status,
                }
                if joined_archive_id is not None:
                    await ws_manager.send_archive_updated(archive_event)
                else:
                    await ws_manager.send_archive_created(archive_event)

                    # MQTT relay - publish archive created
                    try:
                        await mqtt_relay.on_archive_created(
                            archive_id=archive.id,
                            print_name=archive.print_name or "",
                            printer_name=printer.name if printer else "",
                            status=archive.status,
                        )
                    except Exception:
                        pass  # Don't fail if MQTT fails

                # Send notification with archive data (new archive created)
                if not notification_sent:
                    archive_data = {
                        "print_time_seconds": _run_print_time_seconds(archive, printer_id),
                        "created_by_id": archive.created_by_id,
                    }
                    await _send_print_start_notification(printer_id, data, archive_data, logger)

                # Extract printable objects for skip object functionality
                try:
                    from backend.app.services.archive import extract_printable_objects_from_3mf

                    client = printer_manager.get_client(printer_id)
                    if client:
                        with open(temp_path, "rb") as f:
                            threemf_data = f.read()
                        # Extract with positions for UI overlay, scoped to the
                        # plate that is printing — an all-plates 3MF carries
                        # every plate's objects (#2522).
                        printable_objects, bbox_all = extract_printable_objects_from_3mf(
                            threemf_data,
                            plate_number=resolve_plate_id(client.state),
                            include_positions=True,
                        )
                        if printable_objects:
                            # Store objects in printer state
                            client.state.printable_objects = printable_objects
                            client.state.printable_objects_bbox_all = bbox_all
                            client.state.skipped_objects = []  # Reset skipped objects for new print
                            logger.info(
                                "Loaded %s printable objects for printer %s", len(printable_objects), printer_id
                            )
                except Exception as e:
                    logger.debug("Failed to extract printable objects: %s", e)

                # From the archived copy: the downloaded one may be removed
                # below while the pauses are still being read.
                if archive is not None and archive.file_path:
                    _load_pauses_from_3mf(app_settings.base_dir / archive.file_path, printer_id)

                # Store Spoolman tracking data for per-filament usage reporting
                try:
                    await _store_spoolman_print_data(
                        printer_id,
                        archive.id,
                        archive.file_path,
                        db,
                        printer_manager,
                        ams_mapping=_get_start_ams_mapping(data, printer_id, archive_id),
                        plate_id=_get_start_plate_id(printer_id, archive_id),
                    )
                except Exception as e:
                    logger.warning("[SPOOLMAN] Failed to store tracking data: %s", e)

                # Price the print from its spools now rather than only at completion (#3261)
                _schedule_archive_cost_estimate(
                    printer_id,
                    archive.id,
                    printer_manager,
                    ams_mapping=_get_start_ams_mapping(data, printer_id, archive_id),
                    plate_id=_get_start_plate_id(printer_id, archive_id),
                    session_factory=async_session,
                )

                # Capture timelapse file baseline for snapshot-diff on completion
                await _capture_timelapse_baseline_at_start(printer, printer_id, logger, archive_id=archive.id)
                await _forget_if_printer_gone(printer_id)
        finally:
            if joined_archive_id is not None:
                from backend.app.services import archive_work

                archive_work.release(joined_archive_id)
            # Keep temp_path around until print completes so the cover endpoint
            # can reuse it (#972). Cache eviction in on_print_complete deletes
            # the file. If the cache entry was evicted early (file vanished),
            # clean up any stragglers here to avoid leaking disk on retries.
            cached_now = get_cached_3mf(printer_id, downloaded_filename) if downloaded_filename else None
            if temp_path and temp_path.exists() and cached_now != temp_path:
                temp_path.unlink()


_TIMELAPSE_VIDEO_EXTENSIONS = (".mp4", ".avi")
_TIMELAPSE_DIRECTORIES = ("/timelapse", "/timelapse/video", "/record", "/recording")

# Timelapse directories a printer answered 550 for, by printer id (#4008). An
# X2D has only /timelapse, and asking for the other three every 30 s of a
# 15-minute scan was most of the traffic its file service hung in. Kept until
# Bambuddy restarts or the card is taken out, when a new card may have them.
_missing_timelapse_dirs: dict[int, set[str]] = {}

# One timelapse listing at a time per printer (#4008): the completion scan of
# the last print and the baseline of the next one walked the same card side by
# side, in the burst of sessions a print start already brings.
_timelapse_listing_locks: dict[int, asyncio.Lock] = {}


async def _list_timelapse_directories(printer) -> list[tuple[str, FileListResult]]:
    """Each timelapse directory of *printer*'s card not known to be missing,
    listed over one connection, in ``_TIMELAPSE_DIRECTORIES`` order. Answers
    nothing while the file service cools off, or when every directory is
    known missing."""
    from backend.app.services.bambu_ftp import ftps_background_blocked, list_directories_result_async

    printer_id = getattr(printer, "id", None)
    ip_address = getattr(printer, "ip_address", None) or ""
    missing = _missing_timelapse_dirs.setdefault(printer_id, set()) if printer_id is not None else set()
    paths = [path for path in _TIMELAPSE_DIRECTORIES if path not in missing]
    if not paths:
        return []
    lock = _timelapse_listing_locks.setdefault(printer_id, asyncio.Lock()) if printer_id is not None else None
    async with lock if lock is not None else contextlib.nullcontext():
        # Checked inside the lock: the listing that held it may have tripped it.
        if ftps_background_blocked(ip_address):
            return [(path, FileListResult(files=[], available=False)) for path in paths]
        results = await list_directories_result_async(
            ip_address, printer.access_code, paths, printer_model=printer.model
        )
    for path, listing in results.items():
        if listing.missing:
            missing.add(path)
    return [(path, results[path]) for path in paths]


def _forget_missing_timelapse_dirs(printer_id: int | None) -> None:
    """The card is out: the next one may have the directories this one lacked."""
    if printer_id is not None:
        _missing_timelapse_dirs.pop(printer_id, None)


# A baseline that could not be read at print start is read again on this
# schedule while the print runs (#3412). The printer writes the video only once
# the print has ended, so a reading taken mid-print is as good as one taken at
# the start. The interval is shorter than the FTPS cool-offs (300 s), which are
# what usually makes the card unreadable, so the first reading after one ends
# is not long behind; while a cool-off runs a round costs nothing, as no
# connection is opened. The cap bounds a print that never reports an end.
#
# A round that could not read the card doubles the wait before the next, up to
# the ceiling, and after that many failed rounds in a row the re-read gives up
# and leaves the baseline unread for the completion scan to handle (#3474). Each
# connection to a hung file service can leave a session behind on the printer.
_TIMELAPSE_BASELINE_REREAD_INTERVAL_SECONDS = 120.0
_TIMELAPSE_BASELINE_REREAD_MAX_INTERVAL_SECONDS = 1800.0
_TIMELAPSE_BASELINE_REREAD_MAX_FAILED_ROUNDS = 5
_TIMELAPSE_BASELINE_REREAD_MAX_ATTEMPTS = 720

# Poll schedule for the post-print timelapse scan (#2704). Module-level so
# tests can shrink them without waiting out real delays.
#
# This replaced a fixed [5, 10, 20, 30] retry ladder, i.e. roughly 65 s of
# looking. Across 247 support bundles the attempt that found the video was #1
# 272 times, then 17 / 13 / 13 — a flat tail against the cutoff rather than a
# decaying one, which is the signature of a budget that expires while files are
# still arriving. 457 scans were scheduled and only 262 ever attached. Big
# prints make big videos and the printer writes them after the print ends, so
# the poll now runs for minutes and costs one FTP LIST per round.
_TIMELAPSE_SCAN_FIRST_DELAY_SECONDS: float = 5.0
_TIMELAPSE_SCAN_POLL_INTERVAL_SECONDS: float = 30.0
_TIMELAPSE_SCAN_TIMEOUT_SECONDS: float = 900.0


def _timelapse_scan_max_attempts() -> int:
    """Round cap for the poll, derived from the wall-clock budget.

    The deadline alone is not a sufficient bound: it assumes each round really
    waits, which stops being true the moment ``asyncio.sleep`` is patched out,
    and an FTP list that fails immediately would otherwise spin against the
    printer at full speed for the whole window. Whichever bound is reached
    first ends the poll.
    """
    if _TIMELAPSE_SCAN_POLL_INTERVAL_SECONDS <= 0:
        # A zero interval makes the wall-clock budget meaningless; fall back to
        # the round count the production interval would have given.
        return 32
    return max(1, int(_TIMELAPSE_SCAN_TIMEOUT_SECONDS // _TIMELAPSE_SCAN_POLL_INTERVAL_SECONDS) + 1)


async def _read_timelapse_baseline(printer) -> tuple[set[str], bool]:
    """The video names on *printer*'s card, and whether the card was read.
    See :func:`_read_timelapse_card`."""
    sizes, read = await _read_timelapse_card(printer)
    return set(sizes), read


async def _read_timelapse_card(printer) -> tuple[dict[str, int], bool]:
    """Each video on *printer*'s card with its size, and whether the card was read.

    ``_list_timelapse_videos`` answers ``[]`` when its connect fails rather
    than raising, so a card behind the FTPS handshake cool-off, or one whose
    listing timed out, is indistinguishable from one holding no videos.
    Everywhere that only wants to know "is there a video yet" the difference
    does not matter -- both mean "not yet, retry".

    It matters where an empty listing is recorded as a *baseline*. Recording
    "the card held nothing" for a card that was never read means every video on
    it counts as new, and the completion scan then attaches a stale video to
    this print and deletes it from the printer (#2957 follow-up, #3412). So an
    card counts as read only when every directory walked answered, with a
    listing or with "no such directory". One that failed may be the one
    holding the videos.

    One walk over one connection (#4008), skipping the directories the card
    is known to lack. It once listed the card twice (#3474), and then once per
    directory, which on an X2D was three sessions a round for directories it
    has not got. A directory that fails does not end the walk: a later one
    holding videos still answers the question.
    """
    from backend.app.services.bambu_ftp import ftps_background_blocked

    ip_address = getattr(printer, "ip_address", None)
    printer_id = getattr(printer, "id", None)
    if not ip_address:
        return {}, True
    # No card in the slot: nothing to read, and nothing a video could land on.
    if printer_id is not None and not external_storage_present(printer_manager.get_status(printer_id)):
        _forget_missing_timelapse_dirs(printer_id)
        return {}, True
    if ftps_background_blocked(ip_address):
        return {}, False

    read = True
    for _path, listing in await _list_timelapse_directories(printer):
        if not (listing.available or listing.missing):
            read = False
            continue
        videos = [
            f
            for f in listing.files
            if not f.get("is_directory") and f.get("name", "").lower().endswith(_TIMELAPSE_VIDEO_EXTENSIONS)
        ]
        if videos:
            return video_sizes(videos), True
    return {}, read


async def _list_timelapse_videos(printer) -> tuple[list[dict], str | None]:
    """List video files from printer's timelapse directory.

    Finds MP4 (X1/A1 series) and AVI (P1 series) timelapse files.
    Returns (video_files, found_path) where video_files is a list of file dicts
    and found_path is the directory where they were found, or ([], None).

    An empty return does not distinguish "no videos" from "could not read the
    card" — see :func:`_read_timelapse_baseline`, which the two baseline
    callers use instead.
    """
    from backend.app.services.bambu_ftp import ftps_background_blocked

    logger = logging.getLogger(__name__)

    # No card in the slot means no /timelapse to walk — connections that can
    # only fail, on a path whose failures are swallowed and so would go on
    # costing time silently forever (#2780).
    #
    # ``getattr`` rather than ``printer.id``: a caller that passed something
    # unexpected gets an empty listing rather than an exception.
    printer_id = getattr(printer, "id", None)
    if printer_id is not None and not external_storage_present(printer_manager.get_status(printer_id)):
        logger.debug("[TIMELAPSE] Skipping the scan for printer %s: it reports no external storage", printer_id)
        _forget_missing_timelapse_dirs(printer_id)
        return [], None
    if ftps_background_blocked(getattr(printer, "ip_address", None) or ""):
        # The printer's file service is refusing or hung: a listing is another
        # connection it may keep a session for (#3474).
        logger.debug("[TIMELAPSE] Skipping the scan for printer %s: its file service is cooling off", printer_id)
        return [], None

    try:
        listings = await _list_timelapse_directories(printer)
    except Exception as e:
        logger.debug("[TIMELAPSE] Listing failed: %s", e)
        return [], None
    for timelapse_path, listing in listings:
        video_files = [
            f
            for f in listing.files
            if not f.get("is_directory") and f.get("name", "").lower().endswith(_TIMELAPSE_VIDEO_EXTENSIONS)
        ]
        if video_files:
            return video_files, timelapse_path

    return [], None


async def _capture_timelapse_baseline_at_start(
    printer, printer_id: int, logger: logging.Logger, archive_id: int | None = None
) -> None:
    """Snapshot the printer's timelapse directory at print start so the
    completion-time scan can pick the new file by set-difference.

    Must be called from every on_print_start path that proceeds to a real
    print — both the new-archive branch and the expected-archive branch (which
    queue / VP-dispatched prints take). Without a baseline,
    _scan_for_timelapse_with_retries falls into its "take baseline now"
    fallback that runs AFTER the new MP4 has already landed on the SD card,
    so the new file ends up in the "baseline" set and no diff ever matches.

    Bambu printers in LAN-only mode don't sync NTP, so mtime ordering is
    unreliable — the snapshot-diff approach sidesteps that entirely.

    When ``archive_id`` is known the baseline is also written to the archive
    row, so it survives a restart and the manual "Scan for Timelapse" button
    can run the same diff instead of falling back to clock-based matching
    (#2704). Only baselines taken at print start are persisted — one taken at
    completion already contains the new video and would poison a later scan.
    """
    names: set[str] | None = None
    unread = False
    _timelapse_baselines_unread.discard(printer_id)
    _timelapse_baseline_sizes.pop(printer_id, None)
    try:
        names, read = await _read_timelapse_baseline(printer)
        unread = not read
        _timelapse_baselines[printer_id] = names
        if unread:
            # Recorded anyway, deliberately, and marked. An empty baseline taken
            # off a card we could not read is not evidence, but it is still the
            # right *default*: Bambuddy deletes each video from the printer once
            # it is attached, so the usual card holds exactly one video at
            # completion and an empty baseline resolves it. Persisting NULL
            # instead would send completion to take its own snapshot, by which
            # point this print's video is on the card and would be swallowed by
            # it. The mark keeps the scan from choosing between several videos
            # (#3412), and the card is read again while the print runs.
            _timelapse_baselines_unread.add(printer_id)
            logger.warning(
                "[TIMELAPSE] Baseline for printer %s taken while its card could not be read — "
                "treating it as empty for now and reading it again during the print",
                printer_id,
            )
        logger.info(
            "[TIMELAPSE] Baseline at print start: %s video files for printer %s",
            len(names),
            printer_id,
        )
    except Exception as e:
        logger.warning("[TIMELAPSE] Failed to capture baseline at print start: %s", e)

    run_started_at: datetime | None = None
    run_id: int | None = None
    if archive_id is not None:
        try:
            async with async_session() as db:
                from backend.app.models.archive import PrintArchive
                from backend.app.services.print_log import open_run_on_printer

                archive = await db.get(PrintArchive, archive_id)
                if archive is not None:
                    # Written even when the listing failed, and then as NULL. A
                    # reprint reuses the archive row, so leaving the previous
                    # run's baseline in place would have the scan diff this print
                    # against the state of the printer before the *last* one —
                    # and a stale baseline reads as authoritative, where NULL
                    # correctly falls back to a fresh snapshot.
                    baseline = sorted(names) if names is not None else None
                    archive.timelapse_baseline = baseline
                    archive.timelapse_baseline_unread = unread
                    archive.timelapse_baseline_sizes = None
                    run_started_at = archive.started_at
                    # And on the run this print opened, whose scan reads it:
                    # the archive's is its latest start's, which another plate
                    # of it on another printer can take over.
                    run = await open_run_on_printer(db, printer_id)
                    if run is not None and run.archive_id == archive_id:
                        run.timelapse_baseline = baseline
                        run.timelapse_baseline_unread = unread
                        run.timelapse_baseline_sizes = None
                        run_id = run.id
                    await db.commit()
        except Exception as e:
            # In-memory baseline still covers the normal completion path.
            logger.warning("[TIMELAPSE] Failed to persist baseline for archive %s: %s", archive_id, e)

    if unread and names is not None:
        spawn_background_task(
            _reread_unread_timelapse_baseline(printer_id, names, archive_id, run_started_at, run_id),
            name=f"reread-timelapse-baseline-{printer_id}",
        )


# Before the print has ended there is no video yet: a long PREPARE (heating,
# levelling) counts as much as the print itself.
_BASELINE_REREAD_STATES = _ACTIVE_PRINT_STATES | {"PREPARE", "SLICING"}


def _schedule_timelapse_scan(
    archive_id: int,
    printer_id: int,
    *,
    plate_id: int | None,
    run_id: int | None = None,
    keep_on_printer: bool = False,
) -> None:
    """Start the completion scan with the print-start baseline: the names, and
    whether they were taken off a card that could not be read. Taking them
    ends any re-read still running for it. ``run_id`` is the print that
    ended, whose video it looks for. ``keep_on_printer`` leaves the video on
    the printer after archiving it (a layer timelapse will replace it, #3787)."""
    unread = printer_id in _timelapse_baselines_unread
    _timelapse_baselines_unread.discard(printer_id)
    baseline = _timelapse_baselines.pop(printer_id, None)
    sizes = _timelapse_baseline_sizes.pop(printer_id, None)
    from backend.app.services import archive_work

    # Held while it looks: it finds its print by the archive's id, which a
    # merge would move away (archive redesign P2).
    spawn_background_task(
        archive_work.held_while(
            archive_id,
            _scan_for_timelapse_with_retries(
                archive_id,
                baseline,
                plate_id=plate_id,
                baseline_unread=unread,
                run_id=run_id,
                baseline_sizes=sizes,
                keep_on_printer=keep_on_printer,
            ),
        ),
        name=f"scan-timelapse-{archive_id}",
    )


def _unread_baseline_round(printer_id: int, names: set[str]) -> bool | None:
    """Whether to read an unread baseline again now: True to read, None to
    skip this round, False once it is over -- the print it was taken for is
    no longer the one on the printer, has stopped printing, or the baseline
    has been read.

    ``names`` is the very set object recorded at print start: completion pops
    it and the next print records a new one, so identity marks the run. A
    printer that is momentarily disconnected says nothing about its print, so
    that only skips the round.

    So does a print that is not recording a timelapse: completion only looks
    for a video when one was recorded, so reading the card for it is a
    connection for nothing (#3474). Skipped rather than ended, as the flag can
    arrive after the print has started.
    """
    if _timelapse_baselines.get(printer_id) is not names or printer_id not in _timelapse_baselines_unread:
        return False
    state = printer_manager.get_status(printer_id)
    if state is None or not state.connected:
        return None
    if state.state not in _BASELINE_REREAD_STATES:
        return False
    return True if state.timelapse else None


async def _reread_unread_timelapse_baseline(
    printer_id: int,
    names: set[str],
    archive_id: int | None,
    run_started_at: datetime | None,
    run_id: int | None = None,
) -> None:
    """Read again a print-start baseline the card could not give (#3412).

    Most printers write the video only once the print has ended, but a P1S
    creates its AVI at the first layer and writes it all print long (#3788),
    so the card read during the print can already hold this print's video.
    The reading therefore keeps each video's size, and the completion scan
    counts one that has grown since as new. Each round stops once the print
    is no longer the one the baseline was taken for or has stopped printing,
    and checks that again after the listing returns, before anything is
    recorded.

    A round that cannot read the card doubles the wait before the next one,
    and enough of them in a row end the re-read (#3474): see
    ``_TIMELAPSE_BASELINE_REREAD_MAX_FAILED_ROUNDS``.
    """
    from backend.app.models.archive import PrintArchive
    from backend.app.models.printer import Printer
    from backend.app.services.print_log import run_of

    logger = logging.getLogger(__name__)
    interval = _TIMELAPSE_BASELINE_REREAD_INTERVAL_SECONDS
    failed_rounds = 0
    for _ in range(_TIMELAPSE_BASELINE_REREAD_MAX_ATTEMPTS):
        await asyncio.sleep(interval)
        now = _unread_baseline_round(printer_id, names)
        if now is False:
            return
        if now is None:
            continue
        try:
            async with async_session() as db:
                printer = await db.get(Printer, printer_id)
            if printer is None:
                return
            fresh, read = await _read_timelapse_card(printer)
        except Exception as e:
            logger.debug("[TIMELAPSE] Re-reading the baseline for printer %s failed: %s", printer_id, e)
            fresh, read = {}, False
        if not read:
            failed_rounds += 1
            if failed_rounds >= _TIMELAPSE_BASELINE_REREAD_MAX_FAILED_ROUNDS:
                logger.warning(
                    "[TIMELAPSE] Card of printer %s still unreadable after %s tries; no longer reading "
                    "the baseline for this print, it stays unread",
                    printer_id,
                    failed_rounds,
                )
                return
            interval = min(interval * 2, _TIMELAPSE_BASELINE_REREAD_MAX_INTERVAL_SECONDS)
            continue
        now = _unread_baseline_round(printer_id, names)
        if now is False:
            return
        if now is None:
            # The printer dropped off while the listing was out, so nothing
            # says it did not end meanwhile: keep the reading for a round that
            # can vouch for it.
            continue

        names.update(fresh)
        sizes = dict(fresh)
        _timelapse_baseline_sizes[printer_id] = sizes
        _timelapse_baselines_unread.discard(printer_id)
        logger.info(
            "[TIMELAPSE] Baseline for printer %s read during the print: %s video files",
            printer_id,
            len(fresh),
        )
        if archive_id is None:
            return
        try:
            async with async_session() as db:
                archive = await db.get(PrintArchive, archive_id)
                # Only the run it was taken for: by now the row can belong to a
                # reprint, whose baseline is its own.
                if archive is not None and archive.started_at == run_started_at and archive.timelapse_baseline_unread:
                    archive.timelapse_baseline = sorted(names)
                    archive.timelapse_baseline_unread = False
                    archive.timelapse_baseline_sizes = sizes
                run = await run_of(db, archive_id, run_id) if run_id is not None else None
                if run is not None and run.timelapse_baseline_unread:
                    run.timelapse_baseline = sorted(names)
                    run.timelapse_baseline_unread = False
                    run.timelapse_baseline_sizes = sizes
                await db.commit()
        except Exception as e:
            # The in-memory baseline is read now, which covers completion
            # unless Bambuddy restarts first.
            logger.warning("[TIMELAPSE] Failed to persist the re-read baseline for archive %s: %s", archive_id, e)
        return


async def _timelapse_still_wanted(db, archive, run_id: int | None, run_started_at: datetime | None) -> bool:
    """Whether the print a timelapse is for still has none: its run, by id,
    exists without a video and no later print took over (``superseded``).
    Without a run, the archive is still on that print's start (a newer run's
    video is its own) and has none."""
    from backend.app.services.print_log import run_of, superseded

    if run_id is not None:
        run = await run_of(db, archive.id, run_id)
        return run is not None and run.timelapse_path is None and not await superseded(db, run)
    return archive.timelapse_path is None and archive.started_at == run_started_at


async def _scan_for_timelapse_with_retries(
    archive_id: int,
    baseline_names: set[str] | None = None,
    *,
    plate_id: int | None = None,
    baseline_unread: bool = False,
    run_id: int | None = None,
    baseline_sizes: dict[str, int] | None = None,
    keep_on_printer: bool = False,
):
    """Poll the printer for this print's timelapse and attach it.

    Snapshot diff, not timestamp matching: a printer in LAN-only mode cannot
    reach Bambu's NTP server, so the clock behind both the filename and the FTP
    mtime is arbitrarily wrong — one reporter's P1S was six and a half days out
    (#2704). Comparing the current listing against the set of filenames that
    existed when the print started needs no clock at all, because the printer
    writes the video only once the print has ended.

    Baseline precedence: the caller's in-memory set, then the one persisted on
    the archive at print start, then a snapshot taken now. The last of those is
    a poor substitute — by completion the new video may already be on the card,
    in which case it lands in the "baseline" and no diff can ever match — but it
    is all that is available for a print that began before Bambuddy started.

    On success the video is deleted from the printer, which keeps ``/timelapse``
    down to the unclaimed files and makes the next diff unambiguous. Not with
    ``keep_on_printer``: a layer timelapse is being recorded for this run and
    replaces the video on the archive, so the printer's copy is the only one
    left (#3787).

    ``baseline_unread`` marks the caller's baseline as taken off a card that
    could not be read; a stored one carries the same mark on the archive.

    ``run_id`` is the print that ended (archive redesign): the video is that
    run's, the stored baseline is the run's own, and the poll ends once the
    run has a video or is gone. Without it (no run was written), the run is
    whichever the archive is on when the scan starts.
    """
    from backend.app.services.print_log import run_of

    logger = logging.getLogger(__name__)

    # Cleared when the baseline was taken off a card we could not read, so the
    # attach step refuses to choose between several candidates (#2957, #3412).
    baseline_trusted = True

    # --- Phase 1: establish the baseline -------------------------------------
    try:
        async with async_session() as db:
            from backend.app.models.printer import Printer

            service = ArchiveService(db)
            archive = await service.get_archive(archive_id)

            if not archive:
                logger.warning("[TIMELAPSE] Archive %s not found, aborting", archive_id)
                return
            run = await run_of(db, archive_id, run_id) if run_id is not None else None
            if run_id is not None and run is None:
                logger.info("[TIMELAPSE] Run %s of archive %s is gone, aborting", run_id, archive_id)
                return
            if run.timelapse_path if run is not None else archive.timelapse_path:
                logger.info("[TIMELAPSE] Archive %s already has timelapse attached", archive_id)
                return
            # The printer the print ran on: plates of one archive can print on
            # two printers, and the archive's is the one that started last.
            scan_printer_id = run.printer_id if run is not None and run.printer_id else archive.printer_id
            if not scan_printer_id:
                logger.warning("[TIMELAPSE] Archive %s has no printer, aborting", archive_id)
                return
            # The run this scan is for. The archive row passes to a newer run
            # when it prints again (the next plate, a reprint), and that run's
            # video is its own.
            run_started_at = run.started_at if run is not None else archive.started_at
            # The baseline stored for it: the run's own, else the archive's
            # while that is still this run's start's.
            stored_baseline, stored_unread, stored_sizes = None, False, None
            if run is not None and run.timelapse_baseline is not None:
                stored_baseline, stored_unread = run.timelapse_baseline, bool(run.timelapse_baseline_unread)
                stored_sizes = run.timelapse_baseline_sizes
            elif archive.started_at == run_started_at:
                stored_baseline, stored_unread = archive.timelapse_baseline, archive.timelapse_baseline_unread
                stored_sizes = archive.timelapse_baseline_sizes

            if baseline_names is not None and baseline_unread and stored_baseline is not None and not stored_unread:
                # The card was read at print start, and the in-memory copy is
                # one Bambuddy took after a restart off a card it could not
                # read: the stored one is this run's and is evidence.
                baseline_names = set(stored_baseline)
                baseline_sizes = stored_sizes
                logger.info(
                    "[TIMELAPSE] Using stored baseline over an unread one: %s existing video files for archive %s",
                    len(baseline_names),
                    archive_id,
                )
            elif baseline_names is not None:
                baseline_trusted = not baseline_unread
                logger.info(
                    "[TIMELAPSE] Using print-start baseline: %s existing video files for archive %s",
                    len(baseline_names),
                    archive_id,
                )
            elif stored_baseline is not None:
                # Persisted at print start — survives a restart mid-print.
                baseline_names = set(stored_baseline)
                baseline_sizes = stored_sizes
                baseline_trusted = not stored_unread
                logger.info(
                    "[TIMELAPSE] Using stored baseline: %s existing video files for archive %s",
                    len(baseline_names),
                    archive_id,
                )
            else:
                result = await db.execute(select(Printer).where(Printer.id == scan_printer_id))
                printer = result.scalar_one_or_none()
                if not printer:
                    logger.warning("[TIMELAPSE] Printer not found for archive %s, aborting", archive_id)
                    return

                baseline_names, baseline_trusted = await _read_timelapse_baseline(printer)
                if not baseline_trusted:
                    # The card is unreadable at the one moment a baseline has to
                    # be taken, so the empty listing means "we never looked",
                    # not "these are all new". Carry on with it anyway — the
                    # usual card holds exactly one video, which resolves
                    # correctly — but stop the poll from *choosing* between
                    # several, which is how a stale video got attached to this
                    # print and then deleted off the printer (#2957 follow-up).
                    logger.warning(
                        "[TIMELAPSE] Baseline for archive %s taken while printer %s's card could not be "
                        "read. A single new video still resolves; several will not be guessed between — "
                        "use Scan for Timelapse to pick one by hand",
                        archive_id,
                        scan_printer_id,
                    )
                logger.info(
                    "[TIMELAPSE] Baseline snapshot (fallback): %s existing video files for archive %s",
                    len(baseline_names),
                    archive_id,
                )

    except Exception as e:
        logger.warning("[TIMELAPSE] Failed to take baseline snapshot for archive %s: %s", archive_id, e)
        return

    # --- Phase 2: poll for a file that was not there when the print began -----
    deadline = time.monotonic() + _TIMELAPSE_SCAN_TIMEOUT_SECONDS
    max_attempts = _timelapse_scan_max_attempts()
    seen_names: set[str] = set()
    delay = _TIMELAPSE_SCAN_FIRST_DELAY_SECONDS
    attempt = 0

    while True:
        await asyncio.sleep(delay)
        delay = _TIMELAPSE_SCAN_POLL_INTERVAL_SECONDS
        attempt += 1

        try:
            from backend.app.models.printer import Printer

            # Read phase: fetch archive + printer in a short session and release
            # the pooled connection BEFORE the FTP list/download below. Holding it
            # across the FTP round-trips left one connection idle-in-transaction per
            # in-flight scan (issue #2572).
            async with async_session() as db:
                from backend.app.services.print_log import claimed_timelapse_stems

                service = ArchiveService(db)
                archive = await service.get_archive(archive_id)

                if not archive:
                    logger.warning("[TIMELAPSE] Archive %s not found, stopping poll", archive_id)
                    return
                if not await _timelapse_still_wanted(db, archive, run_id, run_started_at):
                    logger.info(
                        "[TIMELAPSE] Archive %s has its video or is printing again, stopping the run's poll",
                        archive_id,
                    )
                    return

                result = await db.execute(select(Printer).where(Printer.id == scan_printer_id))
                printer = result.scalar_one_or_none()
                if not printer:
                    logger.warning("[TIMELAPSE] Printer not found for archive %s, stopping poll", archive_id)
                    return

                claimed = await claimed_timelapse_stems(db, scan_printer_id, archive_id=archive_id, run_id=run_id)

            # I/O phase (no DB connection held): FTP list + download.
            video_files, found_path = await _list_timelapse_videos(printer)

            # The poll can run for dozens of rounds, so only narrate a round
            # that saw something change. Repeating the whole listing every 30 s
            # would bury the one interesting line in the support bundle.
            names_now = {f.get("name", "") for f in video_files}
            changed = attempt == 1 or names_now != seen_names
            seen_names = names_now
            speak = logger.info if changed else logger.debug

            if video_files:
                speak("[TIMELAPSE] Attempt %s: Found %s video files in %s", attempt, len(video_files), found_path)
                if changed:
                    for f in video_files[:5]:
                        logger.info("[TIMELAPSE]   - %s", f.get("name"))

                attached = await _attach_first_unclaimed_timelapse(
                    archive_id,
                    printer,
                    video_files,
                    baseline_names_now(baseline_names, baseline_sizes, video_files),
                    claimed,
                    attempt,
                    logger,
                    quiet=not changed,
                    require_unambiguous=not baseline_trusted,
                    plate_id=plate_id,
                    run_started_at=run_started_at,
                    run_id=run_id,
                    keep_on_printer=keep_on_printer,
                )
                if attached:
                    return
            else:
                speak("[TIMELAPSE] Attempt %s: No video files found, will retry", attempt)

        except Exception as e:
            logger.warning("[TIMELAPSE] Attempt %s failed with error: %s", attempt, e)

        if attempt >= max_attempts or time.monotonic() >= deadline:
            break

    # No name-match fallback: it compared the print name against the filename,
    # and Bambu firmware only ever writes "video_<timestamp>". Across 247 support
    # bundles it fired 159 times and matched zero times, so all it added was a
    # misleading log line before giving up.
    logger.warning(
        "[TIMELAPSE] No new video appeared for archive %s within %ss, giving up",
        archive_id,
        int(_TIMELAPSE_SCAN_TIMEOUT_SECONDS),
    )


async def _attach_layer_timelapse(
    archive_id: int,
    timelapse_path: Path,
    plate_id: int | None,
    run_started_at: datetime | None,
    run_id: int | None = None,
) -> None:
    """Attach the external camera's stitched timelapse to the archive.

    The camera's video is the one the user set up in Bambuddy, so it wins
    over the printer's own when both are on: it replaces the printer's video
    (usually there first; stitching takes minutes) and that file is deleted,
    leaving nothing in the archive folder unreferenced. ``run_started_at`` is
    the run the frames were taken for: when the archive is printing again by
    the time the stitch is done, the video is not the new run's and is
    dropped. The stitched file is a temporary either way.

    ``run_id`` is the print that ended (archive redesign): the video is that
    run's and replaces that run's printer video; the poll by start above is
    for a print without a run.
    """
    from backend.app.services.print_log import run_of, superseded
    from backend.app.utils.safe_path import PathTraversalError, safe_join_under

    logger = logging.getLogger(__name__)
    try:
        async with async_session() as db:
            service = ArchiveService(db)
            archive = await service.get_archive(archive_id)
            if archive is None:
                return
            run = await run_of(db, archive_id, run_id) if run_id is not None else None
            if run_id is not None and run is None:
                logger.info("[LAYER-TL] Run %s of archive %s is gone; dropping its layer timelapse", run_id, archive_id)
                return
            if run is not None and await superseded(db, run):
                logger.info(
                    "[LAYER-TL] A later print took over run %s of archive %s; dropping its layer timelapse",
                    run_id,
                    archive_id,
                )
                return
            if run is None and archive.started_at != run_started_at:
                logger.info(
                    "[LAYER-TL] Archive %s is printing again; dropping the previous run's layer timelapse", archive_id
                )
                return
            holder = run if run is not None else archive
            replaced = holder.timelapse_path
            logger.info("[LAYER-TL] Attaching timelapse %s to archive %s", timelapse_path, archive_id)
            timelapse_data = await asyncio.to_thread(timelapse_path.read_bytes)
            if not await service.attach_timelapse(
                archive_id, timelapse_data, "layer_timelapse.mp4", plate_id=plate_id, run_id=run_id
            ):
                return
            attached = holder.timelapse_path
        logger.info("[LAYER-TL] Layer timelapse attached successfully")
        if replaced and replaced != attached:
            try:
                old = safe_join_under(app_settings.base_dir, replaced, http=False)
            except PathTraversalError:
                return
            await asyncio.to_thread(old.unlink, missing_ok=True)
            logger.info("[LAYER-TL] Replaced the printer's timelapse %s on archive %s", replaced, archive_id)
    finally:
        await asyncio.to_thread(timelapse_path.unlink, missing_ok=True)


# ``run_started_at`` not given: attach whichever run the archive is on.
_ANY_RUN = object()


async def _attach_first_unclaimed_timelapse(
    archive_id: int,
    printer,
    video_files: list[dict],
    baseline_names: set[str],
    claimed: set[str],
    attempt: int,
    logger: logging.Logger,
    *,
    quiet: bool = False,
    require_unambiguous: bool = False,
    plate_id: int | None = None,
    run_started_at: datetime | None | object = _ANY_RUN,
    run_id: int | None = None,
    keep_on_printer: bool = False,
) -> bool:
    """Download and attach the one video that belongs to this print.

    A candidate is any file absent from the print-start baseline. More than one
    can qualify when a previous print's video landed late, after this print's
    baseline was taken — those are filtered out by name, because they are
    already attached to another archive. Sorting the candidates instead would
    mean sorting on mtime or on the filename timestamp, both of which come from
    the printer's unsynced clock.

    Returns True once a video is attached. The printer's copy is deleted only
    after the attach succeeds on bytes whose length matched the listing, and
    not at all with ``keep_on_printer`` (#3787).

    ``quiet`` downgrades the "nothing yet" lines to DEBUG when the caller has
    already seen this exact listing — the poll runs for many rounds and only the
    rounds where something changed are worth an INFO line.
    """
    from backend.app.services.bambu_ftp import (
        DownloadDeadlineExceeded,
        delete_archived_timelapse,
        download_file_bytes_async,
        remote_file_settled,
    )

    speak = logger.debug if quiet else logger.info

    new_files = [f for f in video_files if f.get("name", "") not in baseline_names]
    if not new_files:
        speak("[TIMELAPSE] Attempt %s: No new files since baseline, will retry", attempt)
        return False

    candidates = [f for f in new_files if Path(f.get("name", "")).stem not in claimed]
    if not candidates:
        speak(
            "[TIMELAPSE] Attempt %s: %s new file(s), all already attached to other archives, will retry",
            attempt,
            len(new_files),
        )
        return False
    if len(candidates) > 1:
        if require_unambiguous:
            # The baseline is not evidence -- it was taken off a card that could
            # not be read -- so "new since the baseline" does not narrow these
            # down at all. Taking the first would attach an arbitrary video to
            # this print and then delete it from the printer.
            logger.warning(
                "[TIMELAPSE] Attempt %s: %s unclaimed videos (%s) and no baseline to tell them apart — "
                "leaving all of them on the printer for manual selection",
                attempt,
                len(candidates),
                ", ".join(str(f.get("name")) for f in candidates),
            )
            return False
        logger.warning(
            "[TIMELAPSE] Attempt %s: %s unclaimed new files (%s) — taking the first; "
            "the rest stay on the printer for manual selection",
            attempt,
            len(candidates),
            ", ".join(str(f.get("name")) for f in candidates),
        )

    target = candidates[0]
    file_name = str(target.get("name") or "")  # every listed entry has one
    remote_path = target.get("path") or f"/timelapse/{file_name}"
    logger.info(
        "[TIMELAPSE] Attempt %s: New file detected: %s (downloading for archive %s)",
        attempt,
        file_name,
        archive_id,
    )

    # The listing always carries a size (`list_files` skips entries it can't
    # parse), but read it explicitly: the delete below is destructive and must
    # depend on a size we actually had, not on one we hoped was there.
    expected_size = target.get("size")

    try:
        timelapse_data = await download_file_bytes_async(
            printer.ip_address,
            printer.access_code,
            remote_path,
            printer_model=printer.model,
            expected_size=expected_size,
        )
    except DownloadDeadlineExceeded:
        # Too slow for its size this round; the printer keeps its copy.
        timelapse_data = None
    if not timelapse_data:
        # Short or failed transfer. The printer keeps its copy, so the next
        # round can try again — which is exactly why the delete below is
        # gated on a verified download.
        logger.warning("[TIMELAPSE] Attempt %s: Failed to download new file, will retry", attempt)
        return False

    # The length check above proves we got what the listing said, not that the
    # printer had finished writing. A video still being written can be listed
    # short, served short, and pass — so confirm it has stopped growing before
    # committing to it and deleting the original (#2704).
    if not await remote_file_settled(
        printer.ip_address,
        printer.access_code,
        remote_path,
        len(timelapse_data),
        printer_model=printer.model,
    ):
        return False

    # Write phase: attach in a fresh short-lived session. The download took a
    # while: by now the archive may have its video, or be printing again for a
    # newer run, whose video this is not. Then nothing is attached or deleted,
    # and the poll ends (True).
    async with async_session() as db:
        service = ArchiveService(db)
        if run_id is not None or run_started_at is not _ANY_RUN:
            current = await service.get_archive(archive_id)
            started = None if run_started_at is _ANY_RUN else cast("datetime | None", run_started_at)
            if current is None or not await _timelapse_still_wanted(db, current, run_id, started):
                logger.info(
                    "[TIMELAPSE] Archive %s moved on during the download (video attached or printing again); "
                    "%s stays on the printer",
                    archive_id,
                    file_name,
                )
                return True
        success = await service.attach_timelapse(
            archive_id, timelapse_data, file_name, plate_id=plate_id, run_id=run_id
        )
    if not success:
        logger.warning("[TIMELAPSE] Failed to attach timelapse to archive %s", archive_id)
        return False

    logger.info("[TIMELAPSE] Successfully attached timelapse to archive %s", archive_id)

    if keep_on_printer:
        # The layer timelapse replaces this video on the archive and removes
        # the downloaded file, so the printer's copy is the one that survives.
        logger.info(
            "[TIMELAPSE] Keeping %s on printer %s: a layer timelapse replaces it on archive %s",
            remote_path,
            printer.name,
            archive_id,
        )
        return True

    await delete_archived_timelapse(
        printer.ip_address,
        printer.access_code,
        remote_path,
        verified=expected_size is not None,
        printer_model=printer.model,
        printer_name=printer.name,
    )
    return True


# Defaults for the finish-photo-from-timelapse polling loop (#1397). These are
# module-level so tests can monkeypatch them down to ~0 without timing out.
_FINISH_PHOTO_TIMELAPSE_POLL_INTERVAL_SECONDS: float = 3.0
_FINISH_PHOTO_TIMELAPSE_POLL_TIMEOUT_SECONDS: float = 60.0

# How long the *background* upgrade keeps waiting after the notification has
# already gone out (#2704 follow-up). The short bound above exists so a slow
# printer can't hold up the print-complete notification; this one exists so the
# archive still ends up with the better frame afterwards.
#
# Measured across 261 attaches in the support bundles, the video lands a median
# 13s after the print ends — but the P1 series writes MJPEG AVI rather than
# H.264 MP4 and serves it slowly, so its p90 is 167s and the worst observed case
# was 546s. Every other model was inside 26s. The long budget is therefore
# almost entirely for P1-series users; on everything else the short wait already
# wins and this task never runs.
_FINISH_PHOTO_UPGRADE_TIMEOUT_SECONDS: float = 900.0


async def _capture_finish_photo_from_timelapse(
    archive_id: int,
    archive_dir: Path,
    timeout: float | None = None,
    rotation: int = 0,
    run_id: int | None = None,
) -> tuple[str | None, bool]:
    """Wait for the per-print timelapse to land on the archive and extract its
    last frame as the finish photo (#1397).

    Bambu firmware stops timelapse recording after the toolhead parks but
    before the bed-drop end-gcode runs, so the last frame frames the finished
    print correctly. A live camera grab at gcode_state=FINISH captures the
    bed already lowered.

    ``_scan_for_timelapse_with_retries`` runs in parallel and writes
    ``archive.timelapse_path`` when the file lands. This function polls for
    that field.

    Returns ``(filename, still_pending)``. ``still_pending`` is True only when
    the wait ran out with no video on the archive yet — i.e. the video may
    still be coming and a later attempt could succeed. It is False when the
    video landed (whether or not extraction worked), because in that case
    waiting longer changes nothing. The caller uses that to decide between
    falling back permanently and scheduling a background upgrade.

    ``rotation`` is the printer's camera_rotation, applied to the extracted
    still (#2708) so this source agrees with every other finish-photo source.
    The archived video itself is the printer's own file and is left alone —
    rotating it would mean re-encoding it.

    ``run_id`` is the print that ended: its own video is the one waited for,
    not the archive's, which can be another plate's.
    """
    import uuid

    from backend.app.models.archive import PrintArchive
    from backend.app.services.camera import apply_camera_rotation_to_file, extract_video_last_frame
    from backend.app.services.print_log import run_of

    logger = logging.getLogger(__name__)

    budget = _FINISH_PHOTO_TIMELAPSE_POLL_TIMEOUT_SECONDS if timeout is None else timeout
    deadline = asyncio.get_event_loop().time() + budget
    poll_interval = _FINISH_PHOTO_TIMELAPSE_POLL_INTERVAL_SECONDS

    while True:
        async with async_session() as db:
            if run_id is not None:
                run = await run_of(db, archive_id, run_id)
                timelapse_relpath = run.timelapse_path if run else None
            else:
                result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
                archive = result.scalar_one_or_none()
                timelapse_relpath = archive.timelapse_path if archive else None

        if timelapse_relpath:
            video_path = app_settings.base_dir / timelapse_relpath
            if video_path.exists() and video_path.stat().st_size > 0:
                photos_dir = archive_dir / "photos"
                photos_dir.mkdir(parents=True, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"finish_{timestamp}_{uuid.uuid4().hex[:8]}.jpg"
                output_path = photos_dir / filename
                if await extract_video_last_frame(video_path, output_path):
                    await apply_camera_rotation_to_file(output_path, rotation, logger)
                    logger.info(
                        "[PHOTO-BG] Extracted finish photo from timelapse %s for archive %s",
                        video_path.name,
                        archive_id,
                    )
                    return filename, False
                logger.warning(
                    "[PHOTO-BG] Timelapse %s landed but last-frame extraction failed for archive %s; falling back",
                    video_path.name,
                    archive_id,
                )
                return None, False

        if asyncio.get_event_loop().time() >= deadline:
            logger.info(
                "[PHOTO-BG] Timelapse for archive %s didn't land within %.0fs; falling back to live camera",
                archive_id,
                budget,
            )
            return None, True

        await asyncio.sleep(poll_interval)


async def _upgrade_finish_photo_from_timelapse(
    archive_id: int,
    archive_dir: Path,
    rotation: int = 0,
    run_id: int | None = None,
    replace: str | None = None,
) -> None:
    """Put the timelapse's last frame on an archive after the fact (#2704).

    The print-complete notification waits only ~60s for the video, because
    holding a notification for minutes is worse than sending it with a live
    camera grab. On a P1-series printer the video often lands well after that,
    so the archive used to be stuck with the live grab — which is taken at
    ``gcode_state=FINISH``, after the end G-code has dropped the bed, and is
    the worse photo of the two.

    This keeps waiting in the background and, when the video arrives, extracts
    the frame and puts it *first* in the archive's photo list, so opening the
    gallery shows it. ``replace`` is the live grab: the frame is written over
    that file, under its name, rather than added next to it. Two finish photos
    of the same moment is one too many, and the name has to survive: with
    authentication off, the notification that already went out links to
    ``/archives/<id>/photos/<name>``, which now shows the better photo. (With
    it on, the link is to a copy in notification_photos, and attachments are
    bytes, so neither cares.) Without ``replace``, or once that photo has been
    deleted, the frame is added under its own name. ``run_id`` is the print it
    is for, whose list leads with it too.
    """
    from backend.app.services.print_log import add_run_photo, run_of

    logger = logging.getLogger(__name__)

    filename, _ = await _capture_finish_photo_from_timelapse(
        archive_id, archive_dir, timeout=_FINISH_PHOTO_UPGRADE_TIMEOUT_SECONDS, rotation=rotation, run_id=run_id
    )
    if not filename:
        logger.info("[PHOTO-UPGRADE] No timelapse frame for archive %s; keeping the live grab", archive_id)
        return

    try:
        async with async_session() as db:
            from backend.app.models.archive import PrintArchive

            archive = await db.get(PrintArchive, archive_id)
            if archive is None:
                return
            photos = list(archive.photos or [])
            if filename in photos:
                return
            photos_dir = archive_dir / "photos"
            if replace and replace in photos and (photos_dir / replace).is_file():
                # Atomic, so the gallery never reads half a JPEG.
                await asyncio.to_thread(os.replace, photos_dir / filename, photos_dir / replace)
                filename = replace
                photos.remove(replace)
            # Front of the list: PhotoGalleryModal opens at index 0.
            archive.photos = [filename, *photos]
            add_run_photo(await run_of(db, archive_id, run_id) if run_id is not None else None, filename, first=True)
            await db.commit()
    except Exception as e:
        logger.warning("[PHOTO-UPGRADE] Failed to attach upgraded photo to archive %s: %s", archive_id, e)
        return

    logger.info(
        "[PHOTO-UPGRADE] Archive %s now leads with the timelapse frame %s%s",
        archive_id,
        filename,
        " (replacing the live grab)" if filename == replace else "",
    )
    await ws_manager.send_archive_updated({"id": archive_id, "photo_added": filename})


async def _restore_usage_tracking_session(printer_id: int, state, db, logger) -> None:
    """Put the filament-attribution context back after a restart mid-print.

    ``usage_tracker._active_sessions`` and ``PrinterState.tray_change_log``
    both die with the process. The print keeps running, so at completion the
    tracker would fall back to whatever the printer reports *now* — and AMS
    filament backup makes "now" the substitute tray, charging the whole print
    to the spool that only finished it.

    The persisted row is only trusted when its print name still matches what
    the printer says it is running: a row left behind by a completion we never
    saw must not attach itself to the next print.
    """
    try:
        from backend.app.api.routes.settings import get_setting
        from backend.app.services.usage_tracker import (
            clear_persisted_session,
            get_persisted_ams_mapping,
            get_persisted_print_name,
            get_persisted_spool_change_log,
            restore_session,
        )

        persisted_name = await get_persisted_print_name(db, printer_id)
        current_name = (state.subtask_name or "").strip()
        if persisted_name and current_name and persisted_name.strip() != current_name:
            logger.info(
                "[RESTART] Discarding stale print session for printer %s (%r != running %r)",
                printer_id,
                persisted_name,
                current_name,
            )
            await clear_persisted_session(db, printer_id)
            # Fall through to seeding: the print on the printer is real, it just
            # isn't the one the row described.
            persisted_log = None
        else:
            # Spoolman users get the tray-change log back but no in-memory
            # session — see ``on_print_start`` on why that dict is load-bearing
            # for the remain%-sync guard.
            _spoolman_on = await get_setting(db, "spoolman_enabled")
            persisted_log = await restore_session(
                db,
                printer_id,
                register_active=not (bool(_spoolman_on) and _spoolman_on.lower() == "true"),
            )
            # The slot pills (#1762) read the mapping captured from the print
            # command, which dies with the process as well. One this process
            # has captured since is newer.
            if state.print_ams_mapping is None:
                state.print_ams_mapping = await get_persisted_ams_mapping(db, printer_id)
            # Spools swapped on a tray before the restart (#3325); anything this
            # process has recorded since goes after them.
            persisted_swaps = await get_persisted_spool_change_log(db, printer_id)
            if persisted_swaps:
                seen = getattr(state, "spool_change_log", None) or []
                state.spool_change_log = persisted_swaps + [item for item in seen if item not in persisted_swaps]
        if persisted_log:
            restored = [tuple(entry) for entry in persisted_log if isinstance(entry, (list, tuple)) and len(entry) == 2]
            # Anything this process already observed goes after the persisted
            # history — the log is ordered by layer, and a fresh process can
            # only have seen changes from later in the print.
            for entry in state.tray_change_log or []:
                if tuple(entry) not in restored:
                    restored.append(tuple(entry))
            state.tray_change_log = restored

        # The pushall's tray_now was read before the mapping was restored, so
        # an external-only print may still show the idle AMS slot (#3832).
        client = printer_manager.get_client(printer_id)
        if client is not None:
            client.apply_external_feed()
        tray_now = state.tray_now
        if 0 <= tray_now <= 254:
            if not state.tray_change_log:
                # No persisted history — a print that started before this build,
                # or before the row existed. Seed with the tray feeding right
                # now so the remainder of the print is at least attributable to
                # the right spool.
                state.tray_change_log = [(tray_now, state.layer_num)]
                logger.info(
                    "[RESTART] Seeded tray change log for printer %s: tray=%d at layer=%d",
                    printer_id,
                    tray_now,
                    state.layer_num,
                )
            # The tray handler updates ``last_loaded_tray`` on every push
            # regardless of whether it logged a change, so re-align it to avoid
            # a duplicate entry on the next push. Only ever with a real tray:
            # ``last_loaded_tray`` is the "survives the end-of-print retract to
            # 255" fallback, and writing 255 into it would defeat that.
            state.last_loaded_tray = tray_now
    except Exception:
        # Never let attribution recovery cost the caller its timelapse
        # baseline — that capture has to happen before the printer uploads
        # the in-flight MP4 and there is no second chance at it.
        logger.exception("[RESTART] Failed to restore usage-tracking session for printer %s", printer_id)


async def on_print_running_observed(printer_id: int, data: dict):
    """Restart-recovery for a print that started before Bambuddy came up.

    bambu_mqtt.py suppresses ``on_print_start`` on the first RUNNING push
    after Bambuddy startup (#1304 guard, prevents duplicate archive
    creation). This hook restores the persisted archive into ``_active_prints``
    and captures the timelapse baseline that normally hangs off print start.

    Fires once per session, in lieu of on_print_start when restart-recovery
    kicks in. The printer doesn't upload the timelapse until after PRINT
    COMPLETE, so a baseline captured any time during the print is still
    pre-upload.
    """
    logger = logging.getLogger(__name__)

    async with async_session() as db:
        from backend.app.models.printer import Printer

        state = printer_manager.get_status(printer_id)
        if state is not None:
            authorization = await _is_bambuddy_authorized_print(printer_id, state, db)
            if authorization is True:
                logger.info("[RESTART] Restored active Bambuddy print for printer %s", printer_id)

            await _restore_usage_tracking_session(printer_id, state, db, logger)
            await _restore_printable_objects(printer_id, state, db, logger)

        result = await db.execute(select(Printer).where(Printer.id == printer_id))
        printer = result.scalar_one_or_none()
        if not printer:
            logger.warning(
                "[TIMELAPSE] on_print_running_observed: printer %s not found in DB, skipping baseline",
                printer_id,
            )
            return

    # Avoid double-capture: ownership reconciliation above must still run when
    # a baseline already exists, but the camera work itself is one-shot.
    if printer_id in _timelapse_baselines:
        logger.debug(
            "[TIMELAPSE] on_print_running_observed: baseline already present for printer %s, skipping",
            printer_id,
        )
        return

    await _capture_timelapse_baseline_at_start(printer, printer_id, logger)


class _RunOfArchive:
    """An archive as one of its runs printed it: the run's job id, start and
    plate, the rest the archive's. What the reconcile judges and closes."""

    def __init__(self, archive, run):
        self._archive = archive
        self.subtask_id = run.subtask_id
        self.started_at = run.started_at
        self.plate_id = run.plate_id if run.plate_id is not None else archive.plate_id

    def __getattr__(self, name):
        return getattr(self._archive, name)


def _is_active_archive_stale(archive, state) -> tuple[bool, str]:
    """Return ``(is_stale, reason)`` for an archive in ``status="printing"``
    against the printer's current MQTT state.

    Reconciliation triggers (#1542 follow-up — recovers from missed PRINT
    COMPLETE events, typically a print finishing during an MQTT disconnect
    window followed by a smart-plug power cycle):

      1. Printer state is terminal (IDLE / FINISH / FAILED). The print is
         provably not running anymore — only branch that should fire under
         normal disconnect-then-reconnect timing.
      2. Printer has a different ``subtask_id`` than the archive. Bambu
         firmware mints a fresh ``subtask_id`` for each print, including the
         ghost replay it runs after a power cycle from a leftover SD file —
         so a mismatch unambiguously means the in-DB archive is no longer
         the print on the printer.
      3. Printer is running but ``subtask_name`` is empty. The printer
         doesn't know what it's running; the archive's reference to it is
         already broken.

    Conservative on purpose: PAUSE / PREPARE / SLICING and any RUNNING state
    with matching subtask_id+subtask_name is left alone. The cost of a false
    positive is a print closed while it still runs: the reconcile takes its
    ``_active_prints`` entry and the archive is no longer ``printing``, so
    the real PRINT COMPLETE later finds no archive to close (#1679). The
    cost of a false negative is the ghost-print loop in #1542. What the
    archive is closed as is ``_reconciled_outcome``'s call.

    Pre-push guard (#1679): when ``state.state`` is empty or ``"unknown"``,
    MQTT has connected but the first ``push_status`` response hasn't been
    applied yet — ``PrinterState`` is sitting on its construction defaults.
    The reconcile caller in ``on_printer_status_change`` is already gated
    on a real ``state.state``, so in normal operation this branch is
    unreachable; it's kept as belt-and-braces for future callers and for
    the narrow window where a partial state update could arrive
    (``state.state`` set but ``subtask_name`` not yet populated). Returning
    ``not stale`` on degenerate input is strictly conservative: a real
    stale archive will still be caught by the next push_status arriving
    with terminal state.
    """
    current_state = (state.state or "").upper()
    if current_state in ("", "UNKNOWN"):
        # No real push_status yet — PrinterState defaults are not evidence.
        return False, ""
    if current_state in ("IDLE", "FINISH", "FAILED"):
        return True, f"printer state {current_state}"
    # Below here the printer is in a running / pre-running state (RUNNING /
    # PAUSE / PREPARE / SLICING / etc.) — decide based on subtask identity.
    current_subtask_id = (state.subtask_id or "").strip()
    if archive.subtask_id and current_subtask_id and archive.subtask_id != current_subtask_id:
        return True, f"subtask_id changed ({archive.subtask_id!r} → {current_subtask_id!r})"
    current_subtask_name = (state.subtask_name or "").strip()
    if not current_subtask_name:
        return True, "printer subtask_name empty"
    return False, ""


async def prime_kprofile_table(printer_id: int) -> int:
    """Read the printer's calibration table once per connection.

    The AMS slot card shows a K value per slot (#2854). On the printers whose
    trays carry no ``k`` field of their own -- the whole H2 series, whose trays
    report ``cali_idx`` and nothing else -- that number can only come from
    ``state.kprofiles``, and nothing used to fill it on connect. It arrived by
    luck: someone opening the Profiles page or Configure Slot, a nightly GitHub
    backup, or the printer answering a query BambuStudio made on the report
    topic we share. A Bambuddy that nobody visited showed a card with no K
    values at all.

    Only the diameters actually fitted are asked for, which is one request on a
    single-nozzle printer and two on a dual. Probing the four sizes blind is
    what the backup does, and it is both wasteful and the thing that used to
    blank the table.

    Returns the number of nozzles whose table was read.
    """
    client = printer_manager.get_client(printer_id)
    state = printer_manager.get_status(printer_id)
    if client is None or state is None or not state.connected:
        return 0

    # Deduplicated, order preserved: a dual-nozzle printer with two 0.4s should
    # ask once, and both entries are empty until the first push_status lands.
    diameters = list(dict.fromkeys(n.nozzle_diameter for n in (state.nozzles or []) if n.nozzle_diameter))
    if not diameters:
        logging.getLogger(__name__).debug(
            "[Printer %s] No nozzle diameter reported yet; leaving the K-profile table to the next reader",
            printer_id,
        )
        return 0

    primed = 0
    for diameter in diameters:
        try:
            profiles = await client.get_kprofiles(nozzle_diameter=diameter, max_retries=2)
        except Exception as exc:  # noqa: BLE001
            # A printer that won't answer costs the card its K values, nothing
            # more — never the connection this runs on the back of.
            logging.getLogger(__name__).warning(
                "[Printer %s] Could not read the K-profile table for nozzle %s: %s", printer_id, diameter, exc
            )
            continue
        primed += 1
        logging.getLogger(__name__).info(
            "[Printer %s] Primed K-profile table for nozzle %s: %d profiles", printer_id, diameter, len(profiles)
        )
    return primed


def _sd_files_in_use(state) -> set[str]:
    """Names of the SD-card files the printer may be printing right now (#3009).

    The post-print cleanup works out what to delete from the finished archive,
    not from the printer. When reconciliation closes an old archive because the
    printer has moved on to a new job, and that job is the same file reprinted
    from the printer's screen, the cleanup would delete the file mid-print.

    Empty unless the printer is busy: on an ordinary completion the state is
    FINISH or FAILED and nothing is held back. ``gcode_file`` arrives as a bare
    name, a path or a URL depending on firmware, and some report only the
    plate's G-code, so the job name is matched as well, in the same spellings
    the cleanup tries. Names are lower-cased; the card's FAT filesystem
    ignores case.
    """

    def _text(value) -> str:
        return value.strip() if isinstance(value, str) else ""

    if state is None:
        return set()
    current_state = _text(getattr(state, "state", None)).upper()
    if current_state in ("", "UNKNOWN", "IDLE", "FINISH", "FAILED"):
        return set()
    in_use: set[str] = set()
    gcode_file = _text(getattr(state, "gcode_file", None))
    if gcode_file:
        # Drop a scheme by hand: urlparse would cut a name at "#" or "?",
        # both legal in a file name, and raises on some inputs.
        name = PurePosixPath(gcode_file.split("://", 1)[-1]).name
        if name:
            in_use.add(name.lower())
    subtask_name = _text(getattr(state, "subtask_name", None))
    if subtask_name:
        for name in (subtask_name, subtask_name.replace(" ", "_")):
            for ext in (".3mf", ".gcode"):
                in_use.add(f"{name}{ext}".lower())
    return in_use


def _reconciled_outcome(archive, state) -> str:
    """What a stale archive is closed as at reconnect (#3310).

    A print that ends while Bambuddy restarts is never seen to end: the new
    MQTT client's first status is already FINISH, which is not a transition.
    The printer keeps reporting the finished job's ``subtask_id`` until the
    next print, so a matching id proves the FINISH or FAILED is this
    archive's. Anything else -- IDLE, another job, an id of "0" (a print
    started outside the cloud) or none -- says only that the print is over,
    not how, and stays ``aborted``.
    """
    current_state = (state.state or "").upper()
    if current_state not in ("FINISH", "FAILED"):
        return "aborted"
    archive_id = (archive.subtask_id or "").strip()
    current_id = str(state.subtask_id or "").strip()
    if archive_id in ("", "0") or archive_id != current_id:
        return "aborted"
    return "completed" if current_state == "FINISH" else "failed"


def _reconciled_end_time(archive, now: datetime, plate_id: int | None = None) -> datetime | None:
    """When a print reconciled as completed most likely ended, or None (#3310).

    The printer does not say when it finished, and the reconnect can be hours
    later. Its start plus the slicer's estimate for the plate it printed,
    never later than now, is the best guess; None when either is missing,
    and the run then keeps no duration, as an aborted one does.

    ``plate_id`` is the plate this run printed, from its queue job: a reprint
    of another plate reuses the archive without changing ``archive.plate_id``.
    """
    started = archive.started_at
    if not started:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    plate = plate_id if plate_id is not None else archive.plate_id
    estimate = None
    if archive.file_path:
        from backend.app.utils.threemf_tools import extract_print_time_from_3mf

        full_path = (
            app_settings.base_dir / archive.file_path
        )  # SEC-PATH-OK: archive.file_path is DB-stored, internally generated
        try:
            estimate = extract_print_time_from_3mf(full_path, plate)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).debug(
                "Plate estimate for reconciled archive %s unreadable: %s", archive.id, exc
            )
        if plate is None and estimate != archive.print_time_seconds:
            # Without a plate the first plate's estimate is read. The archive
            # carries the sum over all plates (#1593), so a difference means
            # several plates and no telling which one printed.
            estimate = None
    elif plate is None:
        # Nothing to read the plate from; the archive's own estimate, as for
        # a single-plate file.
        estimate = archive.print_time_seconds
    if not estimate or estimate <= 0:
        return None
    return min(started + timedelta(seconds=int(estimate)), now)


async def reconcile_stale_active_prints(printer_id: int) -> int:
    """Synthesise ``on_print_complete`` for archives whose print can't be
    running on the printer anymore.

    Called once per MQTT (re)connection (from on_printer_status_change when
    the connected edge flips False → True) and at Bambuddy startup (from
    the FastAPI lifespan). Without this, a print that completes during a
    disconnect window — followed by a smart-plug-driven power cycle — leaves
    the ``.3mf`` on the SD card, the firmware auto-replays it on next boot,
    and Bambuddy fires a fresh PRINT START for the ghost rather than the
    SD cleanup that PRINT COMPLETE was supposed to run. Repeats every
    power cycle until the operator notices (#1542 follow-up). Reconciliation
    closes the loop by faking the missed PRINT COMPLETE — the existing
    cleanup chain handles SD-file deletion, status updates, usage tracking,
    and notifications.

    The status is ``_reconciled_outcome``'s: ``completed`` or ``failed``
    when the printer still reports the archive's own job as finished or
    failed, ``aborted`` otherwise. Nothing corrects it later: the archive is
    no longer ``printing``, so a later PRINT COMPLETE finds no archive, and
    after a restart the printer's FINISH is not one (#3310).

    Returns the number of archives reconciled.
    """
    state = printer_manager.get_status(printer_id)
    if not state:
        return 0
    # Don't reconcile while disconnected — we'd be making a decision against
    # stale cached state. The connected → reconcile edge handles this.
    if not state.connected:
        return 0

    from backend.app.models.archive import PrintArchive
    from backend.app.models.print_log import INCLUDE_OPEN_RUNS, RUN_OPEN, PrintLogEntry

    reconciled = 0
    async with async_session() as db:
        # The prints on this printer Bambuddy saw start: their runs open here.
        # The archive row is shared by every plate of a file, its printer, job
        # and start the latest start's, so each is judged as its run.
        open_runs = (
            await db.scalars(
                select(PrintLogEntry)
                .where(PrintLogEntry.printer_id == printer_id, PrintLogEntry.status == RUN_OPEN)
                .execution_options(**{INCLUDE_OPEN_RUNS: True})
            )
        ).all()
        by_run = {
            archive.id: archive
            for archive in (
                await db.scalars(
                    select(PrintArchive).where(
                        PrintArchive.id.in_([run.archive_id for run in open_runs if run.archive_id is not None])
                    )
                )
            ).all()
        }
        active: list = [_RunOfArchive(by_run[run.archive_id], run) for run in open_runs if run.archive_id in by_run]
        # And as before runs were opened at the start: a printing archive of
        # this printer with no run open anywhere (printing since before).
        archives_with_open_runs = select(PrintLogEntry.archive_id).where(
            PrintLogEntry.status == RUN_OPEN, PrintLogEntry.archive_id.is_not(None)
        )
        result = await db.execute(
            select(PrintArchive)
            .where(
                PrintArchive.printer_id == printer_id,
                PrintArchive.status == "printing",
                PrintArchive.id.not_in(archives_with_open_runs),
            )
            .execution_options(**{INCLUDE_OPEN_RUNS: True})
        )
        active.extend(result.scalars().all())

    if not active:
        return 0

    # The plate each run printed, from its queue job (#3310).
    from backend.app.models.print_queue import PrintQueueItem

    async with async_session() as db:
        plate_rows = await db.execute(
            select(PrintQueueItem.archive_id, PrintQueueItem.plate_id).where(
                PrintQueueItem.printer_id == printer_id,
                PrintQueueItem.status == "printing",
                PrintQueueItem.archive_id.in_([a.id for a in active]),
            )
        )
        run_plates = {archive_id: plate for archive_id, plate in plate_rows.all() if plate is not None}

    logger = logging.getLogger(__name__)
    for archive in active:
        is_stale, reason = _is_active_archive_stale(archive, state)
        if not is_stale:
            continue
        logger.info(
            "[RECONCILE] Printer %s: synthesising missed PRINT COMPLETE for archive %s (%s) — %s",
            printer_id,
            archive.id,
            archive.filename,
            reason,
        )
        # Synthesised payload: minimal fields the on_print_complete chain
        # needs. `_reconciled` marker lets downstream code distinguish this
        # from a real MQTT-driven completion if it ever needs to (e.g. for
        # metrics / debug logging). raw_data is the live printer state so
        # the usage tracker can compare end-of-print remain% against the
        # captured start values.
        outcome = _reconciled_outcome(archive, state)
        payload = {
            "status": outcome,
            "filename": archive.filename,
            "subtask_name": archive.print_name or "",
            "subtask_id": archive.subtask_id or "",
            "raw_data": state.raw_data or {},
            "_reconciled": True,
        }
        if isinstance(archive, _RunOfArchive):
            # The archive it closes, which its names and printer may not find:
            # another printer's plate of it can have started since.
            payload["_reconciled_archive_id"] = archive.id
        if outcome != "aborted":
            # The printer's progress and layer are this job's, so a partial
            # run is charged what it printed rather than nothing.
            from backend.app.utils.printer_models import usage_progress

            run_progress = usage_progress(
                printer_manager.get_model(printer_id),
                state.progress,
                getattr(state, "layer_num", None),
                getattr(state, "total_layers", None),
            )
            if run_progress:
                payload["last_progress"] = run_progress
            if state.layer_num:
                payload["last_layer_num"] = state.layer_num
        if outcome == "failed":
            payload["hms_errors"] = [e.completion_payload() for e in state.hms_errors or []]
        if outcome == "completed":
            ended = _reconciled_end_time(archive, datetime.now(timezone.utc), run_plates.get(archive.id))
            if ended:
                payload["_reconciled_completed_at"] = ended
        try:
            await on_print_complete(printer_id, payload)
            reconciled += 1
        except Exception as e:
            # Catch-all: a reconciliation failure must not block the
            # printer's normal status flow. The archive stays in
            # ``status="printing"`` and the next reconnect retries.
            logger.warning(
                "[RECONCILE] on_print_complete synthesis failed for archive %s: %s",
                archive.id,
                e,
            )

    return reconciled


# #2547: clearance left between the nozzle and the top of the print when the
# plate is commanded back into camera framing. The nozzle is parked away from
# the part by then, so this is belt-and-braces against a max_z_height that
# under-reports (e.g. a slicer that excludes a final Z hop).
_PLATE_RESTORE_CLEARANCE_MM = 10.0
# Feedrate for both moves. F600 is exactly what Bambu's own end G-code uses on
# this axis, so it is a proven-safe speed for the full travel.
_PLATE_RESTORE_FEEDRATE = 600
# Time allowed for the plate to reach the restored position before the camera
# grab. Sized for the ~100 mm the stock end G-code drops on X1/P1 at F600
# (10 mm/s); most H2 and P2 end G-code drops less, or not at all.
_PLATE_RESTORE_SETTLE_SECONDS = 12.0
# How long `_background_finish_photo` waits for this producer. Must cover the
# settle window plus a worst-case RTSP grab (15s), and stay below the
# notification path's own photo wait so a slow producer degrades to a
# photo-less notification rather than a missed one. The chamber light's
# snapshot delay (#1655) spends from the spare 8 seconds, which is why
# camera_light.MAX_DELAY_SECONDS stays below it.
_FINISH_PHOTO_PRODUCER_WAIT_SECONDS = _PLATE_RESTORE_SETTLE_SECONDS + 23.0


def _completion_print_keys(printer_id: int, filename: str, subtask_name: str) -> list[tuple[int, str]]:
    """The ``_active_prints`` keys a finished print may be registered under.

    Matching how they were registered in on_print_start. Shared by
    ``on_print_complete`` and the finish-photo plate restore (#3240), which has
    to find the same binding.
    """
    possible_keys = []

    # Try subtask_name variations first (most reliable for matching)
    if subtask_name:
        possible_keys.append((printer_id, f"{subtask_name}.3mf"))
        possible_keys.append((printer_id, f"{subtask_name}.gcode.3mf"))
        possible_keys.append((printer_id, subtask_name))

    # Try filename variations
    if filename:
        # Extract just the filename if it's a path
        fname = filename.split("/")[-1] if "/" in filename else filename

        if fname.endswith(".3mf"):
            possible_keys.append((printer_id, fname))
        elif fname.endswith(".gcode"):
            base_name = fname.rsplit(".", 1)[0]
            possible_keys.append((printer_id, f"{base_name}.gcode.3mf"))
            possible_keys.append((printer_id, f"{base_name}.3mf"))
            possible_keys.append((printer_id, fname))
        else:
            possible_keys.append((printer_id, f"{fname}.gcode.3mf"))
            possible_keys.append((printer_id, f"{fname}.3mf"))
            possible_keys.append((printer_id, fname))

        # Also try full path versions
        if filename.endswith(".3mf"):
            possible_keys.append((printer_id, filename))
        elif filename.endswith(".gcode"):
            base_name = filename.rsplit(".", 1)[0]
            possible_keys.append((printer_id, f"{base_name}.3mf"))
            possible_keys.append((printer_id, filename))
        else:
            possible_keys.append((printer_id, f"{filename}.3mf"))
            possible_keys.append((printer_id, filename))
    return possible_keys


def _archive_name_forms(archive) -> set[str]:
    """The names an archive could be echoed back as, in normalised form (#3240).

    Its print name, and its filename with and without the 3MF extension.
    """
    forms = set()
    if archive.print_name:
        forms.add(_normalise_subtask_name(archive.print_name))
    if archive.filename:
        forms.add(_normalise_subtask_name(archive.filename))
        for suffix in (".gcode.3mf", ".3mf"):
            if archive.filename.lower().endswith(suffix):
                forms.add(_normalise_subtask_name(archive.filename[: -len(suffix)]))
    forms.discard("")
    return forms


def _bound_print(printer_id: int, data: dict) -> tuple[int | None, int | None]:
    """The archive and plate Bambuddy bound to the print ending on ``printer_id`` (#3240).

    Read from ``_active_prints`` with the keys ``on_print_complete`` tries, and
    from the plate recorded when the job was dispatched. Neither is touched:
    ``on_print_complete`` pops both, which is why the finish-photo producer
    calls this before its first await, while they are still there.

    ``(None, None)`` for a print Bambuddy did not bind -- one it failed to
    archive, or that it only knows by a name -- and on any error: the producer
    calls this before the ``try`` that always releases the photo consumer, so
    it must not raise.
    """
    try:
        keys = _completion_print_keys(printer_id, str(data.get("filename") or ""), str(data.get("subtask_name") or ""))
        archive_id = next((_active_prints[key] for key in keys if key in _active_prints), None)
        if archive_id is None:
            return None, None
        return archive_id, _print_plate_ids.get((printer_id, archive_id))
    except Exception:
        logging.getLogger(__name__).debug("Could not read the print binding for printer %s", printer_id, exc_info=True)
        return None, None


class PlateHeights(NamedTuple):
    """Where the finished print is, and where its end G-code left the plate (#2547)."""

    print_top: float
    """The plate's ``max_z_height``: the Z the toolhead sat at for the last layer."""
    end_z: float
    """The last Z the end G-code moved to: where the plate is now, and where it is parked back to."""


async def _plate_heights_for_current_print(
    printer_id: int,
    data: dict,
    logger,
    archive_id: int | None,
    plate_id: int | None = None,
) -> PlateHeights | None:
    """Heights of the print that just finished on ``printer_id``, or None (#2547).

    These numbers become the targets of real Z moves, so every step here refuses
    rather than guesses. Both have to be known: without the end Z there is no
    position to park the plate back to that the printer's own G-code chose, and
    the firmware won't stop a made-up one at the travel limit (#2579). A height belonging to some *other* print is the one
    failure that could drive the nozzle into the model: 20 mm carried onto a
    200 mm print would command the plate up through the part.

    Three independent things therefore have to agree before a height is
    returned:

    1. **Binding.** ``archive_id`` is the archive Bambuddy bound to this print
       when it started (see ``_bound_print``), never one found by name. A name
       is not an identity: every plate of a multi-plate file shares one, and a
       reprint reuses its archive row, so the newest archive with the right
       name can be another plate of the same file. Support bundles show the
       old name lookup doing exactly that (archive 288 for a print bound to
       169, 313 layers against 125), stopped only by the layer check below.
       No binding, no move.
    2. **Identity.** The bound archive's name still has to be the finished
       print's ``subtask_name``, compared in ``_normalise_subtask_name`` form
       because the printer echoes spaces as underscores (#3240). Exact: not a
       substring, and not the completion check's tolerance for a truncated
       echo.
    3. **Corroboration.** The archive's layer count (parsed from the 3MF) has to
       match the layer count the printer itself reported over MQTT for the print
       that just ended. These come from genuinely different sources, so a
       mismatch means the row is not this print, whatever its name says.

    ``plate_id`` is the plate the job was dispatched with; a reprint of one
    plate of a multi-plate file reuses the archive row without updating its
    ``plate_id``. ``completed`` is accepted alongside ``printing`` only because
    ``on_print_complete`` may already have flipped the status by the time we
    run.
    """
    subtask_name = (data.get("subtask_name") or "").strip()
    if not subtask_name:
        # Nothing to identify the print by — refuse rather than fall back to
        # "whatever ran last on this printer".
        logger.info("[PLATE-RESTORE] printer %s: print has no name to match on — skipping", printer_id)
        return None
    if archive_id is None:
        logger.info(
            "[PLATE-RESTORE] printer %s: %r is not bound to an archive — skipping",
            printer_id,
            subtask_name,
        )
        return None

    try:
        from backend.app.models.archive import PrintArchive
        from backend.app.utils.threemf_tools import extract_end_z_from_3mf, extract_max_z_height_from_3mf

        async with async_session() as db:
            result = await db.execute(
                select(PrintArchive).where(
                    PrintArchive.id == archive_id,
                    PrintArchive.printer_id == printer_id,
                    PrintArchive.status.in_(("printing", "completed")),
                    PrintArchive.deleted_at.is_(None),
                )
            )
            archive = result.scalar_one_or_none()
        if archive is None or not archive.file_path:
            logger.info("[PLATE-RESTORE] printer %s: archive %s has no usable file — skipping", printer_id, archive_id)
            return None
        if _normalise_subtask_name(subtask_name) not in _archive_name_forms(archive):
            logger.warning(
                "[PLATE-RESTORE] printer %s: archive %s is not named %r — refusing to move the plate",
                printer_id,
                archive_id,
                subtask_name,
            )
            return None

        client = printer_manager.get_client(printer_id)
        reported_layers = getattr(getattr(client, "state", None), "total_layers", None)
        if reported_layers and archive.total_layers and reported_layers != archive.total_layers:
            logger.warning(
                "[PLATE-RESTORE] printer %s: archive %s says %s layers but the printer reported %s "
                "— refusing to move the plate on a height that may not be this print's",
                printer_id,
                archive.id,
                archive.total_layers,
                reported_layers,
            )
            return None

        # Stored relative to the data directory, like every other archive path
        # (#3240: this read a `data_dir` setting that does not exist).
        path = app_settings.base_dir / archive.file_path
        plate = plate_id or archive.plate_id or 1
        print_top = await asyncio.to_thread(extract_max_z_height_from_3mf, path, plate)
        if print_top is None:
            return None
        end_z = await asyncio.to_thread(extract_end_z_from_3mf, path, plate)
        if end_z is None:
            logger.info(
                "[PLATE-RESTORE] printer %s: archive %s has no end G-code position to park at — skipping",
                printer_id,
                archive_id,
            )
            return None
        return PlateHeights(print_top, end_z)
    except Exception as e:
        logger.debug("[PLATE-RESTORE] printer %s: no usable print height: %s", printer_id, e)
        return None


async def _restore_plate_for_finish_photo(printer_id: int, max_z_height: float, logger) -> bool:
    """Raise the plate back into camera framing before the finish photo (#2547).

    On X1/P1/A1 Bambu's end G-code drops the plate ~100 mm as the last thing it
    does, so by the time ``gcode_state`` reaches FINISH the finished print sits
    far below the camera's natural framing — the complaint behind #1145, #1397
    and #1565. This commands an absolute ``G1 Z`` back to just above the last
    printed layer. Whether that is needed at all is ``_raise_plate_for_finish_photo``'s
    call: plenty of end G-code (H2C, tall prints anywhere) leaves the plate in
    view already.

    Absolute, not relative, is the whole safety argument. ``max_z_height +
    clearance`` is a height the toolhead was physically at seconds earlier, so
    it is inside the travel limits by construction and leaves the nozzle above
    the part. It is also unambiguous across model families: Z is the
    nozzle-to-bed gap whether the bed moves (X1/P1/H2) or the toolhead does
    (A1), so unlike the relative bed-jog path (#1334) there is no sign to get
    wrong. ``M211`` is never touched — see the bed-jog docstring for why
    (#2579).

    Returns True if the move was sent and waited out, False if it was skipped.
    """
    client = printer_manager.get_client(printer_id)
    if client is None:
        return False

    # Re-read state immediately before commanding motion. If the queue has
    # already started the next print, the printer is no longer ours to move.
    state = getattr(client, "state", None)
    if state is None or state.state != "FINISH":
        logger.info(
            "[PLATE-RESTORE] printer %s is in state %s, not FINISH — skipping",
            printer_id,
            getattr(state, "state", "unknown"),
        )
        return False

    target_z = max_z_height + _PLATE_RESTORE_CLEARANCE_MM
    if not client.send_gcode(f"G90\nG1 Z{target_z:.2f} F{_PLATE_RESTORE_FEEDRATE}"):
        logger.warning("[PLATE-RESTORE] printer %s: send failed — capturing where it is", printer_id)
        return False

    logger.info(
        "[PLATE-RESTORE] printer %s: plate to Z%.2f (print top %.2f + %.1f clearance), settling %.0fs",
        printer_id,
        target_z,
        max_z_height,
        _PLATE_RESTORE_CLEARANCE_MM,
        _PLATE_RESTORE_SETTLE_SECONDS,
    )
    await asyncio.sleep(_PLATE_RESTORE_SETTLE_SECONDS)
    return True


def _park_plate_after_finish_photo(printer_id: int, end_z: float, logger) -> None:
    """Put the plate back where the end G-code left it, after the finish photo (#2547).

    ``end_z`` is the last Z the print's own end G-code moved to, never a height
    worked out here. That is the safety argument: Bambu's templates keep their
    end moves inside each model's travel, and the firmware does not clamp
    G-code sent over MQTT (#2579). Parking at print top + 100 mm instead drove
    the plate of a 238 mm H2C print to the bottom of its travel, a move Bambu's
    own template had declined to make.
    Fire-and-forget: if it doesn't land, the plate is merely high, and the next
    print homes anyway.
    """
    client = printer_manager.get_client(printer_id)
    state = getattr(client, "state", None) if client else None
    if client is None or state is None or state.state != "FINISH":
        return
    client.send_gcode(f"G90\nG1 Z{end_z:.2f} F{_PLATE_RESTORE_FEEDRATE}")
    logger.info("[PLATE-RESTORE] printer %s: plate back to the end G-code's Z%.2f", printer_id, end_z)


async def _raise_plate_for_finish_photo(
    printer_id: int, data: dict, logger, archive_id: int | None, plate_id: int | None
) -> float | None:
    """Raise the plate into view for the finish photo if it needs it (#2547).

    Returns the Z to park the plate back to once the photo is taken, or None
    when the plate wasn't moved. It needs moving only when the end G-code
    left it lower than the restore height; when it is already at or above it
    (the H2C end G-code puts it back 2 mm under the nozzle), raising would be
    a move away from the camera.
    """
    heights = await _plate_heights_for_current_print(printer_id, data, logger, archive_id, plate_id)
    if heights is None:
        logger.info("[PLATE-RESTORE] printer %s: print height unknown — capturing without restore", printer_id)
        return None
    if heights.end_z <= heights.print_top + _PLATE_RESTORE_CLEARANCE_MM:
        logger.info(
            "[PLATE-RESTORE] printer %s: end G-code left the plate at Z%.2f (print top %.2f) — already in view",
            printer_id,
            heights.end_z,
            heights.print_top,
        )
        return None
    if await _plate_restore_is_blocked_by_queue(printer_id):
        logger.info("[PLATE-RESTORE] printer %s has queued work — skipping plate restore", printer_id)
        return None
    if await _restore_plate_for_finish_photo(printer_id, heights.print_top, logger):
        return heights.end_z
    return None


async def _plate_restore_is_blocked_by_queue(printer_id: int) -> bool:
    """True if a queue item is about to take this printer (#2547).

    The scheduler dispatches the next job the moment a print completes, and a
    plate move interleaved with a print start is not a race worth having. The
    state re-check in ``_restore_plate_for_finish_photo`` closes the tail of
    this window; this closes the head of it.
    """
    try:
        from backend.app.models.print_queue import PrintQueueItem

        async with async_session() as db:
            result = await db.execute(
                select(PrintQueueItem.id)
                .where(
                    PrintQueueItem.printer_id == printer_id,
                    PrintQueueItem.status.in_(("pending", "printing")),
                )
                .limit(1)
            )
            return result.scalar_one_or_none() is not None
    except Exception as e:
        # Fail closed: if we can't tell, don't move the plate.
        logging.getLogger(__name__).debug(
            "[PLATE-RESTORE] queue check failed for printer %s: %s — skipping restore", printer_id, e
        )
        return True


async def on_finish_photo_moment(printer_id: int, data: dict):
    """Pre-capture a finish photo when the printer enters stage 22 / FINISH (#1721).

    Fires either at the stage-22 ("Filament unloading") edge — toolhead
    parked, bed not yet dropped, optimal framing — or as a FINISH-state
    fallback for prints that skip stage 22 (cancel, external-spool-only,
    HMS halt, firmware variants). Grabs one frame via the same
    external-camera / RTSP path the post-completion fallback uses, stores
    the JPEG bytes in ``_stage22_finish_frames[printer_id]``, and lets
    ``_background_finish_photo`` consume the cached bytes when it runs.

    Replaces the #1397 "force timelapse on at dispatch" mechanism, which
    caused per-layer nozzle parking on slicer profiles with Timelapse Type
    set to Smooth (#1721). No force-on now means the user's explicit
    timelapse=off in the slicer send dialog is respected.
    """
    logger = logging.getLogger(__name__)
    trigger = data.get("trigger", "unknown")
    timelapse_was_active = bool(data.get("timelapse_was_active"))
    logger.info(
        "[FINISH-PHOTO-MOMENT] printer=%s trigger=%s timelapse_active=%s",
        printer_id,
        trigger,
        timelapse_was_active,
    )

    # If a timelapse is actively recording, skip the pre-capture — the
    # post-completion path will extract the last frame from the recorded
    # video, which still provides the best framing (toolhead parked,
    # before bed drop) without the per-layer parking side effects.
    if timelapse_was_active:
        logger.info(
            "[FINISH-PHOTO-MOMENT] timelapse active for printer %s — skipping pre-capture (last-frame extraction will run post-completion)",
            printer_id,
        )
        return

    # #1790: register the producer-done event BEFORE the first await so the
    # consumer in `_background_finish_photo` — which is dispatched back-to-back
    # with us on the FINISH-state fallback path — sees it as soon as it polls.
    # The `finally` below guarantees `set()` runs on every exit, including
    # early returns and exceptions, so the consumer's bounded wait can't hang.
    producer_done = asyncio.Event()
    _stage22_finish_in_flight[printer_id] = producer_done

    # #3240: also before the first await. On the FINISH-state path
    # `on_print_complete` is dispatched right behind us and pops both the
    # print's archive binding and its plate; read here, they are still there.
    bound_archive_id, bound_plate_id = _bound_print(printer_id, data)

    # #2547: the Z to park the plate back to, set once the plate has actually
    # been raised, and read by the `finally` below. Declared out here so a
    # failure anywhere after the move — a camera timeout, a DB error — still
    # lowers the plate again.
    park_z: float | None = None

    try:
        async with async_session() as db:
            from backend.app.api.routes.settings import get_setting
            from backend.app.models.printer import Printer

            capture_setting = await get_setting(db, "capture_finish_photo")
            if capture_setting is not None and capture_setting.lower() != "true":
                logger.info("[FINISH-PHOTO-MOMENT] capture_finish_photo disabled — skipping pre-capture")
                return

            restore_setting = await get_setting(db, "finish_photo_restore_plate")
            restore_plate_enabled = restore_setting is None or restore_setting.lower() == "true"

            result = await db.execute(select(Printer).where(Printer.id == printer_id))
            printer = result.scalar_one_or_none()
            if printer is None:
                logger.warning(
                    "[FINISH-PHOTO-MOMENT] printer %s not found in DB",
                    printer_id,
                )
                return

        frame_bytes: bytes | None = None
        # #2708: the banked frame arrives already rotated — it comes from
        # `_capture_snapshot_for_notification`, which rotates before returning.
        # Every other source below is a raw grab. Tracking which lets us store
        # exactly one rotation in `_stage22_finish_frames` either way.
        frame_already_rotated = False

        # On the FINISH-state path the End G-code has already run, and two very
        # different situations arrive here needing opposite answers.
        #
        # #1867: if Bambuddy injected End G-code into this print, a SwapMod
        # snippet may have ejected the plate — the scene in front of the camera
        # is no longer the finished print, and no amount of moving the plate
        # brings it back. Use the banked in-print frame instead.
        #
        # #2547: otherwise the print is still sitting there — on X1/P1/A1 ~100 mm
        # lower than the camera frames well — and the toolhead is parked out of
        # the way. That is the *best* moment available on firmware that never emits
        # stage 22 (H2C, A1 Mini) — so capture live, after putting the plate
        # back. Preferring the bank here unconditionally, as this code used to,
        # is what shipped a mid-print photo with the toolhead over the part.
        if trigger == "finish_state" and print_dispatch_context.end_gcode_injected(printer_id):
            banked = _inprint_frame_bank.get(printer_id)
            if banked:
                frame_bytes = banked
                frame_already_rotated = True
                logger.info(
                    "[FINISH-PHOTO-MOMENT] End G-code was injected — using banked in-print "
                    "frame (%d bytes) instead of a post-swap live grab",
                    len(banked),
                )
            else:
                logger.warning(
                    "[FINISH-PHOTO-MOMENT] End G-code was injected for printer %s but the "
                    "in-print bank is empty — falling back to a live grab, which may show a "
                    "swapped or empty plate",
                    printer_id,
                )

        # `park_z` is set only once the plate is actually up, because the
        # `finally` reads it to decide whether it owes a move back down.
        #
        # Never on a print whose End G-code Bambuddy injected, even when the bank
        # came up empty above: that machine may have just ejected its plate, and
        # driving Z into whatever a swap mechanism is doing is not a risk worth
        # taking for a photo of a bed we already know may be bare.
        if (
            frame_bytes is None
            and trigger == "finish_state"
            and restore_plate_enabled
            and not print_dispatch_context.end_gcode_injected(printer_id)
        ):
            park_z = await _raise_plate_for_finish_photo(printer_id, data, logger, bound_archive_id, bound_plate_id)

        # Chamber light for the live capture below (#1655). The banked frame
        # above was taken without it, like every in-print bank.
        async with camera_light(printer if frame_bytes is None else None):
            if frame_bytes is None and printer.external_camera_enabled and printer.external_camera_url:
                from backend.app.api.routes.camera import live_frame_for_capture
                from backend.app.services.external_camera import capture_frame

                # #2707: this used to collide with the live view and fail, which is
                # how finish-photo notifications went out with no image attached.
                # Leaving frame_bytes None keeps the rest of the fallback chain.
                defer, buffered = live_frame_for_capture(printer_id)
                if defer:
                    frame_bytes = buffered
                else:
                    frame_bytes = await capture_frame(
                        printer.external_camera_url,
                        printer.external_camera_type or "mjpeg",
                        snapshot_url=printer.external_camera_snapshot_url,
                    )
                if frame_bytes:
                    logger.info(
                        "[FINISH-PHOTO-MOMENT] captured external-camera frame (%d bytes)",
                        len(frame_bytes),
                    )
            elif frame_bytes is None:
                from backend.app.api.routes.camera import wait_for_live_frame

                # While a live view starts, its first frame rather than a second
                # camera connection, which would leave the view blank (#4063).
                streaming, buffered = await wait_for_live_frame(printer_id)
                if buffered:
                    frame_bytes = buffered
                    logger.info(
                        "[FINISH-PHOTO-MOMENT] used buffered RTSP frame (%d bytes)",
                        len(frame_bytes),
                    )
                elif streaming:
                    logger.info("[FINISH-PHOTO-MOMENT] live view has no frame yet; not opening a second connection")
                else:
                    from backend.app.services.camera import capture_camera_frame_bytes

                    frame_bytes = await capture_camera_frame_bytes(
                        ip_address=printer.ip_address,
                        access_code=printer.access_code,
                        model=printer.model,
                        timeout=15,
                    )
                    if frame_bytes:
                        logger.info(
                            "[FINISH-PHOTO-MOMENT] captured RTSP frame (%d bytes)",
                            len(frame_bytes),
                        )

        if frame_bytes:
            if not frame_already_rotated:
                frame_bytes = _apply_camera_rotation(frame_bytes, printer, logger)
            _stage22_finish_frames[printer_id] = frame_bytes
        else:
            logger.warning(
                "[FINISH-PHOTO-MOMENT] no frame captured for printer %s — post-completion fallback will retry",
                printer_id,
            )

    except Exception as e:
        logger.warning(
            "[FINISH-PHOTO-MOMENT] pre-capture failed for printer %s: %s",
            printer_id,
            e,
        )
    finally:
        # #2547: we raised the plate, so we own lowering it — including when the
        # capture above failed or threw partway through.
        if park_z is not None:
            try:
                _park_plate_after_finish_photo(printer_id, park_z, logger)
            except Exception as e:
                logger.warning("[PLATE-RESTORE] printer %s: could not lower plate: %s", printer_id, e)
        # #1790: always unblock the consumer's bounded wait — whether we stored
        # a frame, gave up, or hit an exception. Local ref means cleanup of the
        # dict entry by the consumer doesn't affect signalling.
        producer_done.set()


def _subtask_name_from_filename(filename: str) -> str:
    """Recover the subtask name a print command would have carried for *filename*.

    The dispatcher derives the printer-facing subtask name from the archive's
    file name, so stripping the extensions back off gives the value MQTT echoes
    on completion. Only the two extensions Bambuddy actually stores are removed,
    and in the order they nest (``.gcode.3mf``), so a model whose own name
    contains a dot -- ``My.Model.3mf`` -- keeps it.
    """
    name = PurePosixPath(filename).name
    for suffix in (".3mf", ".gcode"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    return name


def _subtask_is_the_file(subtask_name: str, filename: str) -> bool:
    """Whether the subtask name is the printed 3MF's own file name.

    A print started from the printer's screen reports the same full name, with
    its extension, as both subtask and file (#3009). A dispatched print reports
    a bare subtask name; one that merely ends in ".3mf" can be a model named
    that, whose file is ``Foo.3mf.gcode.3mf``, so it does not count.
    """
    if not subtask_name or not subtask_name.lower().endswith(".3mf"):
        return False
    return PurePosixPath((filename or "").split("://", 1)[-1]).name == subtask_name


# How the printer marks a subtask name it had to cut short. Observed on real
# hardware at ~100 characters, but the cut-off is not a fixed character count
# (a name with multibyte characters came back at 98), so match the marker
# rather than a length.
_SUBTASK_TRUNCATION_MARKER = "..."
# Anything the printer may echo back as an underscore (#4109).
_SUBTASK_SYMBOL = re.compile(r"[^\w.]")


def _normalise_subtask_name(name: str) -> str:
    """Canonical form for comparing a dispatched name against MQTT's echo.

    The printer does not echo the name back verbatim: it substitutes
    underscores for spaces. ``H2D_Carbon_Filter_(V2)_Body & Solid Lid`` is
    dispatched and ``H2D_Carbon_Filter_(V2)_Body_&_Solid_Lid`` comes back.

    The 3MF lookup in this module has always known that -- it builds
    space-to-underscore variants of every candidate filename, and its
    directory search normalises both sides before comparing. This exists so
    the completion check reads the same rule from the same place instead of
    growing its own, which is exactly how it came to disagree (#2829).

    A space at either end is substituted too: ``Part .gcode.3mf`` is
    dispatched as ``Part `` and echoed as ``Part_``. Underscores at the ends
    are dropped after the substitution so both sides agree (#3241).

    Spaces are not the only thing it substitutes: ``Cone!`` comes back as
    ``Cone_`` and ``C@!e#`` as ``C__e_``, while ``$``, ``-`` and ``(`` come
    back unchanged (#4109). Which symbols a firmware swaps is not documented,
    so every symbol counts as an underscore here. Letters, digits and dots
    stay as they are; the dots keep the ``...`` truncation marker intact.
    """
    return _SUBTASK_SYMBOL.sub("_", name.strip()).strip("_").casefold()


def _3mf_files_for_print(paths: list[str], search_term: str) -> list[str]:
    """The 3MF files of the printer's folder listings that are this print's.

    A file of the print's own name wins, in whichever folder. Only without one
    is a file that merely contains the name taken, and then only when it is
    the one such file: "Cube_large.3mf" is not "Cube"'s file, and of several
    candidates none can be told apart. Paths keep the listings' order.
    """
    threemf = [path for path in paths if path.lower().endswith(".3mf")]
    exact = [path for path in threemf if _subtask_names_match(_subtask_name_from_filename(path), search_term)]
    if exact:
        return exact
    term = _normalise_subtask_name(search_term)
    partial = [path for path in threemf if term in _normalise_subtask_name(PurePosixPath(path).name)]
    if len(partial) > 1:
        logging.getLogger(__name__).info(
            "Several 3MF files contain %r and none is named for it: %s", search_term, partial
        )
        return []
    return partial


def _subtask_names_match(expected: str, observed: str) -> bool:
    """Whether two subtask names describe the same print.

    Beyond the space/underscore substitution, the printer truncates long names
    and marks the cut with ``...``. A truncated echo has to count as a match or
    every print with a long name strands its queue item the same way.
    """
    expected_n = _normalise_subtask_name(expected)
    observed_n = _normalise_subtask_name(observed)
    if expected_n == observed_n:
        return True

    # Either side can be the truncated one: the printer truncates what it
    # echoes, and an archive whose own filename was recorded from a previous
    # truncated echo carries the marker too.
    for full, cut in ((expected_n, observed_n), (observed_n, expected_n)):
        if not cut.endswith(_SUBTASK_TRUNCATION_MARKER):
            continue
        # The full side has lost its edge underscores; a cut that lands right
        # after one keeps it, so drop it here too (#3241). Nothing left before
        # the marker is no evidence of anything, and must not match every name.
        kept = cut[: -len(_SUBTASK_TRUNCATION_MARKER)].rstrip("_")
        if kept and full.startswith(kept):
            return True
    return False


def _dispatched_name_matches_echo(expected: str, observed: str) -> bool:
    """Whether the printer's subtask echo is the name a print was dispatched as.

    A dispatched print is echoed under its bare name at start, but a printer
    that picks a print back up -- Bambuddy reconnecting to a print already
    running, or an A1 mini resuming after power-loss recovery -- can report the
    file name with its extension instead (#3485). The echo is tried both as it
    came and with the extensions stripped; the raw form still has to count, so
    a model named ``Foo.3mf`` (file ``Foo.3mf.gcode.3mf``) keeps matching.
    """
    return _subtask_names_match(expected, observed) or _subtask_names_match(
        expected, _subtask_name_from_filename(observed)
    )


async def _queue_item_dispatched_name(db, item) -> str:
    """The subtask name *item* was dispatched under, or "" when unknowable.

    A row with no archive, or an archive with no file name, is unverifiable
    rather than wrong; every caller answers that with its permissive branch.
    """
    if item.archive_id is None:
        return ""

    from backend.app.models.archive import PrintArchive

    archive = await db.get(PrintArchive, item.archive_id)
    if archive is None or not archive.filename:
        return ""
    return _subtask_name_from_filename(archive.filename)


async def _completion_belongs_to_queue_item(db, item, data: dict) -> bool:
    """Whether this completion event is plausibly about *item*'s print.

    The caller finds its queue row by printer and ``status='printing'`` alone,
    which is all a completion event gives it -- there is no run identifier in
    the MQTT payload to match on. That makes the lookup indiscriminate: any
    completion delivered for this printer closes whichever row happens to be
    printing, however unrelated. Comparing the subtask name against the archive
    the row was dispatched with costs one primary-key load and rules that out.

    Deliberately permissive: it answers False only on a positive disagreement
    between two names we actually have. A row with no archive, an archive with
    no file name, or an event with no subtask name is unverifiable rather than
    wrong, and refusing those would strand the item in ``printing`` and wedge
    the printer's queue -- a worse failure than the one being prevented.
    """
    observed = (data.get("subtask_name") or "").strip()
    if not observed or item.archive_id is None:
        return True

    from backend.app.models.archive import PrintArchive

    archive = await db.get(PrintArchive, item.archive_id)
    if archive is None or not archive.filename:
        return True

    expected = _subtask_name_from_filename(archive.filename)
    if not expected or _dispatched_name_matches_echo(expected, observed):
        return True

    logging.getLogger(__name__).warning(
        "Ignoring print completion for queue item %s: it was dispatched as %r "
        "(archive %s, %s) but the completion reports subtask %r. Leaving the item "
        "printing rather than closing a run this event is not about.",
        item.id,
        expected,
        archive.id,
        archive.filename,
        observed,
    )
    return False


async def _finishing_job_clears_plate(printer_id: int, data: dict) -> bool:
    """Whether the queue job this completion closes clears its own plate (#3576).

    Lifting the plate-clear gate is a safety relaxation, so unlike the
    permissive ``_completion_belongs_to_queue_item`` this needs a positive name
    match: an empty subtask name, a row without archive or an archive without
    file name cannot be verified and keep the gate. Fail-safe False.
    """
    try:
        from backend.app.models.print_queue import PrintQueueItem

        async with async_session() as db:
            result = await db.execute(
                select(PrintQueueItem)
                .where(PrintQueueItem.printer_id == printer_id)
                .where(PrintQueueItem.status == "printing")
            )
            printing_items = list(result.scalars().all())
            if len(printing_items) != 1:
                return False
            item = printing_items[0]
            if not item.clears_plate:
                return False
            reconciled_id = data.get("_reconciled_archive_id")
            if reconciled_id is not None:
                # The archive id is a stronger match than the name (reconciled payloads carry
                # archive.print_name, which need not equal the file stem).
                return item.archive_id == reconciled_id
            observed = (data.get("subtask_name") or "").strip()
            expected = await _queue_item_dispatched_name(db, item)
            if not observed or not expected:
                return False
            return _dispatched_name_matches_echo(expected, observed)
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Could not tell whether the job on printer %s clears its plate: %s", printer_id, e
        )
        return False


async def _job_skips_plate_confirmation(printer_id: int) -> bool:
    """A job that clears its own plate lifts the confirmation only where the setting would ask for it (#3576)."""
    # True only for a printer that follows the app setting, and only when that asks;
    # a printer with its own setting (#2860) decides on its own.
    try:
        from backend.app.services.print_scheduler import finish_needs_plate_confirmation, load_plate_clear_policy

        async with async_session() as db:
            override, require_plate_clear = await load_plate_clear_policy(db, printer_id)
        return finish_needs_plate_confirmation(override, require_plate_clear) and not finish_needs_plate_confirmation(
            override, require_plate_clear, job_clears_plate=True
        )
    except Exception as e:
        logging.getLogger(__name__).warning("Could not read the plate-clear policy of printer %s: %s", printer_id, e)
        return False


async def _recover_fallback_from_cache_before_eviction(printer_id: int, data: dict) -> None:
    """Spend the 3MF download cache on a still-empty fallback archive.

    ``on_print_complete`` drops the cache as its first act, which deletes the
    file. If the cover endpoint (or anything else) pulled the 3MF while the
    print ran and the archive never got one, this is the last moment those bytes
    exist (#2957).
    """
    logger = logging.getLogger(__name__)
    names = [
        n
        for n in (data.get("filename"), data.get("subtask_name"), (data.get("raw_data") or {}).get("subtask_name"))
        if n
    ]
    for name in names:
        try:
            cached = get_cached_3mf(printer_id, name)
            # The print has ended: its completion prices the archive, so no
            # print-start estimate is scheduled to race it.
            if cached and await try_recover_fallback_archive(printer_id, name, cached, price=False):
                return
        except Exception as e:
            logger.debug("[RECOVER] Pre-eviction recovery for %s failed: %s", name, e)


# Longest the print's end waits for its file to be deleted from the SD card
_SD_CLEANUP_BUDGET_SECONDS = 45.0


async def _cleanup_sd_card_after_print(
    printer_id: int, subtask_name: str | None, archive_id: int | None, logger
) -> None:
    """Delete a finished print's file from the printer's SD card."""
    # Cleanup: delete uploaded file from printer SD card to prevent phantom prints (Issue #374, #1542)
    # The print scheduler uploads files to the SD card root (/). Some printers (e.g. P1S, A1)
    # auto-start files found in root on power cycle, causing ghost prints.
    # Must run before the archive_id early-return so it executes even when archiving is disabled.
    try:
        if subtask_name:
            archive_filename: str | None = None
            async with async_session() as db:
                from backend.app.models.archive import PrintArchive
                from backend.app.models.printer import Printer

                result = await db.execute(select(Printer).where(Printer.id == printer_id))
                printer = result.scalar_one_or_none()
                if archive_id:
                    archive_row = await db.execute(select(PrintArchive.filename).where(PrintArchive.id == archive_id))
                    archive_filename = archive_row.scalar_one_or_none()

            if printer:
                from backend.app.services.bambu_ftp import DeleteResult, delete_file_async
                from backend.app.utils.filename import derive_remote_filename

                # Primary candidate: the exact path the dispatcher uploaded to
                # (derived from archive.filename via the same rule as upload).
                # Without it, a library row that ended up with a doubled
                # .gcode.3mf (#1542) leaves the real file behind because the
                # subtask_name + ext fallbacks below don't match what's on the
                # SD card. Fallbacks remain for archive-less prints (subtask
                # never resolved to an archive) and for older naming variants.
                candidate_paths: list[str] = []
                if archive_filename:
                    candidate_paths.append(f"/{derive_remote_filename(archive_filename)}")
                for ext in (".3mf", ".gcode"):
                    fallback = f"/{subtask_name}{ext}"
                    if fallback not in candidate_paths:
                        candidate_paths.append(fallback)

                # Three outcomes track across all candidates so the final log
                # line reflects what actually happened. The A1 in #1721 always
                # ends here with ``any_not_found=True`` and the others False
                # — its firmware auto-cleans the SD card before our cleanup
                # runs, every candidate FTP-DELE returns 550, and the old
                # code burned 3 retries × 2 s × 3 candidates per print
                # logging a misleading "may linger" WARNING on a successful
                # print.
                any_deleted = False
                any_real_failure = False
                any_not_found = False

                files_in_use = _sd_files_in_use(printer_manager.get_status(printer_id))

                for remote_path in candidate_paths:
                    if PurePosixPath(remote_path).name.lower() in files_in_use:
                        logger.info(
                            "SD card cleanup: keeping %s on printer %s, which is printing it now",
                            remote_path,
                            printer.name,
                        )
                        continue
                    # Retry only the FAILED case — 550 NOT_FOUND will never
                    # recover by waiting, so a "file isn't here" answer
                    # advances immediately to the next candidate without
                    # consuming the retry budget.
                    for attempt in range(1, 4):
                        try:
                            delete_result = await delete_file_async(
                                printer.ip_address,
                                printer.access_code,
                                remote_path,
                                printer_model=printer.model,
                            )
                        except Exception as e:
                            delete_result = DeleteResult.FAILED
                            logger.warning(
                                "SD card cleanup attempt %d/3 raised for %s: %s",
                                attempt,
                                remote_path,
                                e,
                            )

                        if delete_result == DeleteResult.DELETED:
                            any_deleted = True
                            logger.info("Deleted %s from printer %s SD card", remote_path, printer.name)
                            break
                        if delete_result == DeleteResult.NOT_FOUND:
                            any_not_found = True
                            break  # 550 will not recover; try next candidate
                        # FAILED: real error — retry with backoff, then give up
                        if attempt < 3:
                            await asyncio.sleep(2)
                        else:
                            any_real_failure = True
                            logger.warning(
                                "SD card cleanup failed after 3 attempts for %s "
                                "(network/auth/transient error — file may linger on SD card)",
                                remote_path,
                            )

                if not any_deleted and not any_real_failure and any_not_found:
                    # Every candidate said "not here." Either the printer
                    # firmware swept the SD card itself (common on A1) or the
                    # dispatcher's upload path doesn't match our candidate
                    # rule. Either way: nothing to clean up, no warning.
                    logger.debug(
                        "SD card cleanup: nothing to delete on %s — every candidate returned 550 "
                        "(printer likely self-cleaned)",
                        printer.name,
                    )
    except Exception as e:
        logger.warning("SD card file cleanup failed for printer %s: %s", printer_id, e)


@ends_own_camera_views(starts_print=False)
async def on_print_complete(printer_id: int, data: dict):
    """Handle print completion - update the archive status.

    The printer counts as printing until the print's usage is booked (or this
    ends), so the AMS remain% weight sync can't charge it a second time while
    the usage tracker works (WU-3). Marked before the first await.
    """
    from backend.app.services.plate_changer import clear_count_pending, mark_count_pending
    from backend.app.services.usage_tracker import done_completing, mark_completing

    mark_completing(printer_id)
    # The plate count is booked in there (#3575): the queue waits for it.
    mark_count_pending(printer_id)
    try:
        await _close_out_print(printer_id, data)
    finally:
        done_completing(printer_id)
        clear_count_pending(printer_id)
        # A spool's own preset held back for the slot that fed the print (#4037).
        try:
            from backend.app.services.tag_preset import send_held_after_print

            send_held_after_print(printer_id)
        except Exception:
            logging.getLogger(__name__).exception("Held spool presets not sent for printer %s", printer_id)
        # Slot weights held back while the print ran go out now, not on an
        # unrelated AMS change (slot_filament_weight).
        if slot_filament_weight.print_over(printer_id):
            try:
                await _rerun_slot_weights(printer_id)
            except Exception:
                logging.getLogger(__name__).exception("Slot weight re-run failed for printer %s", printer_id)


# After which prints the maintenance check runs: every print that ran counts
# towards a print or filament interval and adds print hours, whatever its
# outcome (#3086).
MAINTENANCE_CHECK_STATUSES = frozenset({"completed", "failed", "stopped", "aborted", "cancelled"})


async def _close_out_print(printer_id: int, data: dict):
    import time

    logger = logging.getLogger(__name__)
    start_time = time.time()

    def log_timing(section: str):
        elapsed = time.time() - start_time
        logger.info("[TIMING] %s: %.3fs elapsed", section, elapsed)

    logger.info("[CALLBACK] on_print_complete started for printer %s", printer_id)

    octoeverywhere_detection_service.reset_printer(printer_id)

    # A kill-switch stop sends its provider notification immediately. Keep the
    # task so the later notification path can await it and avoid a duplicate;
    # if that immediate attempt failed, the regular completion path retries.
    kill_switch_notification_task = _kill_switch_notification_tasks.pop(printer_id, None)

    # Last chance before the bytes go: if this print's archive is still an empty
    # fallback and something downloaded the 3MF while it ran, fill the archive in
    # now. The cover endpoint's copy lives in exactly this cache, and clearing it
    # below deletes the file (#2957).
    await _recover_fallback_from_cache_before_eviction(printer_id, data)

    # A pending cool-off retry has nothing left to recover for — the cache is
    # about to be dropped and the print is over.
    retry_task = _fallback_3mf_retry_tasks.pop(printer_id, None)
    if retry_task and not retry_task.done():
        retry_task.cancel()

    # Drop the 3MF download cache for this printer (#972). The print is over,
    # nothing else legitimately needs the bytes; keeping them would only risk
    # handing a stale file to the next print if it reuses the same name.
    clear_3mf_cache(printer_id)

    try:
        ws_data = {
            "status": data.get("status"),
            "filename": data.get("filename"),
            "subtask_name": data.get("subtask_name"),
            "timelapse_was_active": data.get("timelapse_was_active"),
        }
        await ws_manager.send_print_complete(printer_id, ws_data)
        log_timing("WebSocket send_print_complete")
    except Exception as e:
        logger.warning("[CALLBACK] WebSocket send_print_complete failed: %s", e)

    # Capture user info before clearing (needed for print log entry)
    _print_user_info = printer_manager.get_current_print_user(printer_id)

    # Clear current print user tracking (Issue #206)
    printer_manager.clear_current_print_user(printer_id)

    # If the user explicitly stopped this print from the queue UI the printer will
    # report "failed" or "aborted" via MQTT.  Override that to "cancelled" so the
    # correct "print stopped" notification/email is sent instead of a failure alert.
    _raw_status = data.get("status", "completed")
    if printer_id in _user_stopped_printers and _raw_status in ("failed", "aborted"):
        logger.info(
            "[CALLBACK] Overriding status '%s' -> 'cancelled' for printer %s (print was stopped from queue by user)",
            _raw_status,
            printer_id,
        )
        data = {**data, "status": "cancelled"}
    elif printer_id in _kill_switch_stopped and _raw_status in ("failed", "aborted"):
        logger.info(
            "[CALLBACK] Overriding status '%s' -> 'cancelled' for printer %s (stopped by the printer kill switch)",
            _raw_status,
            printer_id,
        )
        data = {**data, "status": "cancelled", "_kill_switch": True}
    _user_stopped_printers.discard(printer_id)
    _kill_switch_stopped.discard(printer_id)

    # Raise the plate-clear gate for queued dispatch (#961). Any terminal status
    # may have left material on the bed: a user can cancel ten hours into a
    # twelve-hour print, a printer can self-abort mid-job after a clog, and a
    # touchscreen-stop reports `aborted` rather than `cancelled` because
    # `_user_stopped_printers` is only populated when the user stops via the
    # Bambuddy queue UI. Earlier code raised the flag only for completed/failed,
    # which auto-dispatched the next queued print onto a fouled bed two seconds
    # after a touchscreen-abort (#1171). Persisted to DB so the gate survives
    # Auto Off power cycles and Bambuddy restarts.
    try:
        notify_live_activities.print_finished(printer_id, data)
    except Exception:
        logger.exception("Notify Live Activity completion hook failed for printer %s", printer_id)
    _final_status = data.get("status", "completed")
    # A successful job whose file clears its own plate leaves nothing to confirm (#3576);
    # a failure or cancel still raises the gate, and a printer set to always require it (#2860) still waits.
    _job_clears_plate = _final_status == "completed" and await _finishing_job_clears_plate(printer_id, data)
    if _final_status in ("completed", "failed", "aborted", "cancelled"):
        if _job_clears_plate and await _job_skips_plate_confirmation(printer_id):
            # (#3576) Dispatch clears the gate at start, so a gate that is up at a positively
            # matched flagged success was raised during this same run (e.g. by the printer's own
            # calibration run); this run's successful end cleared the plate.
            printer_manager.set_awaiting_plate_clear(printer_id, False)
        else:
            printer_manager.set_awaiting_plate_clear(printer_id, True)
    if _final_status == "completed":
        # A plate changer spent a plate on a finish nobody has to clear (#3575).
        # Counted here, before the queue row below leaves 'printing', so no queue
        # pass can dispatch on the old count; prints started outside Bambuddy count too.
        # Not for the printer's own calibration runs (pressure-advance line,
        # levelling): they complete too but never use a plate (#3575). Same rule
        # as the print-start skip; on any doubt the plate is counted (safe side).
        _internal = False
        try:
            _fn, _sub = data.get("filename") or "", data.get("subtask_name") or ""
            if is_internal_printer_job(_fn, _sub):
                if _fn.startswith("/usr/"):
                    _internal = True
                else:
                    async with async_session() as _db:
                        _internal = not await _dispatched_by_bambuddy(_db, printer_id, _fn, _sub)
        except Exception:
            logger.exception("internal-job check failed for printer %s; counting the plate", printer_id)
            _internal = False
        if _internal:
            clear_count_pending(printer_id)
        else:
            # A job that clears its own plate (#3576) swapped it, so it spent a plate
            # whatever the printer's plate-clear setting says, even where the
            # confirmation is still asked for.
            await consume_auto_cleared_plate(printer_id, job_clears_plate=_job_clears_plate)

    # MQTT relay - publish print complete
    try:
        printer_info = printer_manager.get_printer(printer_id)
        if printer_info:
            await mqtt_relay.on_print_complete(
                printer_id,
                printer_info.name,
                printer_info.serial_number,
                data.get("filename", ""),
                data.get("subtask_name", ""),
                data.get("status", "completed"),
            )
    except Exception:
        pass  # Don't fail print complete callback if MQTT fails

    filename = data.get("filename", "")
    subtask_name = data.get("subtask_name", "")

    if not filename and not subtask_name:
        # Which print ended can't be told: the printer reported no name since
        # Bambuddy started (a print that failed while preparing, a calibration).
        # Charge nothing, but close the print session, which otherwise kept the
        # AMS weight sync off until the next print (AS-5). A print archived as
        # running is closed and charged by the reconnect reconcile.
        logger.warning("Print complete without filename or subtask_name")
        try:
            from backend.app.services.usage_tracker import discard_session

            async with async_session() as db:
                await discard_session(db, printer_id)
        except Exception as e:
            logger.warning("Failed to clear print session for printer %s: %s", printer_id, e)
        return

    logger.info("Print complete - filename: %s, subtask: %s, status: %s", filename, subtask_name, data.get("status"))

    # Build list of possible keys to try (matching how they were registered in on_print_start)
    possible_keys = _completion_print_keys(printer_id, filename, subtask_name)

    # Find the archive for this print
    logger.info("Looking for archive in _active_prints, keys to try: %s...", possible_keys[:5])
    logger.info("Current _active_prints: %s", list(_active_prints.keys()))
    archive_id = None
    for key in possible_keys:
        archive_id = _active_prints.pop(key, None)
        if archive_id:
            _owned_print_archive_ids.discard(archive_id)
            logger.info("Found archive %s with key %s", archive_id, key)
            # Also clean up the printer's other keys pointing to this archive;
            # another printer's are a plate of it still printing there.
            keys_to_remove = [k for k, v in _active_prints.items() if v == archive_id and k[0] == printer_id]
            for k in keys_to_remove:
                _active_prints.pop(k, None)
            break
    # The archive bound when the print started, before the name search below.
    # Only this one may give the finish-photo plate restore a height (#3240):
    # the search matches names by substring.
    bound_archive_id = archive_id

    if not archive_id and data.get("_reconciled") and data.get("_reconciled_archive_id"):
        # The reconcile names the archive whose run on this printer it
        # closes. Only while that run is open: the print's real end may have
        # closed it meanwhile, or closed the print without managing to write
        # it, and either way there is nothing left to end twice.
        if await _archive_of_open_run(printer_id) != data["_reconciled_archive_id"]:
            logger.info(
                "[RECONCILE] Archive %s has no run open on printer %s any more; nothing to close",
                data["_reconciled_archive_id"],
                printer_id,
            )
            return
        archive_id = data["_reconciled_archive_id"]

    ending_job = str(data.get("subtask_id") or "").strip()
    if not archive_id and ending_job not in ("", "0"):
        # Not bound (a restart since the start): this job's run, open on the
        # printer. Only by its job id: a run open there can be of the print
        # running now, while the end is of an earlier one closed late (the
        # restart's reconcile of a missed end).
        archive_id = await _archive_of_open_run(printer_id, subtask_id=ending_job)
        if archive_id:
            logger.info("Found archive %s by the run of job %s open on printer %s", archive_id, ending_job, printer_id)

    if not archive_id:
        # Try to find by filename or subtask_name if not tracked (for prints started before app)
        async with async_session() as db:
            from backend.app.models.archive import PrintArchive

            # Try matching by subtask_name (stored as print_name) first. The
            # same name rule as the queue's completion check: a name inside
            # another ("Clip" in "Cable Clip") is a different print, and the
            # printer's underscores for spaces and truncation still match.
            if subtask_name:
                printing = await db.scalars(
                    select(PrintArchive)
                    .where(PrintArchive.printer_id == printer_id)
                    .where(PrintArchive.status == "printing")
                    .order_by(PrintArchive.created_at.desc())
                )
                # A print started from the printer's screen reports its file
                # name, extensions included, as the subtask (#3009).
                reported = {subtask_name, _subtask_name_from_filename(subtask_name)}
                archive = next(
                    (
                        candidate
                        for candidate in printing
                        if any(
                            (candidate.print_name and _subtask_names_match(candidate.print_name, name))
                            or (
                                candidate.filename
                                and _subtask_names_match(_subtask_name_from_filename(candidate.filename), name)
                            )
                            for name in reported
                        )
                    ),
                    None,
                )
                if archive:
                    archive_id = archive.id
                    logger.info("Found archive %s by subtask_name match: %s", archive_id, subtask_name)

            # Also try by filename
            if not archive_id and filename:
                result = await db.execute(
                    select(PrintArchive)
                    .where(PrintArchive.printer_id == printer_id)
                    .where(PrintArchive.filename == filename)
                    .where(PrintArchive.status == "printing")
                    .order_by(PrintArchive.created_at.desc())
                    .limit(1)
                )
                archive = result.scalar_one_or_none()
                if archive:
                    archive_id = archive.id

    # Bounded: a printer whose FTP hangs on DELE took up to 3 candidates x 3
    # attempts x a 60 s timeout, about nine minutes, before the queue item was
    # closed below. The stranded-job closer gives up after five and closed it
    # first, so the job's auto-off and its billing never ran. Inline rather
    # than in the background, so the next job of the same file isn't released
    # (and uploaded under the name being deleted) while the cleanup still
    # works on it. A delete already sent may still finish in its FTP thread
    # after the cutoff, as one past delete_file_async's own timeout always did.
    try:
        await asyncio.wait_for(
            _cleanup_sd_card_after_print(printer_id, subtask_name, archive_id, logger),
            timeout=_SD_CLEANUP_BUDGET_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "SD card cleanup on printer %s took over %ss; leaving the file there and closing the print",
            printer_id,
            _SD_CLEANUP_BUDGET_SECONDS,
        )

    log_timing("SD card cleanup")

    # Update queue item status early — must run before the archive_id early-return
    # so queue items don't get stuck in "printing" when archive lookup fails.
    # Uses run_with_retry to handle SQLite "database is locked" errors (#897).
    queue_item_id = None
    billing_run_id: str | None = None
    billing_user_id: int | None = None
    billing_cost_center_id: int | None = None
    billing_plate_id: int | None = None
    queue_status = None
    queue_auto_off = False
    try:
        from backend.app.core.database import run_with_retry
        from backend.app.models.print_queue import PrintQueueItem

        async def _update_queue_status(db):
            nonlocal billing_run_id, billing_user_id, billing_cost_center_id, billing_plate_id
            nonlocal queue_item_id, queue_status, queue_auto_off
            result = await db.execute(
                select(PrintQueueItem)
                .where(PrintQueueItem.printer_id == printer_id)
                .where(PrintQueueItem.status == "printing")
            )
            printing_items = list(result.scalars().all())
            if len(printing_items) > 1:
                logger.warning(
                    "BUG: Multiple queue items in 'printing' status for printer %s: %s",
                    printer_id,
                    [(i.id, i.archive_id, i.library_file_id) for i in printing_items],
                )
            item = printing_items[0] if printing_items else None
            if item is not None and not await _completion_belongs_to_queue_item(db, item, data):
                return
            if item:
                queue_status = data.get("status", "completed")
                # MQTT sends "aborted" for cancelled prints; normalise to
                # "cancelled" so it matches the queue schema Literal.
                if queue_status == "aborted":
                    queue_status = "cancelled"
                item.status = queue_status
                item.completed_at = datetime.now(timezone.utc)
                if queue_status == "failed" and not item.error_message:
                    item.error_message = _format_hms_error_summary(data.get("hms_errors") or [])

                # Bump usage counters on the source library file so admins can
                # sort by "last printed" and (eventually) auto-purge stale
                # files — #1008.
                await _bump_library_file_usage_if_completed(db, item, queue_status)

                await db.commit()
                queue_item_id = item.id
                billing_run_id = item.billing_run_id
                billing_user_id = item.created_by_id
                billing_cost_center_id = item.cost_center_id
                billing_plate_id = item.plate_id
                queue_auto_off = item.auto_off_after
                logger.info("Updated queue item %s status to %s", item.id, queue_status)

        await run_with_retry(_update_queue_status, label="queue status update")

        # Post-commit side effects (notifications, MQTT relay, auto-off) use
        # their own sessions and have their own error handling — no retry needed.
        if queue_item_id is not None:
            # Batch orders (#342): this run may have been the last one an order
            # owed. Re-evaluate here rather than lazily on read, so a finished
            # order reports itself complete without someone opening the page.
            try:
                from backend.app.services.print_batch import refresh_batch_status_for_item

                async with async_session() as db:
                    await refresh_batch_status_for_item(db, queue_item_id)
                    await db.commit()
            except Exception as e:
                logger.warning("[BATCH] Failed to refresh batch status for queue item %s: %s", queue_item_id, e)

            # MQTT relay - publish queue job completed
            try:
                printer_info = printer_manager.get_printer(printer_id)
                await mqtt_relay.on_queue_job_completed(
                    job_id=queue_item_id,
                    filename=filename or subtask_name,
                    printer_id=printer_id,
                    printer_name=printer_info.name if printer_info else "Unknown",
                    status=queue_status,
                )
            except Exception:
                pass  # Don't fail if MQTT fails

            # Check if queue is now empty and send notification
            try:
                from sqlalchemy import func as sa_func

                async with async_session() as db:
                    count_result = await db.execute(
                        select(sa_func.count(PrintQueueItem.id)).where(PrintQueueItem.status == "pending")
                    )
                    pending_count = count_result.scalar() or 0

                    if pending_count == 0:
                        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
                        completed_result = await db.execute(
                            select(sa_func.count(PrintQueueItem.id)).where(
                                PrintQueueItem.status.in_(["completed", "failed", "skipped"]),
                                PrintQueueItem.completed_at >= today_start,
                            )
                        )
                        completed_count = completed_result.scalar() or 1

                        await notification_service.on_queue_completed(
                            completed_count=completed_count,
                            db=db,
                        )
            except Exception:
                pass  # Don't fail if notification fails

            # Handle auto_off_after - power off printer if the queue item opted
            # in. Delegates to the smart-plug manager so the off honours each
            # plug's configured strategy (time delay or temperature threshold),
            # is cancelled if the printer starts printing again, and never cuts
            # power on a loaded print (#1890). Previously an inline block here
            # hardcoded a 50°C / 600s cooldown wait and powered off on the
            # timeout regardless of print state — cutting a touchscreen reprint.
            if queue_auto_off:
                try:
                    async with async_session() as db:
                        await smart_plug_manager.schedule_off_after_queue_job(printer_id, db)
                except Exception as e:
                    logger.warning("Failed to schedule queue auto-off for printer %s: %s", printer_id, e)
    except Exception as e:
        logging.getLogger(__name__).warning(f"Queue item update failed: {e}")

    log_timing("Queue item update")

    # Register bed cooldown waiter (event-driven via on_bed_temp_update callback).
    # Must run before archive_id early-return so it fires for all prints (including
    # prints started from BambuStudio/touchscreen that have no archive).
    if data.get("status") == "completed":
        try:
            from backend.app.api.routes.settings import get_setting

            async with async_session() as db:
                threshold_str = await get_setting(db, "bed_cooled_threshold")
            threshold = float(threshold_str) if threshold_str else 35.0

            # Check if any provider has on_bed_cooled enabled (skip registration if none)
            async with async_session() as db:
                providers = await notification_service._get_providers_for_event(db, "on_bed_cooled", printer_id)
            if providers:
                _bed_cool_waiters[printer_id] = {
                    "threshold": threshold,
                    "filename": filename or subtask_name or "",
                    "registered_at": time.time(),
                }
                logger.info(
                    "[BED-COOL] Registered waiter for printer %s (threshold: %.0f°C)",
                    printer_id,
                    threshold,
                )
            else:
                logger.debug("[BED-COOL] No providers enabled for bed_cooled on printer %s", printer_id)
        except Exception as e:
            logger.warning("[BED-COOL] Failed to register waiter: %s", e)

    # Capture the slicer estimate before usage tracking runs. The tracker may
    # update archive.cost with this run's measured cost; billing partial runs
    # against that already-partial value would discount the charge twice.
    billing_planned_grams: float | None = None
    # The plate the run is charged for, read before the start's record of it
    # is drained below; its abrasive share prices the wear (#3911).
    billing_wear_plate_id: int | None = None
    billing_base_cost: float | None = None
    if archive_id:
        try:
            async with async_session() as db:
                from backend.app.models.archive import PrintArchive

                billing_archive = await db.get(PrintArchive, archive_id)
                if billing_archive:
                    billing_path = (
                        app_settings.base_dir / billing_archive.file_path if billing_archive.file_path else None
                    )  # SEC-PATH-OK: archive.file_path is DB-stored, internally generated
                    billing_wear_plate_id = (
                        billing_plate_id
                        if billing_plate_id is not None
                        else _get_start_plate_id(printer_id, archive_id)
                    )
                    billing_planned_grams, billing_base_cost = _plate_scoped_run_estimate(
                        billing_archive, billing_path, billing_wear_plate_id
                    )
        except Exception as e:
            logger.warning("[FINANCE] Failed to capture planned usage for archive %s: %s", archive_id, e)

    # --- Track filament consumption (must run before archive_id early-return so usage
    # is recorded even when auto-archive is disabled) ---
    usage_results: list[dict] = []
    # Prefer ams_mapping captured from MQTT request topic (works for all print sources)
    stored_ams_mapping = data.get("ams_mapping")
    # Fallback to _print_ams_mappings for queue/reprint (set before print starts).
    # Drained either way, like the plate below: left over, it would be read by
    # the archive's next run, dispatched without a mapping.
    registered_ams_mapping = _print_ams_mappings.pop((printer_id, archive_id), None) if archive_id else None
    if not stored_ams_mapping:
        stored_ams_mapping = registered_ams_mapping

    # Always drain the plate_id register on completion — the session already
    # consumed it at print-start injection; leaving it would leak into the next
    # print on the same archive_id (rare but possible with reprints) (#1697).
    # Capture the popped value so the completion notification can scope the
    # archive-level (summed-across-plates per #1593) filament + time totals
    # down to the single plate that was actually printed (#1785).
    notify_plate_id: int | None = None
    if archive_id:
        notify_plate_id = _print_plate_ids.pop((printer_id, archive_id), None)

    # The start estimate must not outlive the real cost written below (COST-4).
    if archive_id:
        await _settle_archive_cost_estimate(printer_id, archive_id)

    # Internal inventory: track AMS remain% deltas (skip if Spoolman handles usage)
    try:
        async with async_session() as db:
            from backend.app.api.routes.settings import get_setting

            _spoolman_on = await get_setting(db, "spoolman_enabled")
        if not _spoolman_on or _spoolman_on.lower() != "true":
            from backend.app.services.usage_tracker import on_print_complete as usage_on_print_complete

            async with async_session() as db:
                usage_results = await usage_on_print_complete(
                    printer_id,
                    data,
                    printer_manager,
                    db,
                    archive_id=archive_id,
                    ams_mapping=stored_ams_mapping,
                )
                if usage_results:
                    await ws_manager.broadcast(
                        {
                            "type": "spool_usage_logged",
                            "printer_id": printer_id,
                            "usage": usage_results,
                        }
                    )
                    log_timing("Usage tracker")

    except Exception as e:
        logger.warning("Usage tracker on_print_complete failed: %s", e)

    # Drop the print-start context unconditionally — the Spoolman branch above
    # skips the internal tracker entirely, so nothing else would clear what
    # print start captured, and a row surviving its print would be restored
    # onto the next one after a restart.
    try:
        from backend.app.services.usage_tracker import discard_session

        async with async_session() as db:
            await discard_session(db, printer_id)
    except Exception as e:
        logger.warning("Failed to clear persisted print session for printer %s: %s", printer_id, e)

    # Spoolman: report filament usage (requires archive_id for tracking data lookup)
    # A partial run's cost from the Spoolman spools it was charged to; the
    # built-in inventory's comes in usage_results.
    spoolman_run_cost: float | None = None
    if archive_id:
        if data.get("status") == "completed":
            try:
                await _report_spoolman_usage(printer_id, archive_id)
                log_timing("Spoolman usage report")
            except Exception as e:
                logger.warning("Spoolman usage reporting failed: %s", e)
        else:
            # Report partial usage if tracking data exists (only stored when weight sync is disabled)
            try:
                async with async_session() as db:
                    spoolman_run_cost = await _cleanup_spoolman_tracking(
                        printer_id,
                        archive_id,
                        db,
                        last_layer_num=data.get("last_layer_num"),
                        last_progress=data.get("last_progress"),
                        status=data.get("status") or "failed",
                    )
            except Exception as e:
                logger.debug("[SPOOLMAN] Cleanup failed: %s", e)
        await _release_archived_spoolman_slots(printer_id)

    log_timing("Filament usage tracking")

    if not archive_id:
        # The printer's own calibration run has no archive by design, so this
        # arrives here every time one finishes. Returning before the no-archive
        # notification keeps a calibration from being announced as a finished
        # print. Everything above this point has already run — the plate-clear
        # gate, the queue reconciliation, the SD-card cleanup — so only the
        # notification is skipped.
        if is_internal_printer_job(filename, subtask_name):
            logger.info(
                "[CALLBACK] Internal printer job completed, no notification: filename=%s, subtask=%s",
                filename,
                subtask_name,
            )
            return

        logger.warning("Could not find archive for print complete: filename=%s, subtask=%s", filename, subtask_name)

        # It still ran on the printer: maintenance counted in prints sees it (#3086).
        try:
            from backend.app.services.print_log import count_print_without_run

            async with async_session() as db:
                await count_print_without_run(db, printer_id, data.get("status", "completed"))
                await db.commit()
        except Exception as e:
            logger.warning("Could not count the print on printer %s: %s", printer_id, e)

        # Still send print-complete/failed/stopped notifications even without an archive.
        # Try to enrich with queue/library-file data so user-specific emails work too.
        async def _notify_no_archive():
            try:
                async with async_session() as db:
                    from backend.app.models.library import LibraryFile
                    from backend.app.models.print_queue import PrintQueueItem
                    from backend.app.models.printer import Printer

                    result = await db.execute(select(Printer).where(Printer.id == printer_id))
                    printer_obj = result.scalar_one_or_none()
                    p_name = printer_obj.name if printer_obj else f"Printer {printer_id}"

                    # Only the queue item this completion itself closed (the
                    # reconciliation above, which checks the run belongs to it).
                    # A print started outside Bambuddy closed none, and must not
                    # borrow an earlier job's owner, email or times.
                    no_archive_data: dict | None = None
                    try:
                        queue_item = await db.get(PrintQueueItem, queue_item_id) if queue_item_id else None
                        if queue_item:
                            no_archive_data = {"created_by_id": queue_item.created_by_id}
                            # How long it really ran, as the archive path reports it (#1198).
                            started = to_naive_utc(queue_item.started_at)
                            ended = to_naive_utc(queue_item.completed_at)
                            # Not for a completion reconciled at reconnect: it
                            # ended at an unknown time while the printer was
                            # offline, and "now" is the reconnect (DB-C9).
                            if (
                                not data.get("_reconciled")
                                and started
                                and ended
                                and (ended - started).total_seconds() > 0
                            ):
                                no_archive_data["actual_time_seconds"] = int((ended - started).total_seconds())
                            # Estimated time: the queue item caches it from its
                            # archive or library file; otherwise read the library
                            # file's metadata (LibraryFile has no column for it).
                            if queue_item.print_time_seconds:
                                no_archive_data["print_time_seconds"] = queue_item.print_time_seconds
                            elif queue_item.library_file_id:
                                lib_result = await db.execute(
                                    select(LibraryFile).where(LibraryFile.id == queue_item.library_file_id)
                                )
                                lib_file = lib_result.scalar_one_or_none()
                                estimate = (
                                    (lib_file.file_metadata or {}).get("print_time_seconds") if lib_file else None
                                )
                                if estimate:
                                    no_archive_data["print_time_seconds"] = estimate
                    except Exception as lookup_err:
                        logger.debug(
                            "[NOTIFY-BG] Could not look up queue item for no-archive notification: %s", lookup_err
                        )

                    # Enrich with usage tracker results (captured in enclosing scope)
                    if usage_results:
                        if no_archive_data is None:
                            no_archive_data = {}
                        total_from_usage = sum(r.get("weight_used", 0) for r in usage_results)
                        if total_from_usage > 0:
                            no_archive_data["actual_filament_grams"] = round(total_from_usage, 1)
                        no_archive_data["usage_results"] = usage_results

                    # Try MQTT remaining_time for print duration when no queue/library data
                    if no_archive_data and not no_archive_data.get("print_time_seconds"):
                        mqtt_remaining = data.get("remaining_time")
                        if mqtt_remaining and isinstance(mqtt_remaining, (int, float)) and mqtt_remaining > 0:
                            no_archive_data["print_time_seconds"] = int(mqtt_remaining)

                    ps = data.get("status", "completed")
                    logger.info(
                        "[NOTIFY-BG] Sending notification without archive: printer=%s, status=%s", printer_id, ps
                    )
                    if not await _kill_switch_notification_already_sent(kill_switch_notification_task):
                        await notification_service.on_print_complete(
                            printer_id, p_name, ps, data, db, archive_data=no_archive_data
                        )
                    else:
                        logger.info("[NOTIFY-BG] Skipped duplicate kill-switch provider notification")

                    # Send user-specific email if we have a created_by_id
                    if no_archive_data and no_archive_data.get("created_by_id"):
                        raw_filename = data.get("subtask_name") or data.get("filename", "Unknown")
                        await _dispatch_user_print_email(
                            ps,
                            no_archive_data["created_by_id"],
                            p_name,
                            raw_filename,
                            db,
                        )
                    logger.info("[NOTIFY-BG] Completed (no-archive path)")
            except Exception as e:
                logger.warning("[NOTIFY-BG] Failed to send notification without archive: %s", e, exc_info=True)

        spawn_background_task(_notify_no_archive(), name="notify-no-archive")
        return

    log_timing("Archive lookup")

    # This run's end: written to the archive below, and the end its wear is
    # charged to (#3581). Not read back from the archive, which another
    # plate of it starting or ending meanwhile rewrites. A reconciled
    # completed print ended at an estimated time, not at the reconnect (#3310).
    run_completed_at = data.get("_reconciled_completed_at") or datetime.now(timezone.utc)
    # Update archive status
    logger.info("[ARCHIVE] Updating archive %s status...", archive_id)
    try:
        async with async_session() as db:
            service = ArchiveService(db)
            status = data.get("status", "completed")

            hms_errors = data.get("hms_errors", []) if status == "failed" else None
            if hms_errors:
                logger.info("[ARCHIVE] HMS errors at failure: %s", hms_errors)
            failure_reason = derive_failure_reason(status, hms_errors)
            if data.get("_reconciled") and (status == "aborted" or (status == "failed" and not failure_reason)):
                # A reconciled completion closes out a stale archive at
                # reconnect — it is not a user action, so don't mislabel it
                # "userCancelled". It shares the stale-cleanup path's key
                # (issue #2974) and records that the real end time is unknown,
                # which is also why its logged duration is 0 (#2592). A failed
                # one the printer's errors explain keeps their reason (#3310).
                failure_reason = "noStatusUpdate"
            elif data.get("_kill_switch"):
                # Not the user's cancel: the kill switch stopped a print that did
                # not come from Bambuddy.
                failure_reason = "killSwitch"
            if failure_reason:
                logger.info("[ARCHIVE] failure_reason=%r (status=%s)", failure_reason, status)
            elif status == "failed" and hms_errors:
                logger.info("[ARCHIVE] HMS errors present but none matched a known failure-reason short code")

            await service.update_archive_status(
                archive_id,
                status=status,
                completed_at=(run_completed_at if status in ("completed", "failed", "aborted", "cancelled") else None),
                failure_reason=failure_reason,
            )
            logger.info(
                "[ARCHIVE] Archive %s status updated to %s, failure_reason=%s", archive_id, status, failure_reason
            )

            await ws_manager.send_archive_updated(
                {
                    "id": archive_id,
                    "status": status,
                }
            )
            logger.info("[ARCHIVE] WebSocket notification sent for archive %s", archive_id)

            # MQTT relay - publish archive updated
            try:
                await mqtt_relay.on_archive_updated(
                    archive_id=archive_id,
                    print_name=filename or subtask_name,
                    status=status,
                )
            except Exception:
                pass  # Don't fail if MQTT fails
    except Exception as e:
        logger.error("[ARCHIVE] Failed to update archive %s status: %s", archive_id, e, exc_info=True)
        # Continue with other operations even if archive update fails

    log_timing("Archive status update")

    async def _report_billing_charge_failed(e: Exception) -> None:
        """Tell the interface and the notification providers that the print's
        charge could not be written, wherever it was tried."""
        logger.warning("[FINANCE] Failed to apply print charge for archive %s: %s", archive_id, e)
        printer_info = printer_manager.get_printer(printer_id)
        billing_printer_name = printer_info.name if printer_info else f"Printer {printer_id}"
        billing_filename = filename or subtask_name or "Unknown"
        billing_error = str(e)
        try:
            await ws_manager.broadcast(
                {
                    "type": "billing_charge_failed",
                    "printer_id": printer_id,
                    "printer_name": billing_printer_name,
                    "filename": billing_filename,
                    "archive_id": archive_id,
                }
            )
        except Exception as notification_error:
            logger.error(
                "[FINANCE] Failed to broadcast billing error for archive %s: %s",
                archive_id,
                notification_error,
            )

        async def _notify_billing_charge_failed() -> None:
            try:
                async with async_session() as notification_db:
                    await notification_service.on_billing_charge_failed(
                        printer_id,
                        billing_printer_name,
                        billing_filename,
                        archive_id,
                        billing_error,
                        notification_db,
                    )
            except Exception as provider_error:
                logger.error(
                    "[FINANCE] Failed to send provider billing alert for archive %s: %s",
                    archive_id,
                    provider_error,
                    exc_info=True,
                )

        spawn_background_task(
            _notify_billing_charge_failed(),
            name=f"billing-charge-failed-{archive_id}",
        )

    # Apply finance wallet charge or release reservations once. For all partial
    # terminal states (failed, aborted at the printer display, or cancelled via
    # Bambuddy) use this run's measured spool delta, falling back to the last
    # valid printer progress. PrintArchive.filament_used_grams is the slicer
    # estimate and therefore cannot represent an interrupted run.
    # The run whose charge waits for its energy (#3581), written by the energy
    # task below instead of here.
    deferred_charge_run_id: int | None = None
    try:
        if data.get("status") in ("completed", "failed", "aborted", "cancelled"):
            # A run its start did not get to price (a failure within seconds,
            # a slow Spoolman, a restart) is priced now, before the session
            # below holds the database: it is charged from that price (#3580).
            await _price_unpriced_run(
                printer_id,
                archive_id,
                printer_manager,
                ams_mapping=stored_ams_mapping,
                plate_id=billing_plate_id,
                session_factory=async_session,
            )
            async with async_session() as db:
                from backend.app.models.archive import PrintArchive
                from backend.app.services.finance_billing import (
                    apply_print_charge_for_archive,
                    defer_print_charge,
                    print_charge_policy,
                )
                from backend.app.services.print_log import energy_start_of, run_being_ended

                archive = await db.get(PrintArchive, archive_id)
                # The run this end fills in below: charged as its own, not as
                # the archive's latest dispatch (another plate of it, maybe).
                charged_run = await run_being_ended(db, archive_id, printer_id, archive.started_at) if archive else None
                if archive and billing_run_id is None and charged_run is None:
                    billing_run_id = getattr(archive, "billing_run_id", None)
                if archive and archive.created_by_id is None and _print_user_info:
                    archive.created_by_id = await _print_user_id_if_still_there(db, _print_user_info)
                    await db.flush()

                # What the run was priced at when it started, at the spools
                # mapped for it (#3580): a reprint is charged at those, not at
                # the first run's cost the archive keeps. Without one (no run
                # opened, no mapping, nothing to price it from even now)
                # the archive's, as before. The grams it was priced for come
                # with it: a run that did not finish pays its share of those.
                run_planned_cost = charged_run.planned_cost if charged_run is not None else None
                if charged_run is not None and run_planned_cost is not None and charged_run.planned_grams:
                    billing_planned_grams = charged_run.planned_grams

                run_status = data.get("status", "completed")
                last_progress = data.get("last_progress")
                if last_progress is None:
                    last_progress = data.get("progress")
                actual_run_grams = _compute_run_filament_grams(
                    run_status,
                    billing_planned_grams,
                    last_progress,
                    usage_results,
                )
                filament_usage = (actual_run_grams, billing_planned_grams) if run_status != "completed" else None
                in_memory_cost_center_id = _print_cost_center_ids.pop((printer_id, archive_id), None)
                charge = {
                    "charged_user_id": billing_user_id,
                    "cost_center_id": (
                        billing_cost_center_id if billing_cost_center_id is not None else in_memory_cost_center_id
                    ),
                    "print_queue_id": queue_item_id,
                    "print_run_id": billing_run_id,
                    "base_cost_override": run_planned_cost if run_planned_cost is not None else billing_base_cost,
                    "filament_usage": filament_usage,
                    "run_entry_id": charged_run.id if charged_run is not None else None,
                    "run_status": run_status,
                }
                # What this run is charged, by the charging policy for how it
                # ended (#3581), read now: a setting changed later does not
                # alter the charge. By default the filament alone, written
                # here, with exactly what it was written with before.
                policy = await print_charge_policy(db, run_status)
                if policy.partial_filament != "proportional":
                    charge["partial_filament"] = policy.partial_filament
                if policy.wear and archive is not None:
                    charge["wear_cost"] = await _run_wear_cost(
                        db, printer_id, charged_run, archive, run_completed_at, data, billing_wear_plate_id
                    )
                # A print that ended while the printer was offline: the plug
                # is read now, at the reconnect, so its energy would include
                # everything since the real end (idle draw, other prints).
                # Not charged, also when an end time was estimated for it:
                # that gives its duration, and so its wear, but no plug
                # reading at that time.
                energy_unmeasured = bool(data.get("_reconciled"))
                if charged_run is not None and charged_run.pending_charge:
                    # A second end of a run whose charge already waits for
                    # its energy (its real end, then a reconnect closing it
                    # again): that one is written, by the task that waits
                    # for it or by the next startup. This end knows less of
                    # the print and would charge someone else.
                    logger.info("[FINANCE] Run %s already has a print charge waiting; kept", charged_run.id)
                    charged = False
                elif (
                    policy.energy
                    and not energy_unmeasured
                    and charged_run is not None
                    and energy_start_of(charged_run, archive) is not None
                ):
                    # The energy is read from the plug after this, in the
                    # background. The charge waits for it on the run row,
                    # which a restart in between does not lose.
                    defer_print_charge(charged_run, archive_id, {**charge, "partial_filament": policy.partial_filament})
                    deferred_charge_run_id = charged_run.id
                    charged = False
                else:
                    if policy.energy:
                        # A run without a start reading has no energy to wait
                        # for, and one that ended offline none to trust:
                        # charged now, and its charge says so. So is a
                        # print with no run row (none opened at its start):
                        # the energy task may still work out its energy from
                        # the archive's reading, but there is no row to keep
                        # the waiting charge on across a restart.
                        charge["energy_unavailable"] = True
                    charged = await apply_print_charge_for_archive(db, archive_id, **charge)
                await db.commit()
                if charged:
                    logger.info("[FINANCE] Applied print charge for archive %s", archive_id)
    except Exception as e:
        deferred_charge_run_id = None
        await _report_billing_charge_failed(e)

    log_timing("Finance charge update")

    # Write independent print log entry (separate table, never touches archives)
    # The run's id, for the energy work below: the archive's newest run is
    # the one started last, which with plates of it on two printers need not
    # be the one that just ended.
    completed_run_id: int | None = None

    async def _write_run(db):
        # Retried on a locked SQLite database: a run left open here would be
        # closed again by the next reconnect's reconcile.
        nonlocal completed_run_id
        from backend.app.models.archive import PrintArchive
        from backend.app.services.print_log import (
            discard_open_runs,
            record_archive_wear,
            run_being_ended,
            write_log_entry,
        )

        archive = await db.get(PrintArchive, archive_id)
        if archive is None:
            # Deleted while it printed: its run has nothing left to end on.
            discarded = await discard_open_runs(db, printer_id)
            await db.commit()
            await _announce_discarded_runs(discarded, printer_id)
        if archive:
            # Back-fill created_by_id on reprint (#730): reprint reuses the
            # source archive row rather than creating a new one, so an
            # archive that was auto-created from a printer-initiated
            # print (created_by_id=NULL) would otherwise stay unattributed
            # forever. When we have a print-session user AND the archive
            # has no attribution yet, credit the current user. Never
            # overwrite an existing attribution — the original uploader
            # keeps ownership.
            _print_user_id = await _print_user_id_if_still_there(db, _print_user_info)
            if archive.created_by_id is None and _print_user_id is not None:
                archive.created_by_id = _print_user_id
            p_info = printer_manager.get_printer(printer_id)
            # Per-run actuals — written to PrintLogEntry so stats reflect
            # what THIS print actually used, not the source archive's
            # first-run values (#1378). Helper handles the partial-print
            # math (failed / cancelled / stopped get scaled to progress
            # or to tracked spool deltas).
            _run_status = data.get("status", "completed")
            # #2614: scope the per-run estimate to the printed plate. For a
            # multi-plate 3MF dispatched one plate at a time, the archive's
            # filament/cost are the whole-file totals; the PrintLogEntry must
            # reflect only this plate. No effect on single-plate archives (the
            # plate estimate equals the whole-file value) or on the tracker
            # path (measured spool deltas win in _compute_run_filament_grams).
            _est_full_path = (
                app_settings.base_dir / archive.file_path if archive.file_path else None
            )  # SEC-PATH-OK: archive.file_path is DB-stored, internally generated
            # The plate that printed, as billing reads it: a reprint of
            # another plate must not log the archive's first plate.
            _run_plate_id = billing_plate_id if billing_plate_id is not None else notify_plate_id
            _est_grams, _est_cost = _plate_scoped_run_estimate(archive, _est_full_path, _run_plate_id)
            if _run_plate_id is None:
                _run_plate_id = archive.plate_id
            _run_grams = _compute_run_filament_grams(
                _run_status,
                _est_grams,
                data.get("last_progress", data.get("progress")),
                usage_results,
            )

            # Per-run cost — prefer usage_results sum. For partial prints
            # we deliberately skip the topup-to-estimate logic in
            # usage_tracker (which assumes the print completed); the raw
            # tracked-spool sum is closer to what THIS run actually cost.
            _run_cost: float | None = None
            if usage_results:
                # Spools that cost nothing total 0, a price all the same
                # (#4011); only rows without one leave it to the fallbacks.
                if any(r.get("cost") is not None for r in usage_results):
                    _run_cost = sum(r.get("cost") or 0 for r in usage_results)
            if _run_cost is None and _run_status != "completed":
                _run_cost = spoolman_run_cost
            if _run_cost is None and _run_status == "completed":
                _run_cost = _est_cost
                # A run logs what it was priced at when it started, which
                # is what it was charged (#3580). The archive's cost is its
                # first run's (#1378), so a later run must not log that
                # again; and a first run's price is its plate's own, where
                # the archive's is the card's figure scaled to the plate, and
                # is 0 on spools priced 0, where the archive's is not.
                _ending_run = await run_being_ended(db, archive_id, printer_id, archive.started_at)
                if _ending_run is not None and _ending_run.planned_cost is not None:
                    _run_cost = _ending_run.planned_cost

            from backend.app.models.printer import Printer as _Printer

            _wear_rates = (
                await db.execute(
                    select(_Printer.wear_cost_per_hour, _Printer.abrasive_wear_cost_per_hour).where(
                        _Printer.id == printer_id
                    )
                )
            ).first()
            _wear_rate, _abrasive_wear_rate = _wear_rates if _wear_rates is not None else (None, None)
            run_entry = await write_log_entry(
                db,
                archive_id=archive.id,
                # Captured by _update_queue_status above; None for
                # printer-initiated prints with no queue row. Batch
                # cost/energy roll-up joins on it (#342).
                queue_item_id=queue_item_id,
                status=_run_status,
                print_name=archive.print_name,
                # The plate this run printed, as the estimate above takes
                # it; the archive's own is the latest run's.
                plate_id=_run_plate_id,
                printer_name=p_info.name if p_info else None,
                printer_id=printer_id,
                started_at=archive.started_at,
                completed_at=archive.completed_at,
                filament_type=archive.filament_type,
                filament_color=archive.filament_color,
                filament_used_grams=_run_grams,
                cost=_run_cost,
                wear_cost_per_hour=_wear_rate,
                abrasive_wear_cost_per_hour=_abrasive_wear_rate,
                abrasive_share=_abrasive_share_of(archive, _run_plate_id) if _abrasive_wear_rate else 0.0,
                failure_reason=archive.failure_reason,
                thumbnail_path=archive.thumbnail_path,
                created_by_id=archive.created_by_id,
                created_by_username=_print_user_info.get("username") if _print_user_info else None,
                # Reconciled completions have an unknown real end time —
                # log 0 duration instead of the whole disconnect gap (#2592),
                # unless it was estimated (#3310).
                reconciled=bool(data.get("_reconciled")) and not data.get("_reconciled_completed_at"),
                # Its time is the estimate or nothing, never measured (#3310).
                duration_unmeasured=bool(data.get("_reconciled")),
                # The real end of a print stopped while its printer was offline.
                replaces_offline_stop=True,
            )
            await record_archive_wear(db, archive, run_entry)
            await db.commit()
            completed_run_id = run_entry.id
            logger.info("[PRINT_LOG] Log entry written for archive %s", archive_id)

    try:
        from backend.app.core.database import run_with_retry

        await run_with_retry(_write_run, label="print log entry")
    except Exception as e:
        logger.warning("[PRINT_LOG] Failed to write log entry for archive %s: %s", archive_id, e)
    await _publish_run_completed(completed_run_id, printer_id)
    await _announce_run_completed(completed_run_id, printer_id)

    log_timing("Print log entry")

    # Run slow operations as background tasks to avoid blocking the event loop
    # These operations can take 5-10+ seconds and would freeze the UI if awaited

    async def _background_energy_calculation() -> float | None:
        """Calculate and save energy usage in background. Returns the run's
        energy cost, None when it could not be worked out.

        Reads the starting kWh from the archive row (#941: persisted so a mid-print
        backend restart no longer loses per-print energy data).
        """
        try:
            logger.info("[ENERGY-BG] Starting energy calculation for archive %s", archive_id)
            async with async_session() as db:
                from backend.app.models.archive import PrintArchive
                from backend.app.models.print_log import PrintLogEntry
                from backend.app.services.print_log import energy_start_of

                archive = await db.get(PrintArchive, archive_id)
                if archive is None:
                    logger.warning("[ENERGY-BG] Archive %s no longer exists", archive_id)
                    return
                # The ended run's own start reading: the archive's is its
                # latest start's, maybe another plate's on another printer.
                run_row = await db.get(PrintLogEntry, completed_run_id) if completed_run_id is not None else None
                start = energy_start_of(run_row, archive)
                if start is None:
                    logger.info("[ENERGY-BG] No start kWh recorded for archive %s's run", archive_id)
                    return
                starting_kwh = start.kwh

                candidates = await energy_plug_candidates(db, printer_id)
                if not candidates:
                    logger.info("[ENERGY-BG] No smart plug for printer %s", printer_id)
                    return

                # Same ordering as the start reading, so the delta below is
                # against the counter that produced `starting_kwh` (#2859).
                selected = await select_energy_reading(candidates, _get_plug_energy, db)
                if selected is None:
                    logger.warning(
                        "[ENERGY-BG] No plug on printer %s reports a lifetime energy counter (tried: %s)",
                        printer_id,
                        ", ".join(plug.name for plug in candidates),
                    )
                    return
                plug, energy = selected
                logger.info("[ENERGY-BG] Energy response from plug '%s': %s", plug.name, energy)

                energy_used = round(energy["total"] - starting_kwh, 4)
                logger.info("[ENERGY-BG] Per-print energy: %s kWh", energy_used)
                if energy_used < 0:
                    logger.warning(
                        "[ENERGY-BG] Negative energy delta for archive %s (start=%s, end=%s) — counter reset?",
                        archive_id,
                        starting_kwh,
                        energy["total"],
                    )
                    return

                from backend.app.services.energy_price import current_price, print_energy_cost, stored_price

                # Each hour of the print at the price of that hour (#1251). If
                # that fails, the last price known, as before, rather than no
                # energy at all. Read first: the session may be unusable after.
                last_price = await stored_price(db)
                try:
                    energy_cost_value = round(
                        await print_energy_cost(
                            db,
                            plug_id=start.plug_id,
                            start_at=start.at,
                            start_kwh=starting_kwh,
                            start_price=start.price,
                            end_kwh=energy["total"],
                            end_plug_id=plug.id,
                            price_now=await current_price(db),
                        ),
                        3,
                    )
                except Exception as e:
                    logger.warning("[ENERGY-BG] Hour-by-hour cost failed for archive %s: %s", archive_id, e)
                    energy_cost_value = round(energy_used * last_price, 3)

                # First-run-only overwrite of archive.energy_kwh / energy_cost so a
                # reprint doesn't visually clobber the source archive's energy data
                # (#1378). Reprint energy lives in the matching PrintLogEntry below.
                from sqlalchemy import func

                existing_runs = await db.scalar(
                    select(func.count(PrintLogEntry.id)).where(PrintLogEntry.archive_id == archive_id)
                )
                if (existing_runs or 0) <= 1:
                    # 0 = legacy archive that pre-dates per-run logging; 1 = the row
                    # we just wrote for THIS print. Either way it's the first run.
                    archive.energy_kwh = energy_used
                    archive.energy_cost = energy_cost_value

                # The ended run's energy (write_log_entry above ran before this
                # background task, so its energy fields are still NULL). With
                # no run written, none: the archive's newest is another print's.
                if run_row is not None:
                    run_row.energy_kwh = energy_used
                    run_row.energy_cost = energy_cost_value

                # The delta is one counter's only when both readings are the
                # same plug's. The first plug that answers is read: with the
                # start's plug silent now, that is another one (an accessory
                # with a lifetime counter of its own), and the difference
                # of two counters is not what the print used. Saved as
                # before, but not charged (#3581).
                same_plug = start.plug_id is not None and plug.id == start.plug_id
                if not same_plug and run_row is not None:
                    from backend.app.services.finance_billing import distrust_pending_charge_energy

                    distrust_pending_charge_energy(run_row)
                    logger.warning(
                        "[ENERGY-BG] End reading of archive %s is from plug %s, its start reading from plug %s:"
                        " the energy is not charged",
                        archive_id,
                        plug.id,
                        start.plug_id,
                    )

                await db.commit()
                logger.info("[ENERGY-BG] Saved: %s kWh, cost=%s", energy_used, energy_cost_value)
                return energy_cost_value if same_plug else None
        except Exception as e:
            logger.warning("[ENERGY-BG] Failed: %s", e)
        return None

    async def _background_energy_and_charge() -> None:
        """The energy calculation, then the charge that waited for it (#3581).

        The calculation returns early on several paths (no plug, no reading,
        a counter reset) and swallows its errors: all of them come back as no
        energy, and the charge is then written without it. Stopped by a
        restart before that, the charge is still on the run row and is
        written at startup (``recover_pending_print_charges``).
        """
        energy_cost_value = await _background_energy_calculation()
        run_id = deferred_charge_run_id
        if run_id is None:
            return
        try:
            from backend.app.core.database import run_with_retry
            from backend.app.services.finance_billing import apply_pending_print_charge

            async def _write_charge(db) -> bool:
                charged = await apply_pending_print_charge(db, run_id, energy_cost=energy_cost_value)
                await db.commit()
                return charged

            # Retried on a locked SQLite database: left waiting, the charge
            # is not written before the next startup, and its reservation
            # stays active until then.
            charged = await run_with_retry(_write_charge, label="deferred print charge")
            if charged:
                logger.info("[FINANCE] Applied print charge for archive %s", archive_id)
        except Exception as e:
            await _report_billing_charge_failed(e)

    async def _background_finish_photo() -> str | None:
        """Capture finish photo in background. Returns photo filename if captured."""
        # #2547: the Z to park the plate back to, set once this function has
        # raised the plate itself (the timelapse path, where the moment producer
        # returned without doing it). Declared out here so the `finally` can
        # lower it again no matter where the capture below fails.
        park_z: float | None = None
        try:
            logger.info("[PHOTO-BG] Starting finish photo capture for archive %s", archive_id)

            # Read phase: settings + printer + archive in a short session, released
            # BEFORE the capture pipeline below. The capture (timelapse last-frame,
            # stage-22 wait, external-camera grab, or a fresh RTSP shot) can take
            # tens of seconds; holding this session across it pinned one pooled
            # connection idle-in-transaction per finishing print (issue #2572).
            async with async_session() as db:
                from backend.app.api.routes.settings import get_setting
                from backend.app.models.archive import PrintArchive
                from backend.app.models.printer import Printer

                capture_enabled = await get_setting(db, "capture_finish_photo")
                if capture_enabled is not None and capture_enabled.lower() != "true":
                    return None
                if not archive_id:
                    return None

                printer = (await db.execute(select(Printer).where(Printer.id == printer_id))).scalar_one_or_none()
                archive = (
                    await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
                ).scalar_one_or_none()

            if not printer or not archive:
                return None

            import uuid
            from datetime import datetime

            from backend.app.utils.archive_paths import archive_dir as resolve_archive_dir

            if not archive.file_path:
                logger.warning("[PHOTO-BG] Archive %s has no file_path, using fallback dir", archive_id)
            archive_dir = resolve_archive_dir(archive)
            photo_filename = None

            # Prefer the timelapse last-frame source when a timelapse was
            # recording — it captures the moment after the toolhead parks
            # but before the bed drops, which the live-camera grab below
            # would miss (#1397). Skipped for external cameras (those have
            # their own framing and don't see a Bambu timelapse). Only
            # runs when the USER explicitly enabled timelapse for this
            # print — #1721 removed Bambuddy's force-on at dispatch
            # because it caused per-layer nozzle parking on Smooth-mode
            # slicer profiles.
            prefer_timelapse_source = bool(data.get("timelapse_was_active")) and not (
                printer.external_camera_enabled and printer.external_camera_url
            )

            timelapse_still_pending = False
            if prefer_timelapse_source:
                photo_filename, timelapse_still_pending = await _capture_finish_photo_from_timelapse(
                    archive_id=archive_id,
                    archive_dir=archive_dir,
                    rotation=getattr(printer, "camera_rotation", 0),
                    run_id=completed_run_id,
                )

            # #1721: replacement framing path — on_finish_photo_moment
            # pre-captured a frame at the stage-22 / FINISH edge (toolhead
            # parked, bed not yet dropped) and cached the JPEG bytes in
            # _stage22_finish_frames. Consume them now so the saved photo
            # has the better framing instead of the post-bed-drop angle
            # the live-camera fallback below would give.
            if not photo_filename:
                # #1790: on the FINISH-state fallback path the producer
                # task is dispatched back-to-back with this consumer, so
                # a bare pop would race past with an empty result and
                # the RTSP fallback below would collide with the
                # producer's still-in-flight grab (single-client RTSP
                # on Bambu printers). Wait for the producer to finish
                # or give up before touching the cache.
                #
                # #2547: 20s was enough when the producer only ever grabbed a
                # frame. It now also raises the plate first, which costs the
                # settle window before the grab even starts — so the budget has
                # to cover settle + a worst-case 15s RTSP timeout, and still sit
                # under the notification's own photo wait below.
                in_flight = _stage22_finish_in_flight.pop(printer_id, None)
                if in_flight is not None:
                    try:
                        await asyncio.wait_for(in_flight.wait(), timeout=_FINISH_PHOTO_PRODUCER_WAIT_SECONDS)
                    except TimeoutError:
                        logger.warning(
                            "[PHOTO-BG] timed out waiting for stage-22 producer for printer %s — proceeding to fallback",
                            printer_id,
                        )
                cached_frame = _stage22_finish_frames.pop(printer_id, None)
                if cached_frame:
                    # Already rotated by the producer (#2708) — rotating again
                    # here would undo the fix on the banked-frame path, whose
                    # bytes reach the cache having been rotated once already.
                    photos_dir = archive_dir / "photos"
                    photos_dir.mkdir(parents=True, exist_ok=True)
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    photo_filename = f"finish_{timestamp}_{uuid.uuid4().hex[:8]}.jpg"
                    photo_path = photos_dir / photo_filename
                    await asyncio.to_thread(photo_path.write_bytes, cached_frame)
                    logger.info(
                        "[PHOTO-BG] Saved stage-22 pre-captured frame: %s (%d bytes)",
                        photo_filename,
                        len(cached_frame),
                    )

            # #2547: the timelapse path reaches the live grab below whenever the
            # video hasn't landed in time — the documented usual outcome on
            # P1-series, where transfers are slowest. `on_finish_photo_moment`
            # returned early for those prints without raising the plate, so
            # without this the photo that actually ships in the notification is
            # of an already-dropped plate: exactly the framing #1145/#1397/#1565
            # asked us to fix. The archive still gets the better video frame
            # later; this is about the image the user is sent.
            #
            # Gated on `timelapse_was_active` precisely because that is the
            # condition under which the producer skipped. On every other path it
            # has already raised and lowered the plate, and repeating that here
            # would be a second pointless round trip.
            if (
                not photo_filename
                and data.get("timelapse_was_active")
                and not print_dispatch_context.end_gcode_injected(printer_id)
            ):
                try:
                    async with async_session() as db:
                        from backend.app.api.routes.settings import get_setting

                        restore_setting = await get_setting(db, "finish_photo_restore_plate")
                    if restore_setting is None or restore_setting.lower() == "true":
                        park_z = await _raise_plate_for_finish_photo(
                            printer_id, data, logger, bound_archive_id, notify_plate_id
                        )
                except Exception as e:
                    logger.warning("[PLATE-RESTORE] printer %s: restore failed: %s", printer_id, e)

            # Fallback chain: external camera → buffered live frame →
            # fresh RTSP capture. Only runs if the timelapse path above
            # didn't already produce a photo.
            # Chamber light for the live capture below (#1655).
            async with camera_light(printer if not photo_filename else None):
                if not photo_filename:
                    if printer.external_camera_enabled and printer.external_camera_url:
                        logger.info("[PHOTO-BG] Using external camera")
                        from backend.app.api.routes.camera import live_frame_for_capture
                        from backend.app.services.external_camera import capture_frame

                        # #2707: the second half of the finish-photo failure — the
                        # pre-capture and this fallback both collided with the live
                        # view. None here continues down the fallback chain.
                        defer, buffered = live_frame_for_capture(printer_id)
                        if defer:
                            frame_data = buffered
                        else:
                            frame_data = await capture_frame(
                                printer.external_camera_url,
                                printer.external_camera_type or "mjpeg",
                                snapshot_url=printer.external_camera_snapshot_url,
                            )
                        if frame_data:
                            frame_data = _apply_camera_rotation(frame_data, printer, logger)
                            photos_dir = archive_dir / "photos"
                            photos_dir.mkdir(parents=True, exist_ok=True)
                            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                            photo_filename = f"finish_{timestamp}_{uuid.uuid4().hex[:8]}.jpg"
                            photo_path = photos_dir / photo_filename
                            await asyncio.to_thread(photo_path.write_bytes, frame_data)
                            logger.info("[PHOTO-BG] Saved external camera frame: %s", photo_filename)
                    else:
                        # A live view: its frame, waiting for the first while it
                        # starts, and no capture of our own, which would open a
                        # second camera connection and blank the view (#4063).
                        from backend.app.api.routes.camera import wait_for_live_frame

                        streaming, buffered_frame = await wait_for_live_frame(printer_id)

                        if streaming and not buffered_frame:
                            logger.info("[PHOTO-BG] Live view has no frame yet; not opening a second connection")
                        elif buffered_frame:
                            # Use frame from active stream
                            logger.info("[PHOTO-BG] Using buffered frame from active stream")
                            buffered_frame = _apply_camera_rotation(buffered_frame, printer, logger)
                            photos_dir = archive_dir / "photos"
                            photos_dir.mkdir(parents=True, exist_ok=True)
                            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                            photo_filename = f"finish_{timestamp}_{uuid.uuid4().hex[:8]}.jpg"
                            photo_path = photos_dir / photo_filename
                            await asyncio.to_thread(photo_path.write_bytes, buffered_frame)
                            logger.info("[PHOTO-BG] Saved buffered frame: %s", photo_filename)
                        else:
                            # No active stream - capture new frame
                            from backend.app.services.camera import capture_finish_photo

                            photo_filename = await capture_finish_photo(
                                printer_id=printer_id,
                                ip_address=printer.ip_address,
                                access_code=printer.access_code,
                                model=printer.model,
                                archive_dir=archive_dir,
                                rotation=getattr(printer, "camera_rotation", 0),
                            )

            # Write phase: attach the photo in a fresh short-lived session.
            if photo_filename:
                async with async_session() as db:
                    from backend.app.models.archive import PrintArchive
                    from backend.app.services.print_log import add_run_photo, run_of

                    arch = await db.get(PrintArchive, archive_id)
                    # The ended print's own list takes it too: the archive's
                    # holds every print's.
                    run = await run_of(db, archive_id, completed_run_id) if completed_run_id is not None else None
                    if arch is not None:
                        # A new list: appended in place, the ORM sees no
                        # change and a second print's photo is never saved.
                        photos = list(arch.photos or [])
                        photos.append(photo_filename)
                        arch.photos = photos
                        add_run_photo(run, photo_filename)
                        await db.commit()
                logger.info("[PHOTO-BG] Saved: %s", photo_filename)

            # The short wait above is bounded so a slow printer can't hold up
            # the print-complete notification, which is what the caller is
            # blocking on. When it ran out with the video still on its way,
            # keep waiting off to the side and swap the better frame into the
            # archive once it arrives (#2704 follow-up) — otherwise P1-series
            # users, whose videos routinely take minutes to transfer, never get
            # the pre-bed-drop framing this path exists to provide.
            #
            # Spawned here rather than at the point the wait gave up: both this
            # function and the upgrade do a read-modify-write on `photos`, and
            # the live-camera fallback above can take tens of seconds. Starting
            # the upgrade before that write means the two can interleave and one
            # silently drops the other's entry, leaving a JPEG on disk that the
            # gallery never lists.
            if timelapse_still_pending:
                from backend.app.services import archive_work

                spawn_background_task(
                    archive_work.held_while(
                        archive_id,
                        _upgrade_finish_photo_from_timelapse(
                            archive_id,
                            archive_dir,
                            rotation=getattr(printer, "camera_rotation", 0),
                            run_id=completed_run_id,
                            replace=photo_filename,
                        ),
                    ),
                    name=f"finish-photo-upgrade-{archive_id}",
                )

            return photo_filename
        except Exception as e:
            logger.warning("[PHOTO-BG] Failed: %s", e)
            return None
        finally:
            # #2547: we raised the plate, so we owe the move back down — even if
            # the capture in between threw. Otherwise the user finds the print
            # pinned under the nozzle.
            if park_z is not None:
                try:
                    _park_plate_after_finish_photo(printer_id, park_z, logger)
                except Exception as e:
                    logger.warning("[PLATE-RESTORE] printer %s: could not lower plate: %s", printer_id, e)

    spawn_background_task(_background_energy_and_charge(), name="background-energy-calc")
    # Photo capture task - result will be used by notifications
    photo_task = spawn_background_task(_background_finish_photo(), name="background-finish-photo")
    log_timing("Background tasks scheduled (energy, photo)")

    # Also run smart plug, notifications, and maintenance as background tasks
    print_status = data.get("status", "completed")

    async def _background_smart_plug():
        """Handle smart plug automation in background."""
        try:
            logger.info("[AUTO-OFF-BG] Starting smart plug automation for printer %s", printer_id)
            async with async_session() as db:
                await smart_plug_manager.on_print_complete(printer_id, print_status, db)
                logger.info("[AUTO-OFF-BG] Completed")
        except Exception as e:
            logger.warning("[AUTO-OFF-BG] Failed: %s", e)

    async def _background_notifications(finish_photo_filename: str | None = None):
        """Send print complete notifications in background."""
        try:
            logger.info(
                "[NOTIFY-BG] Starting notifications for printer %s, photo=%s", printer_id, finish_photo_filename
            )
            async with async_session() as db:
                from backend.app.models.archive import PrintArchive
                from backend.app.models.printer import Printer

                result = await db.execute(select(Printer).where(Printer.id == printer_id))
                printer = result.scalar_one_or_none()
                printer_name = printer.name if printer else f"Printer {printer_id}"

                archive_data = None
                if archive_id:
                    from backend.app.models.print_log import PrintLogEntry

                    archive_result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
                    archive = archive_result.scalar_one_or_none()
                    # The run that ended: the archive shows its latest, which
                    # with another plate of it printing elsewhere is not this.
                    run = await db.get(PrintLogEntry, completed_run_id) if completed_run_id is not None else None
                    run_started = run.started_at if run is not None else archive.started_at if archive else None
                    run_completed = run.completed_at if run is not None else archive.completed_at if archive else None
                    if archive:
                        # Actual elapsed time from started_at/completed_at when both are
                        # populated (every terminal status sets completed_at after #1198).
                        # Falls back to None so the notification path can decide whether to
                        # render the slicer estimate as a last resort.
                        actual_time_seconds = None
                        # Unknown for a completion reconciled at reconnect: the
                        # print ended while the printer was offline and
                        # completed_at is the reconnect, so the gap would read
                        # as the duration -- 14 h for a night offline (DB-C9).
                        # An estimated end (#3310) gives the estimate.
                        if (
                            run_started
                            and run_completed
                            and (not data.get("_reconciled") or data.get("_reconciled_completed_at"))
                        ):
                            elapsed = (run_completed - run_started).total_seconds()
                            if elapsed > 0:
                                actual_time_seconds = int(elapsed)

                        archive_data = {
                            "print_time_seconds": archive.print_time_seconds,
                            "actual_time_seconds": actual_time_seconds,
                            "actual_filament_grams": archive.filament_used_grams,
                            "failure_reason": run.failure_reason if run is not None else archive.failure_reason,
                            "created_by_id": archive.created_by_id,
                        }

                        # Scale filament usage for partial prints
                        if print_status != "completed" and archive.filament_used_grams:
                            progress = data.get("progress") or 0
                            scale = _partial_progress_scale(progress)
                            archive_data["actual_filament_grams"] = round(archive.filament_used_grams * scale, 1)
                            archive_data["progress"] = progress

                        # Pass per-slot data from archive.extra_data
                        if archive.extra_data and archive.extra_data.get("filament_slots"):
                            slots = archive.extra_data["filament_slots"]
                            if print_status != "completed":
                                scale = _partial_progress_scale(data.get("progress"))
                                slots = [{**s, "used_g": round(s["used_g"] * scale, 1)} for s in slots]
                            archive_data["filament_slots"] = slots

                        # Scope project-summed totals down to the plate that was
                        # actually printed — see _scope_notification_archive_data_to_plate
                        # for the why (#1785).
                        archive_data = _scope_notification_archive_data_to_plate(
                            archive_data,
                            archive.file_path,
                            notify_plate_id,
                            print_status,
                            data.get("progress"),
                            app_settings.base_dir,
                        )

                        # Enrich filament_grams from usage_results when archive has no 3MF data
                        if not archive_data.get("actual_filament_grams") and usage_results:
                            total_from_usage = sum(r.get("weight_used", 0) for r in usage_results)
                            if total_from_usage > 0:
                                archive_data["actual_filament_grams"] = round(total_from_usage, 1)

                        # Pass usage tracker results for AMS slot info in notifications
                        if usage_results:
                            archive_data["usage_results"] = usage_results
                        # Which archive and print it was (archive redesign).
                        archive_data["archive_id"] = archive_id
                        archive_data["run_id"] = completed_run_id
                        # Add finish photo URL and image bytes if available
                        if finish_photo_filename:
                            photo_url, photo_bytes = await _finish_photo_for_notification(
                                db, archive, archive_id, finish_photo_filename
                            )
                            if photo_url:
                                archive_data["finish_photo_url"] = photo_url
                            if photo_bytes:
                                archive_data["image_data"] = photo_bytes

                if not await _kill_switch_notification_already_sent(kill_switch_notification_task):
                    await notification_service.on_print_complete(
                        printer_id, printer_name, print_status, data, db, archive_data=archive_data
                    )
                else:
                    logger.info("[NOTIFY-BG] Skipped duplicate kill-switch provider notification")

                # Post-print outcome confirmation (#1898). Runs in this
                # background task so the finish photo fetched above rides
                # along with the prompt.
                if print_status == "completed" and archive_id:
                    await _dispatch_outcome_confirmation_safely(
                        db, printer_id, printer_name, data, archive_id, archive_data, run_id=completed_run_id
                    )

                # Send user-specific email notification
                if archive_data:
                    created_by_id = archive_data.get("created_by_id")
                    raw_filename = data.get("subtask_name") or data.get("filename", "Unknown")
                    await _dispatch_user_print_email(
                        print_status,
                        created_by_id,
                        printer_name,
                        raw_filename,
                        db,
                        image_data=archive_data.get("image_data"),
                        finish_photo_url=archive_data.get("finish_photo_url"),
                    )

                logger.info("[NOTIFY-BG] Completed")
        except Exception as e:
            logger.error("[NOTIFY-BG] Failed: %s", e, exc_info=True)

    async def _background_maintenance_check():
        """Check for maintenance due in background."""
        if print_status not in MAINTENANCE_CHECK_STATUSES:
            return
        try:
            logger.info("[MAINT-BG] Starting maintenance check for printer %s", printer_id)
            async with async_session() as db:
                from backend.app.models.printer import Printer

                result = await db.execute(select(Printer).where(Printer.id == printer_id))
                printer = result.scalar_one_or_none()
                printer_name = printer.name if printer else f"Printer {printer_id}"

                await ensure_default_types(db)
                overview = await _get_printer_maintenance_internal(printer_id, db, commit=True)

                attention = [
                    item for item in overview.maintenance_items if item.enabled and (item.is_due or item.is_warning)
                ]
                items_needing_attention = [
                    {"name": item.maintenance_type_name, "is_due": item.is_due, "is_warning": item.is_warning}
                    for item in attention
                ]

                if items_needing_attention:
                    await notification_service.on_maintenance_due(printer_id, printer_name, items_needing_attention, db)
                    logger.info("[MAINT-BG] Sent notification: %s items need attention", len(items_needing_attention))

                    # MQTT relay - publish maintenance alerts
                    for item in attention:
                        current_value, threshold, unit = maintenance_alert_values(item)
                        try:
                            await mqtt_relay.on_maintenance_alert(
                                printer_id=printer_id,
                                printer_name=printer_name,
                                maintenance_type=item.maintenance_type_name,
                                current_value=current_value,
                                threshold=threshold,
                                unit=unit,
                            )
                        except Exception:
                            pass  # Don't fail if MQTT fails
                else:
                    logger.info("[MAINT-BG] Completed (no items need attention)")
        except Exception as e:
            logger.warning("[MAINT-BG] Failed: %s", e)

    spawn_background_task(_background_smart_plug(), name="background-smart-plug")
    spawn_background_task(_background_maintenance_check(), name="background-maintenance-check")

    # Notification task waits for photo capture to complete first (with timeout).
    # When a timelapse was recording, photo sourcing polls the per-print
    # timelapse for up to 60s (#1397) — extend the budget so the notification
    # carries the correct bed-up photo instead of falling through to the
    # live-cam grab. Adds ~30s of notification latency at worst on slow links.
    #
    # #2547: both budgets now have to cover a plate restore as well.
    #
    # Without timelapse, the wait is on the moment producer, which raises the
    # plate before its grab — so this has to outlast that producer's own budget.
    #
    # With timelapse, the capture polls up to
    # `_FINISH_PHOTO_TIMELAPSE_POLL_TIMEOUT_SECONDS` for the video and only then
    # falls back to a live grab, which is the case that raises the plate. At the
    # old flat 75s that fallback was guaranteed to be cut off mid-settle, so the
    # restore would have moved the plate for a photo nobody waited for.
    photo_wait_timeout = (
        _FINISH_PHOTO_TIMELAPSE_POLL_TIMEOUT_SECONDS + _FINISH_PHOTO_PRODUCER_WAIT_SECONDS
        if data.get("timelapse_was_active")
        else _FINISH_PHOTO_PRODUCER_WAIT_SECONDS + 15
    )

    async def _photo_then_notify():
        """Wait for photo capture, then send notification with photo URL."""
        finish_photo = None
        try:
            finish_photo = await asyncio.wait_for(photo_task, timeout=photo_wait_timeout)
            logger.info("[PHOTO-NOTIFY] Photo task returned: %s", finish_photo)
        except TimeoutError:
            logger.warning(
                "[PHOTO-NOTIFY] Photo capture timed out after %ss, sending notification without photo",
                photo_wait_timeout,
            )
        except Exception as e:
            logger.warning("[PHOTO-NOTIFY] Photo task failed: %s", e)
        try:
            await _background_notifications(finish_photo)
        except Exception as e:
            logger.error("[PHOTO-NOTIFY] Notification sending failed: %s", e, exc_info=True)

    spawn_background_task(_photo_then_notify(), name="photo-then-notify")

    # Stitch external camera layer timelapse if session was active
    print_status = data.get("status", "completed")

    # Decided now, while the session is still there: the stitch below takes it
    # out of _active_sessions long before the printer's video is downloaded.
    # A completed print with captured frames gets a layer timelapse that
    # replaces the printer's video on the archive, so the printer keeps its
    # own copy instead of losing it everywhere (#3787).
    from backend.app.services.layer_timelapse import get_session as get_layer_timelapse_session

    layer_session = get_layer_timelapse_session(printer_id)
    keep_timelapse_on_printer = (
        print_status == "completed" and layer_session is not None and layer_session.frame_count > 0
    )

    async def _background_layer_timelapse():
        """Stitch layer timelapse and attach to archive."""
        from backend.app.services.layer_timelapse import cancel_session, on_print_complete as tl_complete

        try:
            if print_status == "completed":
                logger.info("[LAYER-TL] Stitching layer timelapse for printer %s", printer_id)
                # The run the frames belong to, read before the stitch: it can
                # take long enough for the archive to start printing again.
                run_started_at = None
                if archive_id:
                    async with async_session() as db:
                        run_archive = await ArchiveService(db).get_archive(archive_id)
                        run_started_at = run_archive.started_at if run_archive else None
                timelapse_path = await tl_complete(printer_id)
                if timelapse_path and archive_id:
                    await _attach_layer_timelapse(
                        archive_id, timelapse_path, notify_plate_id, run_started_at, run_id=completed_run_id
                    )
                elif timelapse_path:
                    # Timelapse created but no archive - just clean up
                    await asyncio.to_thread(timelapse_path.unlink, missing_ok=True)
            else:
                # Print failed or cancelled - cancel timelapse session
                cancel_session(printer_id)
                logger.info(
                    "[LAYER-TL] Cancelled layer timelapse for printer %s (status: %s)", printer_id, print_status
                )
        except Exception as e:
            logger.warning("[LAYER-TL] Failed: %s", e)
            # A completed print's session left _active_sessions when its stitch
            # began: the one there now belongs to the next print, which may have
            # started during the stitch, and must not lose its frames.
            if print_status != "completed":
                try:
                    cancel_session(printer_id)
                except Exception:
                    pass  # Best-effort timelapse session cancellation on error

    from backend.app.services import archive_work

    # Held through the stitch, which can take longer than a merge waits after
    # a print (archive redesign P2).
    layer_timelapse = _background_layer_timelapse()
    if archive_id:
        layer_timelapse = archive_work.held_while(archive_id, layer_timelapse)
    spawn_background_task(layer_timelapse, name="background-layer-timelapse")

    log_timing("All background tasks scheduled")

    # Auto-scan for timelapse if recording was active during the print. A
    # failed or cancelled print gets one too: the printer writes the video of
    # the run so far when it stops (measured on an H2C, #3481), and that video
    # is how the user sees what went wrong. A model that writes none costs one
    # poll that finds nothing new.
    if archive_id and data.get("timelapse_was_active"):
        logger.info("[TIMELAPSE] Timelapse was active during print, scheduling auto-scan for archive %s", archive_id)
        # Schedule timelapse scan as background task with retries
        # The printer needs time to encode the video after print completion
        _schedule_timelapse_scan(
            archive_id,
            printer_id,
            plate_id=notify_plate_id,
            run_id=completed_run_id,
            keep_on_printer=keep_timelapse_on_printer,
        )
        log_timing("Timelapse scan scheduled")

    logger.info("[CALLBACK] on_print_complete finished for printer %s, archive %s", printer_id, archive_id)


# AMS sensor history recording
_ams_history_task: asyncio.Task | None = None
AMS_HISTORY_INTERVAL = 300  # Record every 5 minutes
AMS_HISTORY_RETENTION_DAYS = 30  # Keep data for 30 days


def _retention_days(stored: str | None, default: int) -> int:
    """A history retention setting as days to keep: at least 1, the default
    when unset or unreadable. A stored 0 or less (the API took one before it
    had a minimum) would put the cutoff at now and delete all history."""
    try:
        return max(1, int(stored)) if stored is not None else default
    except (TypeError, ValueError):
        return default


_ams_cleanup_counter = 0  # Track recordings to trigger periodic cleanup
# Track alarm cooldowns (printer_id:ams_id:type -> last_alarm_time)
_ams_alarm_cooldown: dict[str, datetime] = {}
AMS_ALARM_COOLDOWN_MINUTES = 60  # Don't send same alarm more than once per hour
# (printer_id, ams_id) already reported as sending the drop index and no
# percentage. Logged once each so a supported printer that turns out to do this
# shows up in a support bundle rather than as a user wondering where the
# humidity reading went -- see the note at the read site below (#3140).
_ams_index_only_logged: set[tuple[int, int]] = set()


def _resolve_temp_alarm_threshold(fair_threshold: float, raw_alarm_value: str | None) -> float:
    """Temperature at which the AMS alarm fires, falling back to the display band.

    ``ams_temp_fair`` decides when the AMS card turns amber. It used to decide
    when a notification was sent as well, which is why a room above it made the
    alarm fire once an hour for as long as the weather lasted -- and the only way
    to stop that was to raise the display band and lose the colour that says the
    unit is warm (#2905).

    Unset resolves to the fair threshold, so an install that never sets one is
    unchanged. Settings storage stringifies ``None`` to the literal ``"None"``,
    so that arrives here as a string and is handled by the same branch as any
    other unparseable value -- there is no separate sentinel to keep in sync.

    A non-positive value is refused rather than honoured: zero would alarm
    permanently, and it is far more likely to be a cleared field than a
    deliberate choice.
    """
    if raw_alarm_value is None:
        return fair_threshold
    try:
        value = float(raw_alarm_value)
    except (TypeError, ValueError):
        return fair_threshold
    if not math.isfinite(value) or value <= 0:
        return fair_threshold
    return value


# Per-AMS "drying was live at" latch that suppresses the high-temperature alarm
# through a cycle and the cool-down after it (#1802). Stored in the settings
# table rather than alongside _ams_alarm_cooldown above, because a restart
# partway through a cool-down would otherwise resume alarming about heat the
# user asked for — the same internal-timestamp-row pattern as
# support.py's debug_logging_enabled_at.
AMS_DRYING_LATCH_KEY = "ams_drying_alarm_latch"

# Upper bound on that suppression. The latch normally clears as soon as the unit
# reads at or below the threshold; see utils.ams_drying for why this cap only
# matters when it never does.
AMS_DRYING_GRACE_MINUTES = 120


async def _load_ams_drying_latch(db) -> dict[str, datetime]:
    """Read the persisted per-AMS drying latch, dropping entries out of window.

    Anything older than the grace cap would expire on its next visit anyway, so
    discarding it here costs nothing and stops rows for deleted printers from
    accumulating.

    Stamps ahead of now get two defences, because a box whose clock jumps
    backwards (a Pi with no RTC coming up before NTP) writes them: wildly future
    ones are discarded outright, and the rest are clamped to now. Without the
    clamp the cap would measure from a moment that has not happened yet and hold
    the alarm quiet for the skew on top of the cap. One unnecessary notification
    after a clock jump is a far better failure than an alarm silently disabled
    for hours.
    """
    from backend.app.models.settings import Settings

    result = await db.execute(select(Settings).where(Settings.key == AMS_DRYING_LATCH_KEY))
    setting = result.scalar_one_or_none()
    if not setting or not setting.value:
        return {}
    try:
        raw = json.loads(setting.value)
    except (ValueError, TypeError):
        return {}  # Corrupted row → no latch, alarms behave as they did before
    if not isinstance(raw, dict):
        return {}

    now = datetime.now(timezone.utc)
    window = timedelta(minutes=AMS_DRYING_GRACE_MINUTES)
    latch: dict[str, datetime] = {}
    for key, value in raw.items():
        try:
            stamp = datetime.fromisoformat(str(value))
        except (ValueError, TypeError):
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if not (now - window <= stamp <= now + window):
            continue
        # Nothing may sit in the future: suppression is measured as now minus
        # the stamp, so a stamp ahead of now would extend it by the skew on top
        # of the cap. Clamping the survivors keeps the cap an actual cap.
        latch[str(key)] = min(stamp, now)
    return latch


async def _save_ams_drying_latch(db, latch: dict[str, datetime]) -> None:
    """Persist the latch, writing only when it actually changed.

    Adds the session change but does not commit — the caller's own commit
    carries it, so the latch lands in the same transaction as the sensor rows
    that produced it.
    """
    from backend.app.models.settings import Settings

    payload = json.dumps({key: stamp.isoformat() for key, stamp in sorted(latch.items())})
    result = await db.execute(select(Settings).where(Settings.key == AMS_DRYING_LATCH_KEY))
    setting = result.scalar_one_or_none()
    if setting is None:
        # Don't create the row on installs that never dry anything.
        if payload != "{}":
            db.add(Settings(key=AMS_DRYING_LATCH_KEY, value=payload))
    elif setting.value != payload:
        setting.value = payload


def _ams_has_filament(ams_data: dict) -> bool:
    """True if this AMS unit has at least one tray slot holding filament.

    Bambu firmware reports loaded slots via `tray_exist_bits`, a per-AMS hex
    bitmap (one bit per tray slot — bit set = spool present). Empty AMS units
    still report sensor readings, but those readings are ambient and not
    actionable: no filament to dry, no humidity to push down. #1619 — gate
    humidity/temperature alarms on this check so empty units don't generate
    hourly noise. Sensor history still records regardless so the UI charts
    stay continuous.

    Fallback path inspects the `tray` array's `tray_type` fields for setups
    where `tray_exist_bits` is missing (some early-connection pushall shapes).
    """
    bits = ams_data.get("tray_exist_bits")
    if isinstance(bits, str) and bits.strip():
        try:
            return int(bits, 16) > 0
        except ValueError:
            pass
    trays = ams_data.get("tray")
    if isinstance(trays, list):
        return any(
            isinstance(t, dict) and isinstance(t.get("tray_type"), str) and t["tray_type"].strip() for t in trays
        )
    return False


async def record_ams_history():
    """Background task to record AMS humidity and temperature data."""
    logger = logging.getLogger(__name__)

    # Wait a short time for MQTT connections to establish on startup
    await asyncio.sleep(10)

    while True:
        try:
            from backend.app.models.ams_history import AMSSensorHistory
            from backend.app.models.printer import Printer
            from backend.app.models.settings import Settings

            async with async_session() as db:
                # Get all active printers
                result = await db.execute(select(Printer).where(Printer.is_active.is_(True)))
                printers = result.scalars().all()

                # Get alarm thresholds from settings
                humidity_threshold = 60.0  # Default: fair threshold
                temp_fair_threshold = 35.0  # Display band default (ams_temp_fair)
                result = await db.execute(select(Settings).where(Settings.key == "ams_humidity_fair"))
                setting = result.scalar_one_or_none()
                if setting:
                    try:
                        humidity_threshold = float(setting.value)
                    except (ValueError, TypeError):
                        pass  # Keep default threshold if stored value is invalid
                result = await db.execute(select(Settings).where(Settings.key == "ams_temp_fair"))
                setting = result.scalar_one_or_none()
                if setting:
                    try:
                        temp_fair_threshold = float(setting.value)
                    except (ValueError, TypeError):
                        pass  # Keep default threshold if stored value is invalid

                # The alarm gets its own threshold, seeded from the resolved fair
                # value so an install that has never set one behaves exactly as
                # it did before (#2905). ams_temp_fair decides when the card turns
                # amber; 35 C is a reasonable place to change a colour and not a
                # reasonable place to page someone. A room above it makes the
                # alarm fire once an hour for as long as the weather lasts, and
                # the only way to stop it was to raise the display band and lose
                # the colour that says the unit is warm.
                #
                # An unset value is stored as the literal "None", which the except
                # below swallows the same way it swallows garbage -- so the
                # fallback costs nothing and needs no sentinel of its own.
                result = await db.execute(select(Settings).where(Settings.key == "ams_temp_alarm"))
                setting = result.scalar_one_or_none()
                temp_alarm_threshold = _resolve_temp_alarm_threshold(
                    temp_fair_threshold, setting.value if setting else None
                )

                # Per-filament humidity threshold overrides (#1605) — resolved
                # per-AMS below from the loaded tray types. Reuses the same
                # resolver as the auto-drying scheduler so behavior stays in
                # lockstep across both consumers.
                from backend.app.services.print_scheduler import PrintScheduler

                per_type_humidity_thresholds: dict[str, int] = {}
                result = await db.execute(select(Settings).where(Settings.key == "ams_humidity_thresholds"))
                setting = result.scalar_one_or_none()
                if setting and setting.value:
                    try:
                        raw = json.loads(setting.value)
                        if isinstance(raw, dict):
                            for k, v in raw.items():
                                try:
                                    per_type_humidity_thresholds[str(k).upper() if k != "default" else "default"] = int(
                                        v
                                    )
                                except (TypeError, ValueError):
                                    continue
                    except (ValueError, TypeError):
                        pass  # Invalid JSON → no overrides, fall through to global threshold

                # Per-AMS drying latch (#1802), loaded once per pass and written
                # back below only if a unit changed it.
                drying_latch = await _load_ams_drying_latch(db)
                drying_latch_before = dict(drying_latch)

                recorded_count = 0
                for printer in printers:
                    # Get current state from printer manager
                    state = printer_manager.get_status(printer.id)
                    if not state or not state.connected or not state.raw_data:
                        continue  # Skip disconnected printers - don't use stale data

                    raw_data = state.raw_data
                    if "ams" not in raw_data or not isinstance(raw_data["ams"], list):
                        continue

                    # Record data for each AMS unit
                    for ams_data in raw_data["ams"]:
                        ams_id = int(ams_data.get("id", 0))

                        # Percentage only. The 1-5 index is inverted, so
                        # charting it as a percentage drew the wettest units as
                        # the driest (#3140); a unit that reports no percentage
                        # leaves a gap in the chart instead. See
                        # utils/ams_humidity.
                        humidity = ams_humidity_percent(ams_data)

                        # No supported printer is known to send the index
                        # alone -- the report came from unsupported firmware,
                        # and no install has been seen using the old fallback.
                        # "Known" is doing work there, so say so once per unit:
                        # the alternative is a silent blank card.
                        if humidity is None and ams_data.get("humidity") is not None:
                            unit_key = (printer.id, ams_id)
                            if unit_key not in _ams_index_only_logged:
                                _ams_index_only_logged.add(unit_key)
                                logger.info(
                                    "[%s] AMS %d reports the 1-5 humidity index but no usable humidity_raw "
                                    "percentage. The index is inverted and is not shown as a percentage "
                                    "(#3140), so this unit has no humidity reading, chart or alarm. "
                                    "Please report this with the printer and AMS firmware versions.",
                                    printer.name,
                                    ams_id,
                                )

                        # Get temperature
                        temperature = None
                        temp_str = ams_data.get("temp")
                        if temp_str is not None:
                            try:
                                temperature = float(temp_str)
                            except (ValueError, TypeError):
                                pass  # Skip unparseable temperature value

                        # Skip if no data
                        if humidity is None and temperature is None:
                            continue

                        # Record the data point
                        history = AMSSensorHistory(
                            printer_id=printer.id,
                            ams_id=ams_id,
                            humidity=humidity,
                            # Both columns hold the same reading now that the
                            # index can no longer reach ``humidity``. Writing it
                            # through the same value also stops a genuine 0%
                            # from being stored as NULL, which the old truthiness
                            # test did.
                            humidity_raw=humidity,
                            temperature=temperature,
                        )
                        db.add(history)
                        recorded_count += 1

                        # Generate AMS label and determine if it's AMS-HT (A, B, C, D or HT-A for AMS-Lite/Hub)
                        ams_type = unit_ams_type(ams_id, ams_data.get("info"))
                        is_ams_ht = ams_type == AmsType.N3S
                        ams_label = unit_label(ams_id, ams_type)

                        # Skip alarm dispatch for empty AMS units — humidity /
                        # temperature readings are ambient with no filament to
                        # protect, and the hourly notification just becomes
                        # noise. Sensor history was already recorded above so
                        # the UI charts stay continuous (#1619). Per-AMS check
                        # so a multi-AMS setup with one loaded + one empty
                        # still alarms on the loaded unit.
                        if not _ams_has_filament(ams_data):
                            continue

                        # Resolve per-filament humidity threshold for this AMS
                        # unit (#1605). Falls back to the global ams_humidity_fair
                        # when no per-type overrides are configured.
                        trays = ams_data.get("tray", []) or []
                        effective_humidity_threshold = float(
                            PrintScheduler.resolve_humidity_threshold(
                                trays, per_type_humidity_thresholds, int(humidity_threshold)
                            )
                        )

                        # Check humidity alarm (only if above threshold)
                        if humidity is not None and humidity > effective_humidity_threshold:
                            cooldown_key = f"{printer.id}:{ams_id}:humidity"
                            last_alarm = _ams_alarm_cooldown.get(cooldown_key)
                            now = datetime.now(timezone.utc)
                            if (
                                last_alarm is None
                                or (now - last_alarm).total_seconds() >= AMS_ALARM_COOLDOWN_MINUTES * 60
                            ):
                                _ams_alarm_cooldown[cooldown_key] = now
                                logger.info(
                                    f"Sending humidity alarm for {printer.name} {ams_label}: {humidity}% > {effective_humidity_threshold}%"
                                )
                                try:
                                    # Call different notification method based on AMS type
                                    if is_ams_ht:
                                        await notification_service.on_ams_ht_humidity_high(
                                            printer.id,
                                            printer.name,
                                            ams_label,
                                            humidity,
                                            effective_humidity_threshold,
                                            db,
                                        )
                                    else:
                                        await notification_service.on_ams_humidity_high(
                                            printer.id,
                                            printer.name,
                                            ams_label,
                                            humidity,
                                            effective_humidity_threshold,
                                            db,
                                        )
                                except Exception as e:
                                    logger.warning("Failed to send humidity alarm: %s", e)

                        # A drying cycle heats the unit far past ams_temp_fair on
                        # purpose — 45 C for PLA, 65 C for PETG, 85 C on an
                        # AMS-HT, against a 35 C default — so the alarm fired
                        # once an hour for the whole cycle and kept firing while
                        # the unit cooled back down (#1802). Latch on the
                        # firmware's own drying state and hold until the reading
                        # returns to normal. Humidity is deliberately left alone:
                        # it falls during drying, which is the whole point.
                        latch_key = f"{printer.id}:{ams_id}"
                        # The latch releases at `threshold`, so it takes the alarm
                        # number too. Handing it the display band would strand the
                        # latch on any unit that settles back above it -- a room
                        # where the AMS rests at 37.7 C never returns under a 35 C
                        # band, so the latch could only expire on the grace cap
                        # rather than releasing when the unit had actually cooled.
                        suppress_temp_alarm, new_latch = temperature_alarm_suppressed(
                            drying_active=is_drying_active(ams_data),
                            temperature=temperature,
                            threshold=temp_alarm_threshold,
                            latched_at=drying_latch.get(latch_key),
                            now=datetime.now(timezone.utc),
                            grace_minutes=AMS_DRYING_GRACE_MINUTES,
                        )
                        if new_latch is None:
                            drying_latch.pop(latch_key, None)
                        else:
                            drying_latch[latch_key] = new_latch

                        # Check temperature alarm (only if above threshold)
                        if temperature is not None and temperature > temp_alarm_threshold and not suppress_temp_alarm:
                            cooldown_key = f"{printer.id}:{ams_id}:temperature"
                            last_alarm = _ams_alarm_cooldown.get(cooldown_key)
                            now = datetime.now(timezone.utc)
                            if (
                                last_alarm is None
                                or (now - last_alarm).total_seconds() >= AMS_ALARM_COOLDOWN_MINUTES * 60
                            ):
                                _ams_alarm_cooldown[cooldown_key] = now
                                logger.info(
                                    f"Sending temperature alarm for {printer.name} {ams_label}: "
                                    f"{temperature}°C > {temp_alarm_threshold}°C"
                                )
                                try:
                                    # Call different notification method based on AMS type
                                    if is_ams_ht:
                                        # The reported threshold has to be the one
                                        # that fired, or the message says "> 35 °C"
                                        # while firing at 45.
                                        await notification_service.on_ams_ht_temperature_high(
                                            printer.id, printer.name, ams_label, temperature, temp_alarm_threshold, db
                                        )
                                    else:
                                        await notification_service.on_ams_temperature_high(
                                            printer.id, printer.name, ams_label, temperature, temp_alarm_threshold, db
                                        )
                                except Exception as e:
                                    logger.warning("Failed to send temperature alarm: %s", e)

                if drying_latch != drying_latch_before:
                    await _save_ams_drying_latch(db, drying_latch)

                await db.commit()
                if recorded_count > 0:
                    logger.info("Recorded %s AMS sensor history entries", recorded_count)

                # Periodic cleanup of old data (every ~288 recordings = ~24 hours at 5min interval)
                global _ams_cleanup_counter
                _ams_cleanup_counter += 1
                if _ams_cleanup_counter >= 288:
                    _ams_cleanup_counter = 0
                    # Get retention days from settings
                    from backend.app.models.settings import Settings

                    result = await db.execute(select(Settings).where(Settings.key == "ams_history_retention_days"))
                    setting = result.scalar_one_or_none()
                    retention_days = _retention_days(setting.value if setting else None, AMS_HISTORY_RETENTION_DAYS)

                    cutoff = utcnow_naive() - timedelta(days=retention_days)
                    result = await db.execute(delete(AMSSensorHistory).where(AMSSensorHistory.recorded_at < cutoff))
                    await db.commit()
                    if result.rowcount > 0:
                        logger.info(
                            f"Cleaned up {result.rowcount} old AMS sensor history entries (older than {retention_days} days)"
                        )

            # Wait until next recording interval
            await asyncio.sleep(AMS_HISTORY_INTERVAL)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("AMS history recording failed: %s", e)
            await asyncio.sleep(60)  # Wait a bit before retrying


def start_ams_history_recording():
    """Start the AMS history recording background task."""
    global _ams_history_task
    if _ams_history_task is None:
        _ams_history_task = asyncio.create_task(record_ams_history())
        logging.getLogger(__name__).info("AMS history recording started")


def stop_ams_history_recording():
    """Stop the AMS history recording background task."""
    global _ams_history_task
    if _ams_history_task:
        _ams_history_task.cancel()
        _ams_history_task = None
        logging.getLogger(__name__).info("AMS history recording stopped")


# Printer sensor history recording (nozzle / bed / chamber)
_printer_sensor_history_task: asyncio.Task | None = None
PRINTER_SENSOR_HISTORY_INTERVAL = 60  # Record every minute — heaters move faster than AMS humidity
PRINTER_SENSOR_HISTORY_RETENTION_DAYS = 30
_printer_sensor_cleanup_counter = 0
# Sensor kinds tracked in state.temperatures — these are the normalised keys the
# MQTT parser writes, so we don't need to handle per-model field aliases here
# (nozzle_temper / left_nozzle_temper / right_nozzle_temper / chamber_temper
# are all collapsed by services/bambu_mqtt.py before they reach this loop).
_SENSOR_KINDS = ("nozzle", "nozzle_2", "bed", "chamber")
_SENSOR_TARGET_KEYS = {
    "nozzle": "nozzle_target",
    "nozzle_2": "nozzle_2_target",
    "bed": "bed_target",
    "chamber": "chamber_target",
}


async def record_printer_sensor_history():
    """Background task to record nozzle / bed / chamber readings.

    Pulls from `state.temperatures` (already normalised across all printer
    models by the MQTT parser) rather than re-parsing raw_data, so we get
    free coverage of dual-nozzle H2D, sensor-only X1C chamber, etc.
    """
    logger = logging.getLogger(__name__)

    await asyncio.sleep(10)

    while True:
        try:
            from backend.app.models.printer import Printer
            from backend.app.models.printer_sensor_history import PrinterSensorHistory
            from backend.app.models.settings import Settings

            async with async_session() as db:
                result = await db.execute(select(Printer).where(Printer.is_active.is_(True)))
                printers = result.scalars().all()

                recorded_count = 0
                for printer in printers:
                    state = printer_manager.get_status(printer.id)
                    if not state or not state.connected:
                        continue

                    temps = getattr(state, "temperatures", None) or {}
                    if not isinstance(temps, dict):
                        continue

                    for kind in _SENSOR_KINDS:
                        if kind not in temps:
                            continue
                        try:
                            value = float(temps[kind])
                        except (ValueError, TypeError):
                            continue

                        target_raw = temps.get(_SENSOR_TARGET_KEYS[kind])
                        target_val: float | None = None
                        if target_raw is not None:
                            try:
                                target_val = float(target_raw)
                            except (ValueError, TypeError):
                                target_val = None

                        db.add(
                            PrinterSensorHistory(
                                printer_id=printer.id,
                                sensor_kind=kind,
                                value=value,
                                target=target_val,
                            )
                        )
                        recorded_count += 1

                await db.commit()
                if recorded_count > 0:
                    logger.debug("Recorded %s printer sensor history entries", recorded_count)

                # Periodic cleanup — once every ~24h at this interval.
                global _printer_sensor_cleanup_counter
                _printer_sensor_cleanup_counter += 1
                cleanup_every = max(1, (24 * 60 * 60) // PRINTER_SENSOR_HISTORY_INTERVAL)
                if _printer_sensor_cleanup_counter >= cleanup_every:
                    _printer_sensor_cleanup_counter = 0
                    result = await db.execute(
                        select(Settings).where(Settings.key == "printer_sensor_history_retention_days")
                    )
                    setting = result.scalar_one_or_none()
                    retention_days = _retention_days(
                        setting.value if setting else None, PRINTER_SENSOR_HISTORY_RETENTION_DAYS
                    )

                    cutoff = utcnow_naive() - timedelta(days=retention_days)
                    cleanup = await db.execute(
                        delete(PrinterSensorHistory).where(PrinterSensorHistory.recorded_at < cutoff)
                    )
                    await db.commit()
                    if cleanup.rowcount > 0:
                        logger.info(
                            "Cleaned up %s old printer sensor history entries (older than %s days)",
                            cleanup.rowcount,
                            retention_days,
                        )

            await asyncio.sleep(PRINTER_SENSOR_HISTORY_INTERVAL)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("Printer sensor history recording failed: %s", e)
            await asyncio.sleep(60)


def start_printer_sensor_history_recording():
    global _printer_sensor_history_task
    if _printer_sensor_history_task is None:
        _printer_sensor_history_task = asyncio.create_task(record_printer_sensor_history())
        logging.getLogger(__name__).info("Printer sensor history recording started")


def stop_printer_sensor_history_recording():
    global _printer_sensor_history_task
    if _printer_sensor_history_task:
        _printer_sensor_history_task.cancel()
        _printer_sensor_history_task = None
        logging.getLogger(__name__).info("Printer sensor history recording stopped")


# Printer runtime tracking
_runtime_tracking_task: asyncio.Task | None = None
RUNTIME_TRACKING_INTERVAL = 30  # Update every 30 seconds

# Printers the runtime tracker has seen connected since startup. One of them
# going offline clears its timestamp, so the time it was away is not counted
# when it comes back printing (DB-C5). A printer not yet seen -- still
# connecting after a restart -- keeps it for a grace period: a print that ran
# on through a Bambuddy restart is counted from the stored timestamp, as before.
_runtime_seen_connected: set[int] = set()
# A printer never seen connected this long after the tracker started is
# offline, not still connecting: its stored timestamp predates a gap too.
RUNTIME_STARTUP_GRACE_SECONDS = 120


async def track_printer_runtime():
    """Background task to track printer active runtime (RUNNING state only).

    PAUSE is intentionally excluded — the runtime counter feeds hours-based
    maintenance intervals (rod lubrication, belt checks, nozzle cleaning)
    which track mechanical wear. Pause time has no motion and no wear, so
    counting it inflates maintenance warnings (#1521).
    """
    logger = logging.getLogger(__name__)

    # Wait for MQTT connections to establish on startup
    await asyncio.sleep(15)
    started = time.monotonic()

    while True:
        try:
            from backend.app.models.printer import Printer

            # Fetch printer IDs in a short-lived read-only session
            async with async_session() as db:
                result = await db.execute(
                    select(Printer.id, Printer.name, Printer.runtime_seconds, Printer.last_runtime_update).where(
                        Printer.is_active.is_(True)
                    )
                )
                printer_rows = result.all()

            now = datetime.now(timezone.utc)
            updated_count = 0

            # Update each printer in its own short session to minimise write-lock
            # hold time and avoid blocking critical commits like queue status
            # updates (#897).
            for pid, pname, runtime_secs, last_update in printer_rows:
                state = printer_manager.get_status(pid)
                if not state:
                    logger.debug("[%s] Runtime tracking: no state available", pname)
                    continue
                if not state.connected:
                    logger.debug("[%s] Runtime tracking: not connected", pname)
                    offline = pid in _runtime_seen_connected or (
                        time.monotonic() - started > RUNTIME_STARTUP_GRACE_SECONDS
                    )
                    if offline and last_update is not None:
                        try:
                            async with async_session() as db:
                                printer = await db.get(Printer, pid)
                                if printer:
                                    printer.last_runtime_update = None
                                    await db.commit()
                        except Exception as e:
                            # Still marked: the next offline tick tries again.
                            logger.warning("[%s] Runtime tracking commit failed: %s", pname, e)
                            continue
                    _runtime_seen_connected.discard(pid)
                    continue
                _runtime_seen_connected.add(pid)

                needs_commit = False
                new_runtime = runtime_secs
                new_last_update = last_update

                if state.state == "RUNNING":
                    if last_update:
                        lu = last_update if last_update.tzinfo else last_update.replace(tzinfo=timezone.utc)
                        elapsed = (now - lu).total_seconds()
                        if elapsed > 0:
                            new_runtime = runtime_secs + int(elapsed)
                            updated_count += 1
                            needs_commit = True
                            logger.debug(
                                f"[{pname}] Runtime tracking: added {int(elapsed)}s, "
                                f"total={new_runtime}s ({new_runtime / 3600:.2f}h)"
                            )
                    else:
                        needs_commit = True
                        logger.debug("[%s] Runtime tracking: first active detection", pname)
                    new_last_update = now
                else:
                    if last_update is not None:
                        logger.debug(f"[{pname}] Runtime tracking: state={state.state}, clearing last_runtime_update")
                        new_last_update = None
                        needs_commit = True

                if needs_commit:
                    try:
                        async with async_session() as db:
                            result = await db.execute(select(Printer).where(Printer.id == pid))
                            printer = result.scalar_one_or_none()
                            if printer:
                                printer.runtime_seconds = new_runtime
                                printer.last_runtime_update = new_last_update
                                await db.commit()
                    except Exception as e:
                        logger.warning("[%s] Runtime tracking commit failed: %s", pname, e)

            if updated_count > 0:
                logger.debug("Updated runtime for %s printer(s)", updated_count)

        except asyncio.CancelledError:
            logger.info("Runtime tracking cancelled")
            break
        except Exception as e:
            logger.warning("Runtime tracking failed: %s", e)

        await asyncio.sleep(RUNTIME_TRACKING_INTERVAL)


def start_runtime_tracking():
    """Start the printer runtime tracking background task."""
    global _runtime_tracking_task
    if _runtime_tracking_task is None:
        _runtime_tracking_task = asyncio.create_task(track_printer_runtime())
        logging.getLogger(__name__).info("Printer runtime tracking started")


def stop_runtime_tracking():
    """Stop the printer runtime tracking background task."""
    global _runtime_tracking_task
    if _runtime_tracking_task:
        _runtime_tracking_task.cancel()
        _runtime_tracking_task = None
        logging.getLogger(__name__).info("Printer runtime tracking stopped")


# SpoolBuddy device watchdog
_spoolbuddy_watchdog_task: asyncio.Task | None = None
SPOOLBUDDY_WATCHDOG_INTERVAL = 15


async def _spoolbuddy_watchdog_loop():
    """Periodic check for SpoolBuddy devices that have gone offline."""
    from backend.app.api.routes.spoolbuddy import spoolbuddy_watchdog

    while True:
        try:
            await spoolbuddy_watchdog()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.getLogger(__name__).warning("SpoolBuddy watchdog failed: %s", e)
        await asyncio.sleep(SPOOLBUDDY_WATCHDOG_INTERVAL)


def start_spoolbuddy_watchdog():
    global _spoolbuddy_watchdog_task
    if _spoolbuddy_watchdog_task is None:
        _spoolbuddy_watchdog_task = asyncio.create_task(_spoolbuddy_watchdog_loop())
        logging.getLogger(__name__).info("SpoolBuddy watchdog started")


def stop_spoolbuddy_watchdog():
    global _spoolbuddy_watchdog_task
    if _spoolbuddy_watchdog_task:
        _spoolbuddy_watchdog_task.cancel()
        _spoolbuddy_watchdog_task = None
        logging.getLogger(__name__).info("SpoolBuddy watchdog stopped")


# Dead-MQTT-session recovery
#
# check_staleness() covers the "connected but silent" half-broken session. It
# does nothing once ``state.connected`` is False, and paho's own auto-reconnect
# is the only thing left watching at that point. When paho stops making
# progress there is no backstop at all: the #2732 bundle has a P1S drop on a
# keep-alive timeout at 02:19 and not reconnect until 11:24 — nine hours
# offline with the UI open the whole time, recovered only when something
# happened to nudge it.
#
# This loop is that backstop. It only touches printers that had a working
# session and lost it, and only when the MQTT port still answers — a printer
# that is simply switched off is left to paho, since rebuilding a client
# against an unreachable host achieves nothing and would fill the log every
# night.
_connection_watchdog_task: asyncio.Task | None = None
CONNECTION_WATCHDOG_INTERVAL = 60
# How long a printer must have been silent before we stop trusting paho.
# Comfortably above STALE_TIMEOUT (60 s) and the max reconnect backoff (30 s),
# so a session that is recovering on its own is never interrupted.
CONNECTION_WATCHDOG_OFFLINE_GRACE = 300
# Per-printer floor between rebuild attempts.
CONNECTION_WATCHDOG_RETRY_INTERVAL = 300
_connection_watchdog_last_attempt: dict[int, float] = {}
# Printers already reported as not answering in the current outage, so that
# line is written once per outage rather than every sweep (#3946).
_connection_watchdog_port_closed_noted: set[int] = set()


async def _recover_dead_printer_sessions() -> int:
    """Rebuild MQTT clients that have been offline too long to still be trying.

    Returns the number of printers a rebuild was attempted for (for tests and
    for the caller's logging). Never raises: one unreachable printer must not
    stop the sweep for the rest of the farm.
    """
    logger = logging.getLogger(__name__)
    from backend.app.services.printer_diagnostic import PORT_MQTT, check_port

    now = time.monotonic()
    recovered = 0

    for printer_id, client in list(printer_manager._clients.items()):
        try:
            if client.state.connected:
                _connection_watchdog_last_attempt.pop(printer_id, None)
                _connection_watchdog_port_closed_noted.discard(printer_id)
                continue

            # Time since the last inbound message is the age of the last known
            # good session — no extra bookkeeping needed, and it is the same
            # clock is_stale() reads. 0 means this client has never had one:
            # that is the initial-connect path, where paho retrying is the
            # correct and only behaviour, so leave it be.
            last_msg = client._last_message_time
            if not last_msg:
                continue
            offline_for = time.time() - last_msg
            if offline_for < CONNECTION_WATCHDOG_OFFLINE_GRACE:
                continue

            last_attempt = _connection_watchdog_last_attempt.get(printer_id)
            if last_attempt is not None and now - last_attempt < CONNECTION_WATCHDOG_RETRY_INTERVAL:
                continue

            # paho's network thread is what reconnects after a drop. Once it
            # has ended nothing ever will, so the client is rebuilt even for a
            # printer that is switched off: the new one keeps retrying and
            # connects when the printer comes back (#3946).
            thread_alive = client.network_thread_alive()
            if thread_alive and not await check_port(client.ip_address, PORT_MQTT):
                # Switched off, unplugged, or off the network. Paho's retry is
                # the right handler. Said once per outage, so a sweep that
                # skipped a printer is visible in the log (#3946).
                if printer_id not in _connection_watchdog_port_closed_noted:
                    _connection_watchdog_port_closed_noted.add(printer_id)
                    logger.info(
                        "[#2732] Printer %s offline for %.0fs and its MQTT port is not answering "
                        "— leaving the reconnect to paho",
                        printer_id,
                        offline_for,
                    )
                _connection_watchdog_last_attempt[printer_id] = now
                continue

            _connection_watchdog_last_attempt[printer_id] = now
            recovered += 1
            _connection_watchdog_port_closed_noted.discard(printer_id)
            if thread_alive:
                logger.warning(
                    "[#2732] Printer %s has been offline for %.0fs but answers on MQTT port %d — "
                    "rebuilding the client with a fresh session (last connect error: %s)",
                    printer_id,
                    offline_for,
                    PORT_MQTT,
                    client.last_connect_error or "none recorded",
                )
            else:
                logger.warning(
                    "[#3946] Printer %s has been offline for %.0fs and its MQTT network thread has "
                    "stopped, so nothing would reconnect it — rebuilding the client",
                    printer_id,
                    offline_for,
                )
            # Async context, so this takes the hard-reset path: fresh client_id,
            # paho's QoS 1 queue dropped. That matters — a project_file left
            # unacked on the dead session would otherwise replay into the new
            # one and trip 0500_4003 on the printer (#1136).
            client.force_reconnect_stale_session(f"offline for {offline_for:.0f}s, port still answering")
        except Exception as e:
            logger.warning("[#2732] Connection watchdog failed for printer %s: %s", printer_id, e)

    return recovered


async def _connection_watchdog_loop():
    logger = logging.getLogger(__name__)
    # Let the initial connects settle before judging anyone offline.
    await asyncio.sleep(CONNECTION_WATCHDOG_OFFLINE_GRACE)
    while True:
        try:
            await _recover_dead_printer_sessions()
        except asyncio.CancelledError:
            # Only a cancel of this task (shutdown) ends the loop. One raised
            # by something awaited inside the sweep used to end it as well,
            # silently, and with it every later recovery (#3946).
            task = asyncio.current_task()
            if task is None or task.cancelling():
                break
            logger.warning("Connection watchdog sweep was cancelled from inside; continuing")
        except Exception as e:
            logger.warning("Connection watchdog sweep failed: %s", e)
        await asyncio.sleep(CONNECTION_WATCHDOG_INTERVAL)


def start_connection_watchdog():
    global _connection_watchdog_task
    if _connection_watchdog_task is None:
        _connection_watchdog_task = asyncio.create_task(_connection_watchdog_loop())
        logging.getLogger(__name__).info("Printer connection watchdog started")


def stop_connection_watchdog():
    global _connection_watchdog_task
    if _connection_watchdog_task:
        _connection_watchdog_task.cancel()
        _connection_watchdog_task = None
        _connection_watchdog_last_attempt.clear()
        _connection_watchdog_port_closed_noted.clear()
        logging.getLogger(__name__).info("Printer connection watchdog stopped")


# Camera stream orphan cleanup
_camera_cleanup_task: asyncio.Task | None = None
CAMERA_CLEANUP_INTERVAL = 60


# Every this many camera cleanups (about an hour), the timelapse janitor too:
# kept frames of a failed stitch go after a day, not at the next restart.
TIMELAPSE_CLEANUP_EVERY = 60


async def _camera_cleanup_loop():
    """Periodically clean up orphaned ffmpeg processes and timelapse leftovers."""
    from backend.app.api.routes.camera import cleanup_orphaned_streams
    from backend.app.services.layer_timelapse import cleanup_orphaned_timelapse_sessions

    rounds = 0
    while True:
        try:
            rounds += 1
            await cleanup_orphaned_streams()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.getLogger(__name__).warning("Camera stream cleanup failed: %s", e)
        try:
            if rounds % TIMELAPSE_CLEANUP_EVERY == 0:
                await asyncio.to_thread(cleanup_orphaned_timelapse_sessions)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.getLogger(__name__).warning("Timelapse frames cleanup failed: %s", e)
        await asyncio.sleep(CAMERA_CLEANUP_INTERVAL)


def start_camera_cleanup():
    global _camera_cleanup_task
    if _camera_cleanup_task is None:
        _camera_cleanup_task = asyncio.create_task(_camera_cleanup_loop())
        logging.getLogger(__name__).info("Camera stream cleanup started")


def stop_camera_cleanup():
    global _camera_cleanup_task
    if _camera_cleanup_task:
        _camera_cleanup_task.cancel()
        _camera_cleanup_task = None
        logging.getLogger(__name__).info("Camera stream cleanup stopped")


# ---------------------------------------------------------------------------
# Expected-print TTL eviction
# ---------------------------------------------------------------------------


def _evict_stale_expected_prints() -> None:
    """Remove entries from _expected_prints / _expected_print_creators that are
    older than _EXPECTED_PRINT_TTL_SECONDS.

    This prevents unbounded growth when a print is registered (via
    register_expected_print) but on_print_start never fires — e.g. because the
    printer disconnects, the app restarts, or the print is started directly from
    the printer panel without going through the queue.
    """
    # Use monotonic time so the TTL is unaffected by system clock adjustments
    # (e.g. NTP sync, DST changes).
    # A print that ended without its archive being found at completion leaves
    # its id here; only running prints are owned.
    _owned_print_archive_ids.intersection_update(_active_prints.values())

    cutoff = time.monotonic() - _EXPECTED_PRINT_TTL_SECONDS
    stale_keys = [k for k, t in _expected_print_registered_at.items() if t < cutoff]
    if not stale_keys:
        return

    evicted: set[tuple[int, int]] = set()
    for key in stale_keys:
        archive_id = _expected_prints.pop(key, None)
        if archive_id is not None:
            evicted.add((key[0], archive_id))
        _expected_print_creators.pop(key, None)
        _expected_print_registered_at.pop(key, None)

    # Also clean up _print_ams_mappings and _print_plate_ids for archive_ids
    # that have no remaining live keys in _expected_prints (all variants
    # were just evicted) and are not printing right now. Print start pops
    # only the names the printer reported, so the "<base>.gcode" variant
    # outlives it; without the printing check its eviction two hours after
    # dispatch threw away a running print's plate, AMS mapping and cost
    # centre, which completion still reads (#3275).
    for printer_id, archive_id in evicted:
        if not _expected_or_printing_here(printer_id, archive_id):
            _drop_dispatch(printer_id, archive_id)

    logging.getLogger(__name__).info(
        "Evicted %d stale expected-print entries (TTL=%ds)", len(stale_keys), _EXPECTED_PRINT_TTL_SECONDS
    )


async def _expected_prints_cleanup_loop() -> None:
    """Background task: periodically evict stale expected-print entries."""
    while True:
        try:
            _evict_stale_expected_prints()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.getLogger(__name__).warning("Expected prints cleanup failed: %s", e)
        await asyncio.sleep(_EXPECTED_PRINT_CLEANUP_INTERVAL)


def start_expected_prints_cleanup() -> None:
    global _expected_prints_cleanup_task
    if _expected_prints_cleanup_task is None:
        _expected_prints_cleanup_task = asyncio.create_task(_expected_prints_cleanup_loop())
        logging.getLogger(__name__).info("Expected prints cleanup started")


def stop_expected_prints_cleanup() -> None:
    global _expected_prints_cleanup_task
    if _expected_prints_cleanup_task:
        _expected_prints_cleanup_task.cancel()
        _expected_prints_cleanup_task = None
        logging.getLogger(__name__).info("Expected prints cleanup stopped")


# ---------------------------------------------------------------------------
# L-2: Periodic auth-token cleanup (stale TOTP + expired revoked JTIs)
# ---------------------------------------------------------------------------

_auth_cleanup_task: asyncio.Task | None = None
_AUTH_CLEANUP_INTERVAL = 3600  # seconds (hourly)


async def _run_auth_cleanup() -> None:
    """Single cleanup pass: remove stale TOTP records, expired revoked JTIs, and old rate-limit events."""
    from backend.app.core.database import async_session
    from backend.app.models.auth_ephemeral import AuthEphemeralToken, AuthRateLimitEvent
    from backend.app.models.user_totp import UserTOTP

    now = datetime.now(timezone.utc)

    # Remove unconfirmed (is_enabled=False) TOTP records older than 1 hour.
    try:
        async with async_session() as db:
            stale_cutoff = now - timedelta(hours=1)
            result = await db.execute(
                select(UserTOTP).where(
                    UserTOTP.is_enabled.is_(False),
                    UserTOTP.created_at < stale_cutoff,
                )
            )
            stale_records = result.scalars().all()
            if stale_records:
                for rec in stale_records:
                    await db.delete(rec)
                await db.commit()
                logging.info("Auth cleanup: removed %d stale unconfirmed TOTP record(s)", len(stale_records))
    except Exception as e:
        logging.warning("Auth cleanup: failed to purge stale TOTP records: %s", e)

    # Remove expired revoked-JTI entries (they are no longer needed once the
    # original token's exp has passed — the token would be rejected by JWT
    # signature verification regardless).
    try:
        async with async_session() as db:
            await db.execute(
                delete(AuthEphemeralToken).where(
                    AuthEphemeralToken.token_type == "revoked_jti",
                    AuthEphemeralToken.expires_at < now,
                )
            )
            await db.commit()
    except Exception as e:
        logging.warning("Auth cleanup: failed to purge expired revoked JTIs: %s", e)

    # L-R6-B: Purge AuthRateLimitEvent rows older than the lockout window (15 min).
    # Events outside this window can never affect rate-limit decisions — they only
    # consume DB space.  Use the same window constant as the rate limiter so the
    # two are always in sync.
    try:
        from backend.app.api.routes.mfa import LOCKOUT_WINDOW

        async with async_session() as db:
            await db.execute(
                delete(AuthRateLimitEvent).where(
                    AuthRateLimitEvent.occurred_at < now - LOCKOUT_WINDOW,
                )
            )
            await db.commit()
    except Exception as e:
        logging.warning("Auth cleanup: failed to purge stale rate-limit events: %s", e)


async def _auth_cleanup_loop() -> None:
    """Periodic background task: run auth cleanup every hour."""
    while True:
        try:
            await _run_auth_cleanup()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.warning("Auth cleanup loop error: %s", e)
        await asyncio.sleep(_AUTH_CLEANUP_INTERVAL)


def start_auth_cleanup() -> None:
    global _auth_cleanup_task
    if _auth_cleanup_task is None:
        _auth_cleanup_task = asyncio.create_task(_auth_cleanup_loop())
        logging.getLogger(__name__).info("Auth periodic cleanup started")


def stop_auth_cleanup() -> None:
    global _auth_cleanup_task
    if _auth_cleanup_task:
        _auth_cleanup_task.cancel()
        _auth_cleanup_task = None
        logging.getLogger(__name__).info("Auth periodic cleanup stopped")


async def initialize_wled_printers(db: AsyncSession) -> None:
    """Seed WLED settings and apply offline presets before MQTT connections start."""
    from backend.app.api.routes.settings import get_setting, setting_is_true
    from backend.app.models.printer import Printer

    wled_manager.require_plate_clear = setting_is_true(await get_setting(db, "require_plate_clear"))
    result = await db.execute(select(Printer.id, Printer.wled_config, Printer.is_active))
    for printer_id, config, is_active in result.all():
        wled_manager.configure_printer(printer_id, config)
        if not is_active and config:
            wled_manager.handle_offline(printer_id)


async def handle_drying_cycle_end(printer_id: int, cycle: DryingCycleEnd) -> None:
    """Record drying on its spools and notify when the cycle ran to term."""
    from backend.app.services.spool_drying import record_drying_cycle

    try:
        async with async_session() as db:
            await record_drying_cycle(db, printer_id, cycle)
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Failed to record drying for printer %d (AMS %d): %s",
            printer_id,
            cycle.ams_id,
            e,
        )

    try:
        async with async_session() as db:
            printer_info = printer_manager.get_printer(printer_id)
            printer_name = printer_info.name if printer_info else f"Printer {printer_id}"
            await notification_service.on_ams_drying_complete(printer_id, printer_name, cycle, db)
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Failed to notify drying completion for printer %d (AMS %d): %s", printer_id, cycle.ams_id, e
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    # Install Windows-only asyncio Proactor cleanup-RST filter (#1113) before
    # anything else can spawn tasks that might trip it.
    from backend.app.core.asyncio_handlers import install_proactor_reset_filter, warn_if_running_on_uvloop

    install_proactor_reset_filter()

    # Before anything opens files or sockets in bulk: a soft limit of 1024 is
    # what turned descriptor exhaustion into a corrupted database (#2883).
    from backend.app.core.fd_limit import raise_open_file_limit

    raise_open_file_limit()

    # Before init_db, so the warning is near the top of the log rather than
    # below a migration run. See warn_if_running_on_uvloop for what is at stake.
    warn_if_running_on_uvloop()

    await init_db()

    # Browser download tokens expire after five minutes. Remove abandoned
    # prepared ZIPs at startup as well as before each new preparation so a
    # quiet appliance cannot retain an unusable bundle indefinitely.
    try:
        from backend.app.services.printer_media import prune_stale_printer_file_bundles

        await prune_stale_printer_file_bundles()
    except Exception as exc:
        logging.warning("Failed to prune stale printer download bundles: %s", exc)

    # After migrations, so the is_env_managed column exists. Never raises --
    # a bad BAMBUDDY_OIDC_* value is logged and skipped rather than blocking
    # startup (see apply_env_oidc_provider).
    from backend.app.core.oidc_env import apply_env_oidc_provider

    async with async_session() as oidc_db:
        await apply_env_oidc_provider(oidc_db)

    # Close out batches that finished before `completed` was a reachable status
    # (#342). Without this the Batches tab opens on every batch created since
    # the feature shipped, all still marked active. Never blocks startup.
    try:
        from backend.app.services.print_batch import backfill_batch_statuses

        async with async_session() as batch_db:
            await backfill_batch_statuses(batch_db)
    except Exception as exc:
        logging.warning("[BATCH] Startup status backfill failed: %s", exc)

    # Print charges that waited for their run's energy when the backend
    # stopped (#3581): written now, before any printer reports a new end.
    try:
        from backend.app.services.finance_billing import recover_pending_print_charges

        await recover_pending_print_charges(async_session, on_failure=_report_recovered_charge_failed)
    except Exception as exc:
        logging.warning("[FINANCE] Could not settle the print charges a restart interrupted: %s", exc)

    # Each plate's estimate of archives made before they were kept (#3375),
    # read from their 3MFs in the background: the readers use the whole
    # file's figures until then.
    global _plate_estimates_task
    _plate_estimates_task = asyncio.create_task(_fill_plate_estimates())

    # The G-code fingerprint of archives made before it was kept (#1634), read
    # from their files in the background: until then a slice sent again from
    # the slicer archives anew, as before.
    global _gcode_hashes_task
    _gcode_hashes_task = asyncio.create_task(_fill_gcode_hashes())

    # Register an app-scoped httpx client for Bambu Cloud services so
    # per-request BambuCloudService instances reuse the same connection pool
    # (important for routes like /cloud/filament-info that chain many
    # get_setting_detail calls). The shared client stores no region/token
    # state, so the per-request ownership pattern that fixed the region-bleed
    # bug is preserved.
    import httpx as _httpx

    from backend.app.services.bambu_cloud import set_shared_http_client
    from backend.app.services.model_providers.makerworld.service import (
        set_shared_http_client as set_shared_makerworld_http_client,
    )
    from backend.app.services.orca_cloud import (
        set_shared_http_client as set_shared_orca_http_client,
    )
    from backend.app.services.threedfp import set_shared_http_client as set_shared_threedfp_http_client

    _shared_cloud_http_client = _httpx.AsyncClient(timeout=30.0)
    set_shared_http_client(_shared_cloud_http_client)
    # Reuse the same connection pool for MakerWorld — different host, same
    # keep-alive pool saves a TLS handshake per request.
    set_shared_makerworld_http_client(_shared_cloud_http_client)
    # Same for Orca Cloud — without this the per-request OrcaCloudService()
    # each spun up (and never closed) its own client, leaking sockets.
    set_shared_orca_http_client(_shared_cloud_http_client)
    set_shared_threedfp_http_client(_shared_cloud_http_client)

    # Fix queue items stuck with invalid "aborted" status (should be "cancelled").
    # This can happen when a print was cancelled mid-print on versions before this fix.
    try:
        async with async_session() as db:
            from backend.app.models.print_queue import PrintQueueItem

            result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.status == "aborted"))
            aborted_items = result.scalars().all()
            if aborted_items:
                for item in aborted_items:
                    item.status = "cancelled"
                await db.commit()
                logging.info("Fixed %d queue item(s) with invalid 'aborted' status → 'cancelled'", len(aborted_items))
    except Exception as e:
        logging.warning("Failed to fix aborted queue items: %s", e)

    # Restore debug logging state from previous session
    await init_debug_logging()

    # Set up printer manager callbacks
    loop = asyncio.get_event_loop()
    printer_manager.set_event_loop(loop)
    printer_manager.set_status_change_callback(on_printer_status_change)
    printer_manager.set_print_start_callback(on_print_start)
    printer_manager.set_print_complete_callback(on_print_complete)
    printer_manager.set_print_running_observed_callback(on_print_running_observed)
    printer_manager.set_finish_photo_moment_callback(on_finish_photo_moment)
    printer_manager.set_ams_change_callback(on_ams_change)
    printer_manager.set_fts_inlet_change_callback(on_fts_inlet_change)
    # A SpoolBuddy pending load waits for a slot to be loaded (#3756).
    from backend.app.services.pending_load import pending_loads

    printer_manager.set_ams_presence_change_callback(pending_loads.on_presence_change)

    # Rehydrate persisted awaiting-plate-clear gate (#961) so prompts survive restarts
    await printer_manager.load_awaiting_plate_clear_from_db()
    # Before any printer connects, or its first report re-sends every fault
    # still listed (#3486).
    await _load_notified_hms_faults()

    # WLED is entirely optional. Seed its in-memory per-printer configuration
    # before MQTT connections begin emitting status callbacks.
    async with async_session() as db:
        await initialize_wled_printers(db)

    # Layer change callback for external camera timelapse
    async def on_layer_change(printer_id: int, layer_num: int):
        """Capture timelapse frame on layer change + first layer notification."""
        from backend.app.services.layer_timelapse import on_layer_change as tl_layer_change

        await tl_layer_change(printer_id, layer_num)

        # #1867: bank a recent in-print frame so the finish-photo path has a
        # pre-End-G-code image to use instead of a live grab of a swapped plate.
        # #2547 added `on_print_progress` as a second driver — this one alone
        # stops firing once the final layer begins.
        await _maybe_bank_inprint_frame(printer_id, layer_num)

        # First layer complete notification (layer_num >= 2 means layer 1 is done).
        # Gate on actual printing state — Bambu firmware ticks layer_num during
        # the pre-print calibration sequence (homing / mesh-level / bed scan /
        # nozzle clean), so a bare layer_num check can fire minutes before the
        # first real extrusion. We require gcode_state == RUNNING and
        # mc_print_sub_stage in (0 = "Printing", None) so calibration sub-stages
        # (1, 9, 14, ...) are excluded. The window widens to [2, 10] because if
        # the layer counter advanced past 2 during PREPARE, the next on_layer_change
        # edge fires later; _first_layer_notified stays clear until we actually send
        # so a deferred re-evaluation can win. See issue #1837.
        if 2 <= layer_num <= 10 and not _first_layer_notified.get(printer_id, False):
            client = printer_manager.get_client(printer_id)
            state = client.state if client else None
            if not state or state.state != "RUNNING":
                return
            if state.mc_print_sub_stage not in (None, 0):
                return
            _first_layer_notified[printer_id] = True
            try:
                async with async_session() as db:
                    from backend.app.models.printer import Printer

                    result = await db.execute(select(Printer).where(Printer.id == printer_id))
                    printer = result.scalar_one_or_none()
                    if not printer:
                        return
                    printer_name = printer.name
                    filename = (state.subtask_name or state.gcode_file or "Unknown") if state else "Unknown"
                    total_layers = state.total_layers if state else 0

                    image_data = await _capture_snapshot_for_notification(
                        printer_id, printer, logging.getLogger(__name__)
                    )
                    await notification_service.on_first_layer_complete(
                        printer_id, printer_name, filename, total_layers, db, image_data=image_data
                    )
            except Exception as e:
                logging.getLogger(__name__).warning("First layer notification failed: %s", e)

    printer_manager.set_layer_change_callback(on_layer_change)

    async def on_print_progress(printer_id: int, percent: int):
        """#2547: keep the in-print frame bank fresh through the final layer.

        `on_layer_change` stops the moment the last layer starts, which on the
        H2C capture that closed #2547 left the bank stale for the three minutes
        that layer took. Progress is the only field that keeps advancing there,
        and it freezes before the End G-code runs — so banking on it stays
        inside the print and never sees a swapped plate.
        """
        client = printer_manager.get_client(printer_id)
        state = client.state if client else None
        await _maybe_bank_inprint_frame(printer_id, state.layer_num if state else 0)

    printer_manager.set_print_progress_callback(on_print_progress)

    # Event-driven bed cooldown: fires whenever bed_temper arrives via MQTT
    async def on_bed_temp_update(printer_id: int, bed_temp: float):
        waiter = _bed_cool_waiters.get(printer_id)
        if not waiter:
            return
        threshold = waiter["threshold"]
        if bed_temp > threshold:
            return
        # Bed is at or below threshold — fire notification and remove waiter
        waiter_info = _bed_cool_waiters.pop(printer_id, None)
        if not waiter_info:
            return  # Another callback already handled it
        bed_cool_logger = logging.getLogger(__name__)
        bed_cool_logger.info(
            "[BED-COOL] Bed cooled to %.1f°C on printer %s (threshold: %.0f°C)",
            bed_temp,
            printer_id,
            threshold,
        )
        try:
            printer_info = printer_manager.get_printer(printer_id)
            p_name = printer_info.name if printer_info else "Unknown"
            async with async_session() as db:
                await notification_service.on_bed_cooled(
                    printer_id=printer_id,
                    printer_name=p_name,
                    bed_temp=bed_temp,
                    threshold=threshold,
                    filename=waiter_info["filename"],
                    db=db,
                )
        except Exception as e:
            bed_cool_logger.warning("[BED-COOL] Failed to send notification: %s", e)

    printer_manager.set_bed_temp_update_callback(on_bed_temp_update)

    async def on_drying_complete(printer_id: int, ams_id: int):
        """Smart-plug auto-off-after-drying trigger (#1349).

        Fires once per AMS unit when ``dry_time`` falls from >0 to 0. The
        manager walks all plugs linked to this printer and turns off only
        the ones with ``auto_off_after_drying`` enabled, after their
        per-plug delay. Multiple AMS units finishing close together (e.g. a
        dual-AMS dry that ends within the same MQTT push) call this once
        per unit — the manager's ``_cancel_pending_off`` collapses
        repeated scheduling on the same plug to one timer, so duplicate
        fires are safe.
        """
        try:
            async with async_session() as db:
                await smart_plug_manager.on_drying_complete(printer_id, db)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Failed to schedule auto-off-after-drying for printer %d (AMS %d): %s",
                printer_id,
                ams_id,
                e,
            )

    printer_manager.set_drying_complete_callback(on_drying_complete)

    printer_manager.set_drying_cycle_end_callback(handle_drying_cycle_end)

    printer_manager.set_assignment_verified_callback(_on_assignment_verified)

    async def on_tray_change(printer_id: int, tray_global: int, layer_num: int):
        """Persist a mid-print tray change for completion-time attribution.

        AMS filament backup switches trays without telling the slicer, so the
        tray-change log is the only record of which spool fed which layers.
        Keeping it only in memory meant a restart mid-print charged everything
        to the tray that finished the job.
        """
        try:
            from backend.app.services.usage_tracker import record_tray_change

            async with async_session() as db:
                await record_tray_change(db, printer_id, tray_global, layer_num)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Failed to persist tray change for printer %d (tray=%d, layer=%d): %s",
                printer_id,
                tray_global,
                layer_num,
                e,
            )

    printer_manager.set_tray_change_callback(on_tray_change)

    # Initialize MQTT relay from settings
    async with async_session() as db:
        from backend.app.api.routes.settings import get_setting

        mqtt_settings = {
            "mqtt_enabled": (await get_setting(db, "mqtt_enabled") or "false") == "true",
            "mqtt_broker": await get_setting(db, "mqtt_broker") or "",
            "mqtt_port": int(await get_setting(db, "mqtt_port") or "1883"),
            "mqtt_username": await get_setting(db, "mqtt_username") or "",
            "mqtt_password": await get_setting(db, "mqtt_password") or "",
            "mqtt_topic_prefix": await get_setting(db, "mqtt_topic_prefix") or "bambuddy",
            "mqtt_use_tls": (await get_setting(db, "mqtt_use_tls") or "false") == "true",
            "mqtt_ha_discovery_enabled": (await get_setting(db, "mqtt_ha_discovery_enabled") or "false") == "true",
            "mqtt_ha_discovery_prefix": await get_setting(db, "mqtt_ha_discovery_prefix") or "homeassistant",
            "external_url": await get_setting(db, "external_url") or "",
            "panda_breath_enabled": (await get_setting(db, "panda_breath_enabled") or "false") == "true",
        }
        await mqtt_relay.configure(mqtt_settings)

        # Restore MQTT smart plug subscriptions
        if mqtt_settings.get("mqtt_enabled"):
            from backend.app.models.smart_plug import SmartPlug
            from backend.app.services.mqtt_smart_plug import subscribe_plug_to_mqtt

            result = await db.execute(select(SmartPlug).where(SmartPlug.plug_type == "mqtt"))
            mqtt_plugs = result.scalars().all()
            restored = 0
            for plug in mqtt_plugs:
                if subscribe_plug_to_mqtt(mqtt_relay.smart_plug_service, plug):
                    restored += 1
            if restored:
                logging.info("Restored %s MQTT smart plug subscriptions", restored)

    # Connect to all active printers
    async with async_session() as db:
        await init_printer_connections(db)

    # Auto-connect to Spoolman if enabled
    async with async_session() as db:
        from backend.app.api.routes.settings import get_setting

        spoolman_enabled = await get_setting(db, "spoolman_enabled")
        spoolman_url = await get_setting(db, "spoolman_url")

        if spoolman_enabled and spoolman_enabled.lower() == "true" and spoolman_url:
            try:
                client = await init_spoolman_client(spoolman_url)
                if await client.health_check():
                    logging.info("Auto-connected to Spoolman at %s", spoolman_url)
                    # Ensure the 'tag' extra field exists for RFID/UUID storage
                    field_ok = await client.ensure_tag_extra_field()
                    if not field_ok:
                        logging.error("Spoolman tag extra field registration failed — NFC tag links may not persist")
                    # Register the BambuStudio slicer-preset fields used by the
                    # spool-edit / assign flow. Spoolman rejects PATCHes with
                    # unknown extra keys, so these must exist before any update
                    # that touches them.
                    for field_name in ("bambu_slicer_filament", "bambu_slicer_filament_name"):
                        if not await client.ensure_extra_field(field_name):
                            logging.warning(
                                "Spoolman extra field %r registration failed — "
                                "spool slicer-preset edits will return 502",
                                field_name,
                            )
                else:
                    logging.warning("Spoolman at %s is not reachable", spoolman_url)
            except Exception as e:
                logging.warning("Failed to auto-connect to Spoolman: %s", e)

    # Start the print scheduler
    spawn_background_task(print_scheduler.run(), name="print-scheduler")

    # Start the smart plug scheduler for time-based on/off
    smart_plug_manager.start_scheduler()

    # Start the Home Assistant sensor poller (#1148)
    ha_sensor_manager.start()
    location_ha_sensor_manager.start()

    # Resume any pending auto-offs that were interrupted by restart
    await smart_plug_manager.resume_pending_auto_offs()

    # Start the notification digest scheduler
    notification_service.start_digest_scheduler()
    notify_live_activities.start()
    notify_widgets.start()

    # Start the Telegram reaction pollers (#3046), one per bot token used by a
    # provider in reactions/both mode; the notification routes resync them.
    # Never fatal: a bad provider row or a DB hiccup here costs reactions
    # until the next provider save, not the whole startup.
    try:
        await telegram_reaction_poller.start()
    except Exception as e:
        logging.warning("Telegram reaction poller did not start: %s", e)

    # Start the GitHub backup scheduler
    await github_backup_service.start_scheduler()

    # Start the local backup scheduler
    await local_backup_service.start_scheduler()
    await obico_detection_service.start()
    await octoeverywhere_detection_service.start()
    detection_camera_keeper.start()

    # Start the library trash sweeper (#1008)
    await library_trash_service.start_scheduler()

    # Start the archive auto-purge sweeper (#1008 follow-up)
    await archive_purge_service.start_scheduler()

    # Start AMS history recording
    start_ams_history_recording()

    # Start printer sensor (nozzle / bed / chamber) history recording
    start_printer_sensor_history_recording()

    # Start printer runtime tracking
    start_runtime_tracking()

    # Start SpoolBuddy device watchdog
    start_spoolbuddy_watchdog()

    # Start camera stream orphan cleanup
    start_camera_cleanup()

    # Start the backstop for MQTT sessions paho has stopped recovering (#2732)
    start_connection_watchdog()

    # One-shot sweep for timelapse session directories orphaned by a crash
    # or restart that happened mid-print (in-memory session tracking can't
    # survive that, and nothing else reaps the leftover frames/output file)
    try:
        from backend.app.services.layer_timelapse import cleanup_orphaned_timelapse_sessions

        removed = cleanup_orphaned_timelapse_sessions()
        if removed:
            logging.getLogger(__name__).info("Removed %d orphaned timelapse session artifact(s)", removed)
    except Exception as e:
        logging.getLogger(__name__).warning("Orphaned timelapse session cleanup failed: %s", e)

    # Start expected-print TTL eviction (prevents memory leak when prints are
    # registered but on_print_start never fires)
    start_expected_prints_cleanup()

    # L-2: Start periodic auth cleanup (stale TOTP + expired revoked JTIs)
    start_auth_cleanup()

    # Maintainer announcements: a signed feed fetched from GitHub every few hours.
    from backend.app.services import announcements as announcements_service

    announcements_service.start()

    from backend.app.services.printer_media import start_printer_download_cleanup

    start_printer_download_cleanup()

    # Event-loop stall watchdog: dumps all thread stacks to stderr if the loop
    # freezes (#1486 — silent "container hangs after adding a printer" reports).
    from backend.app.services.loop_watchdog import start_loop_watchdog

    start_loop_watchdog()

    # Initialize virtual printer manager and sync from DB
    from backend.app.services.virtual_printer import virtual_printer_manager

    virtual_printer_manager.set_session_factory(async_session)
    virtual_printer_manager.set_printer_manager(printer_manager)
    try:
        await virtual_printer_manager.sync_from_db()
        logging.info("Virtual printer manager synced from database")
    except Exception as e:
        logging.warning("Failed to sync virtual printers: %s", e)
    # Restarts a VP whose services end, e.g. one whose bind address was not
    # assigned yet just now (#3687). Started after the first sync, and also
    # when it failed: a later sync from the settings adds the VPs.
    virtual_printer_manager.start_supervisor()

    yield

    # Shutdown
    print_scheduler.stop()
    try:
        from backend.app.services.label_print_jobs import label_print_service

        await label_print_service.shutdown()  # label print jobs (#3612): cancelled jobs become failed
    except Exception as e:
        logging.warning("Failed to stop the label print workers: %s", e)
    smart_plug_manager.stop_scheduler()
    ha_sensor_manager.stop()
    location_ha_sensor_manager.stop()
    notification_service.stop_digest_scheduler()
    await notify_live_activities.close()
    await notify_widgets.close()
    await telegram_reaction_poller.aclose()
    github_backup_service.stop_scheduler()
    local_backup_service.stop_scheduler()
    library_trash_service.stop_scheduler()
    archive_purge_service.stop_scheduler()
    obico_detection_service.stop()
    octoeverywhere_detection_service.stop()
    detection_camera_keeper.stop()
    stop_ams_history_recording()
    stop_printer_sensor_history_recording()
    stop_runtime_tracking()
    stop_spoolbuddy_watchdog()
    stop_camera_cleanup()
    stop_connection_watchdog()
    from backend.app.services.loop_watchdog import stop_loop_watchdog

    stop_loop_watchdog()
    # Tear down all camera fan-out broadcasters (#1089) so subscribers exit
    # cleanly rather than waiting on a queue that nothing will ever fill.
    try:
        from backend.app.services.camera_fanout import shutdown_all_broadcasters

        await shutdown_all_broadcasters()
    except Exception as e:
        logging.warning("Failed to shut down camera broadcasters: %s", e)
    stop_expected_prints_cleanup()
    stop_auth_cleanup()
    if _plate_estimates_task is not None and not _plate_estimates_task.done():
        _plate_estimates_task.cancel()
    if _gcode_hashes_task is not None and not _gcode_hashes_task.done():
        _gcode_hashes_task.cancel()
    from backend.app.services import announcements as announcements_service

    announcements_service.stop()
    from backend.app.services.printer_media import stop_printer_download_cleanup

    await stop_printer_download_cleanup()
    # Stops a timelapse editor's ffmpeg rather than leaving it to the OS.
    from backend.app.services import timelapse_jobs

    await timelapse_jobs.cancel_all()
    printer_manager.disconnect_all()
    slot_unlink_grace.reset()
    slot_filament_weight.reset()
    await close_spoolman_client()

    # Stop all virtual printer services
    await virtual_printer_manager.stop_all()

    await mqtt_smart_plug_service.disconnect(timeout=2)
    from backend.app.services.panda_breath import panda_breath_service

    await panda_breath_service.disconnect(timeout=2)

    await mqtt_relay.disconnect(timeout=2)

    await wled_manager.shutdown()

    # Drop the shared Bambu Cloud HTTP client we registered at startup.
    set_shared_http_client(None)
    set_shared_makerworld_http_client(None)
    set_shared_orca_http_client(None)
    set_shared_threedfp_http_client(None)
    await _shared_cloud_http_client.aclose()

    # Checkpoint WAL (SQLite only) and close all database connections
    from backend.app.core.db_dialect import is_sqlite

    if is_sqlite():
        try:
            async with engine.begin() as conn:
                await conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            logging.info("WAL checkpoint completed")
        except Exception as e:
            logging.warning("WAL checkpoint failed: %s", e)
    await engine.dispose()


app = FastAPI(
    title=app_settings.app_name,
    description="Archive and manage Bambu Lab 3MF files",
    version=APP_VERSION,
    lifespan=lifespan,
)

# Added first so it sits innermost, next to the routes: a refused header's value
# (often a stored token) masked in every JSON body. See core.response_redaction.
app.add_middleware(RefusedHeaderResponseMask)


def _json_safe(value):
    """The validation errors with every non-finite number written as text."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


@app.exception_handler(RequestValidationError)
async def _validation_error(_request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's own 422, except that it survives a non-finite number.

    A body may carry ``Infinity`` or ``NaN`` (Python's JSON reader accepts
    them), and the default handler echoes the input back in its errors,
    which JSON cannot hold: the request ended in an error instead of a 422.
    """
    return JSONResponse(status_code=422, content={"detail": _json_safe(jsonable_encoder(exc.errors()))})


# =============================================================================
# Authentication Middleware - Secures ALL API routes by default
# =============================================================================
# Public routes that don't require authentication even when auth is enabled
PUBLIC_API_ROUTES = {
    # Auth routes needed before/during login
    "/api/v1/auth/status",
    "/api/v1/auth/login",
    "/api/v1/auth/setup",  # Needed for initial setup and recovery
    # Advanced auth status needed for login page
    "/api/v1/auth/advanced-auth/status",
    "/api/v1/auth/forgot-password",  # Password reset for advanced auth
    "/api/v1/auth/forgot-password/confirm",  # Complete password reset with token (H-6)
    # 2FA routes that are called BEFORE a JWT is issued (pre-auth flow)
    "/api/v1/auth/2fa/verify",  # Exchange pre_auth_token + 2FA code for JWT
    "/api/v1/auth/2fa/email/send",  # Send OTP email (pre_auth_token based)
    # OIDC routes that must be reachable without a JWT
    "/api/v1/auth/oidc/providers",  # Public list of enabled providers
    "/api/v1/auth/oidc/callback",  # Redirect target from OIDC provider
    "/api/v1/auth/oidc/exchange",  # Exchange short-lived OIDC token for JWT
    # Connected apps: the app's server swaps a code for the user's identity,
    # authenticated by its client secret rather than a login token.
    "/api/v1/connect/token",
    # Version check for updates (no sensitive data)
    "/api/v1/updates/version",
    # Metrics endpoint handles its own prometheus_token authentication
    "/api/v1/metrics",
    # Appliance bootstrap (#1589 follow-up): the SPA's i18n setup polls
    # this BEFORE a JWT is available to pick up the firstboot wizard's
    # hostname / timezone / locale and the chrony NTP-gate state. The
    # response contains user-set defaults and a public sync flag — no
    # secrets. Without this entry the global auth middleware returns 401
    # before the route handler runs, regardless of the route's own
    # "no auth required" intent.
    "/api/v1/system/appliance",
    # Cam Wall kiosk feed (#2531): a TV or Pi in kiosk mode has no login, so it
    # authenticates with a long-lived ``camwall``-scoped token in the query
    # string — exactly like the camera streams two lists below, and for the same
    # reason (no header to put a JWT in). "Public" here only means the middleware
    # steps aside; the route still runs RequireCamWallTokenIfAuthEnabled, which
    # rejects an absent, expired, revoked, or wrong-scoped token. In particular a
    # plain ``camera_stream`` token does NOT open this door.
    "/api/v1/camwall/printers",
    # Overlay branding: the route enforces overlay-scoped token authentication.
    "/api/v1/overlay-branding/logo",
}

# Route prefixes that are public (for routes with dynamic segments)
PUBLIC_API_PREFIXES = [
    # WebSocket connections handle their own auth
    "/api/v1/ws",
    # OIDC authorize redirects — include provider_id in path
    "/api/v1/auth/oidc/authorize/",
    # One-tap outcome-verdict links from push notifications (#1898). Tapped on
    # a phone with no session, so no header can carry a JWT — the single-use
    # capability token in the path IS the credential (same reasoning as the
    # /dl/ slicer downloads below). The route grants nothing beyond writing
    # good/reject on the one archive the token was minted for.
    "/api/v1/archives/confirm/",
]

# Route patterns that are public (read-only display data)
# These are checked with "in path" - needed because browsers load images/videos
# via <img src> and <video src> which don't include Authorization headers
PUBLIC_API_PATTERNS = [
    # Thumbnails
    "/thumbnail",  # /archives/{id}/thumbnail, /library/files/{id}/thumbnail
    "/plate-thumbnail/",  # /archives/{id}/plate-thumbnail/{plate_id}
    # Images and media
    "/photos/",  # /archives/{id}/photos/{filename}
    "/project-image/",  # /archives/{id}/project-image/{path}
    "/qrcode",  # /archives/{id}/qrcode
    "/timelapse",  # /archives/{id}/timelapse (video)
    "/cover",  # /printers/{id}/cover
    "/icon",  # /external-links/{id}/icon
    # Camera (streams loaded via <img> tag)
    "/camera/stream",  # /printers/{id}/camera/stream
    "/camera/snapshot",  # /printers/{id}/camera/snapshot
    # Streaming-overlay status feed (#2613): OBS loads /overlay/{id} with no login
    # and this backs it, authenticated by an ``overlay``-scoped token in the query
    # string (same reasoning as the camera streams above — no header to carry a
    # JWT). "Public" only means the middleware steps aside; the route still runs
    # RequireOverlayTokenIfAuthEnabled, which rejects an absent, expired, revoked,
    # or wrong-scoped token — a camwall or camera_stream token does NOT open it.
    "/overlay-status",  # /printers/{id}/overlay-status
    # Slicer token-authenticated downloads — protocol handlers (bambustudioopen://,
    # orcaslicer://) cannot send auth headers. These endpoints validate a short-lived
    # download token in the URL path instead.
    "/dl/",  # /archives/{id}/dl/{token}/{filename}, /library/files/{id}/dl/{token}/{filename}
    # Same family, but the segment is "source-dl" — which does NOT contain "/dl/",
    # and these patterns match by substring. Without its own entry the middleware
    # 401s the slicer's header-less request before the route's token check runs,
    # so "Open source 3MF in slicer" failed whenever auth was enabled (#3029).
    "/source-dl/",  # /archives/{id}/source-dl/{token}/{filename}
    # Obico ML API fetches JPEG frames by one-shot nonce (issue #172 follow-up).
    # The nonce itself is the credential: 32-byte random, single-use, ~30s TTL.
    "/obico/cached-frame/",  # /obico/cached-frame/{nonce}
]


_security_headers_logger = logging.getLogger("backend.app.main.security_headers")


def _parse_trusted_frame_origins() -> tuple[str, ...]:
    """Parse TRUSTED_FRAME_ORIGINS env var into a validated allowlist (#1191).

    Format: comma-separated list of ``scheme://host[:port]`` origins.

    Used by ``security_headers_middleware`` to relax ``frame-ancestors`` for
    trusted same-LAN deployments (e.g. Home Assistant Webpage panel embedding
    Bambuddy from a different port). Defaults to empty — strict ``'none'``.

    Invalid entries are dropped with a warning rather than failing startup, so
    a typo in one origin doesn't take the whole deployment down.
    """
    raw = os.environ.get("TRUSTED_FRAME_ORIGINS", "").strip()
    if not raw:
        return ()
    valid: list[str] = []
    for item in raw.split(","):
        candidate = item.strip()
        if not candidate:
            continue
        try:
            parsed = urlparse(candidate)
        except ValueError as e:
            _security_headers_logger.warning("TRUSTED_FRAME_ORIGINS: dropping %r — %s", candidate, e)
            continue
        if parsed.scheme not in ("http", "https"):
            _security_headers_logger.warning("TRUSTED_FRAME_ORIGINS: dropping %r — must be http(s)", candidate)
            continue
        if not parsed.netloc:
            _security_headers_logger.warning("TRUSTED_FRAME_ORIGINS: dropping %r — missing host", candidate)
            continue
        if parsed.path and parsed.path != "/":
            _security_headers_logger.warning("TRUSTED_FRAME_ORIGINS: dropping %r — paths not allowed", candidate)
            continue
        if parsed.query or parsed.fragment:
            _security_headers_logger.warning(
                "TRUSTED_FRAME_ORIGINS: dropping %r — query/fragment not allowed", candidate
            )
            continue
        if "*" in parsed.netloc:
            _security_headers_logger.warning("TRUSTED_FRAME_ORIGINS: dropping %r — wildcards not allowed", candidate)
            continue
        valid.append(f"{parsed.scheme}://{parsed.netloc}")
    if valid:
        _security_headers_logger.info("TRUSTED_FRAME_ORIGINS: %s", ", ".join(valid))
    return tuple(valid)


_TRUSTED_FRAME_ORIGINS: tuple[str, ...] = _parse_trusted_frame_origins()


def _frame_ancestors(default_value: str) -> str:
    """Compose the ``frame-ancestors`` CSP directive (#1191).

    ``default_value`` is the strict directive used when the operator has not
    configured ``TRUSTED_FRAME_ORIGINS`` — typically ``'none'`` (catch-all and
    docs) or ``'self'`` (the streaming overlay, embedded same-origin by the
    Settings URL builder's preview). When trusted origins
    are configured, ``'self'`` is always included so same-origin embedding never
    breaks even if an operator forgets to add their own origin to the list.
    """
    if _TRUSTED_FRAME_ORIGINS:
        return "frame-ancestors 'self' " + " ".join(_TRUSTED_FRAME_ORIGINS) + ";"
    return f"frame-ancestors {default_value};"


# The two Vite-emitted worker assets that compile WebAssembly (#2976). Both
# patterns are anchored on the exact emitted name so the relaxed policies
# below can never apply to any other asset.
#   src/workers/stepPreview.worker.ts -> /assets/stepPreview.worker-<hash>.js
#   pdfjs-dist/legacy/build/pdf.worker.min.mjs?worker&url
#                                     -> /assets/pdf.worker.min-<hash>.js
# Vite also emits a one-line chunk under the second name that only exports the
# worker's URL. The page imports it as a module, and a module script is run
# under the importing document's policy, never its own response's, so it
# matching as well changes nothing.
_STEP_WORKER_ASSET_RE = re.compile(r"^/assets/stepPreview\.worker-[\w-]+\.js$")
_PDF_WORKER_ASSET_RE = re.compile(r"^/assets/pdf\.worker\.min-[\w-]+\.js$")


@app.middleware("http")
async def security_headers_middleware(request, call_next):
    """Add standard HTTP security headers to every response."""
    # Per-request nonce stamped into `script-src` (#1460). On its own this
    # changes nothing for Bambuddy's own pages — index.html has no inline
    # scripts since the SW registration moved to /sw-register.js. The reason
    # it's here is Cloudflare: a CF-fronted deployment has the bot-detection
    # script injected into the HTML on the edge, with a fresh hash on every
    # load (so hashes can't be allowlisted). When CF sees a nonce in our CSP,
    # it clones the same nonce onto its injected <script>, and the inline
    # script passes the policy without us needing 'unsafe-inline'. See
    # https://developers.cloudflare.com/cloudflare-challenges/challenge-types/javascript-detections/#if-you-have-a-content-security-policy-csp
    csp_nonce = secrets.token_urlsafe(16)
    # Routes that render their own HTML need it too, or their inline script is
    # blocked by the policy below. The outcome-confirmation page (#1898) is the
    # one that does: it submits its own form so a verdict still costs one tap.
    request.state.csp_nonce = csp_nonce
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    # X-Frame-Options is the legacy cross-origin embedding control. Modern
    # browsers honour CSP frame-ancestors instead, and the legacy
    # `ALLOW-FROM <url>` syntax is deprecated and inconsistent across vendors.
    # When operators have explicitly allowlisted trusted frame origins (#1191
    # — typically Home Assistant on a different port), drop X-Frame-Options
    # and let the CSP-side frame-ancestors directive govern embedding.
    if not _TRUSTED_FRAME_ORIGINS:
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Content-Security-Policy for the React SPA.
    # Notes:
    #   - 'unsafe-inline' for style-src: React and UI libs inject inline styles at runtime.
    #   - connect-src ws:/wss:: MQTT/printer WebSocket connections.
    #   - img-src data: / blob:: base64 thumbnails and Blob-URL timelapse previews.
    #   - media-src blob:: timelapse video player uses Blob URLs.
    #   - font-src data:: some icon fonts are embedded as data URIs.
    if request.url.path in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        # FastAPI's built-in Swagger UI / ReDoc pages load assets from
        # cdn.jsdelivr.net and bootstrap with an inline <script>, so the
        # default CSP would render a blank page.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
            "img-src 'self' data: blob: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
            "connect-src 'self'; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "worker-src 'self' blob:; "
            "object-src 'none'; "
            "base-uri 'self'; " + _frame_ancestors("'none'")
        )
    elif _STEP_WORKER_ASSET_RE.match(request.url.path):
        # The STEP preview worker (#2976) runs OpenCascade compiled to WASM;
        # its emscripten/embind glue generates invoker functions with `new
        # Function(...)`, which needs 'unsafe-eval'. Per CSP3 a dedicated
        # worker is governed by the policy delivered with the WORKER SCRIPT's
        # own response — not the document's — so relaxing it here confines
        # eval to that DOM-less worker context. The document policy below
        # stays nonce-strict, and this response header has no effect when the
        # file is merely fetched (a fetch's CSP is enforced against the
        # requesting document, not the resource's own headers).
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'wasm-unsafe-eval' 'unsafe-eval'; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; " + _frame_ancestors("'none'")
        )
    elif _PDF_WORKER_ASSET_RE.match(request.url.path):
        # pdf.js decodes JPEG2000/JBIG2 images and ICC colour with WebAssembly
        # and fetches those modules from /assets/pdfjs/wasm/ (#2976). Same CSP3
        # rule as the STEP worker above: the policy that governs a dedicated
        # worker is the one delivered with its own script, so the wasm compile
        # has to be permitted here rather than on the document. Unlike the STEP
        # worker this one needs no JS eval, so it gets 'wasm-unsafe-eval' only.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'wasm-unsafe-eval'; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; " + _frame_ancestors("'none'")
        )
    else:
        # The streaming overlay is embedded same-origin by the URL builder's
        # preview in Settings (#1422), so this branch allows 'self'.
        # Embedding from anywhere else is still refused: 'self'
        # only permits a framer on this origin, which is Bambuddy's own UI, so
        # a clickjacking page on another host is blocked exactly as before.
        # (The overlay draws status over a camera feed and its only interactive
        # element is the logo link, so there is nothing to bait a click into
        # even from a same-origin framer.) Cross-origin embedding of the
        # overlay — Home Assistant on another port — remains what
        # TRUSTED_FRAME_ORIGINS is for, and _frame_ancestors already folds that
        # allowlist in.
        #
        # The connected-app consent page (/connect/authorize) gets the same
        # 'self': an app opened from Bambuddy's sidebar runs in an iframe, and
        # its "Sign in with Bambuddy" navigates that iframe to this page. With
        # 'none' the browser refuses to show it even inside Bambuddy. 'self'
        # requires every ancestor to be this origin, so a foreign page -- a
        # sidebar link's site included -- still cannot frame the consent
        # screen to bait a click.
        embeddable_same_origin = request.url.path.startswith("/overlay/") or request.url.path == "/connect/authorize"
        # No 'wasm-unsafe-eval' here: nothing compiles WebAssembly on the main
        # thread. Both wasm consumers — the STEP preview and pdf.js's image
        # decoders (#2976) — run in dedicated workers, which CSP3 governs by
        # the policy served with their own script, so each gets it in its own
        # branch above and the document policy stays as strict as it was.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{csp_nonce}'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "media-src 'self' blob:; "
            "connect-src 'self' ws: wss:; "
            "font-src 'self' data:; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-src 'self' http: https:; " + _frame_ancestors("'self'" if embeddable_same_origin else "'none'")
        )
    if request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.middleware("http")
async def auth_middleware(request, call_next):
    """Enforce authentication on all API routes when auth is enabled.

    This middleware provides defense-in-depth by checking auth at the API gateway level,
    regardless of whether individual routes have auth dependencies.
    """
    from starlette.responses import JSONResponse

    path = request.url.path

    # Only apply to API routes
    if not path.startswith("/api/"):
        return await call_next(request)

    # Allow public routes
    if path in PUBLIC_API_ROUTES:
        return await call_next(request)

    # Allow public prefixes
    for prefix in PUBLIC_API_PREFIXES:
        if path.startswith(prefix):
            return await call_next(request)

    # Allow public patterns (read-only display data like thumbnails)
    for pattern in PUBLIC_API_PATTERNS:
        if pattern in path:
            return await call_next(request)

    # Check if auth is enabled. Fail CLOSED on any exception during the
    # probe — GHSA-6mf4-q26m-47pv: the previous fail-open path here let
    # an attacker who could force a DB exception (e.g. file-descriptor
    # exhaustion via login flood) bypass auth on every protected endpoint.
    # Only the probe is guarded: the request itself runs outside the try, so an
    # error in a route surfaces as the 500 it is rather than as an auth outage.
    try:
        async with async_session() as db:
            from backend.app.core.auth import is_auth_enabled

            auth_enabled = await is_auth_enabled(db)
    except Exception:
        logging.getLogger(__name__).exception("auth_middleware: failing closed on auth-probe error from %s", path)
        return JSONResponse(
            status_code=503,
            content={"detail": "Authentication service temporarily unavailable"},
        )

    if not auth_enabled:
        # Auth disabled, allow all requests
        return await call_next(request)

    # Auth is enabled - require valid token
    auth_header = request.headers.get("Authorization")
    x_api_key = request.headers.get("X-API-Key")

    # Check for API key auth first
    if x_api_key or (auth_header and auth_header.startswith("Bearer bb_")):
        # API key authentication - let the request through to be validated by route handler
        # API keys are validated per-route since they have different permission levels
        return await call_next(request)

    # Check for JWT auth
    if not auth_header or not auth_header.startswith("Bearer "):
        return JSONResponse(
            status_code=401,
            content={"detail": "Authentication required"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Validate JWT token
    import jwt

    try:
        from backend.app.core.auth import (
            ALGORITHM,
            SECRET_KEY,
            _is_token_fresh,
            get_user_by_username,
            is_jti_revoked,
        )

        token = auth_header.replace("Bearer ", "")
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        if not username:
            raise ValueError("No username in token")
        jti = payload.get("jti")
        if not jti:
            raise ValueError("No jti in token")
        iat = payload.get("iat")

        # Verify user exists, is active, and token is still fresh (L-R8-A).
        # Reject revoked tokens first (defense-in-depth gateway check), reusing
        # this session so the gateway adds a single pooled checkout, not two (#2572).
        async with async_session() as db:
            if await is_jti_revoked(jti, db):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Token has been revoked"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            user = await get_user_by_username(db, username)
            if not user or not user.is_active:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "User not found or inactive"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if not _is_token_fresh(iat, user):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Token no longer valid"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
    except jwt.ExpiredSignatureError:
        return JSONResponse(
            status_code=401,
            content={"detail": "Token has expired"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    except (jwt.InvalidTokenError, ValueError):
        return JSONResponse(
            status_code=401,
            content={"detail": "Invalid token"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    except Exception:
        # Not a bad token but a failure checking it (database, pool): refuse,
        # as for the probe above, rather than answer 401 -- the frontend reads
        # a 401 from /auth/me as final and signs the user out.
        logging.getLogger(__name__).exception("auth_middleware: failing closed on token-check error from %s", path)
        return JSONResponse(
            status_code=503,
            content={"detail": "Authentication service temporarily unavailable"},
        )

    return await call_next(request)


@app.middleware("http")
async def trace_id_middleware(request, call_next):
    """Stamp every HTTP request with a trace ID and echo it back.

    Decorated AFTER auth_middleware on purpose: Starlette stacks
    @app.middleware decorators LIFO, so the last-decorated runs first
    inbound. Putting the trace stamp last makes it the OUTERMOST layer,
    which means auth-middleware log lines (and every line emitted on the
    way down to and back from the route handler) all carry the same
    trace ID. If we put it before auth, auth's logs would be stamped
    with the *previous* request's ID — useless for correlation.

    Honours an inbound ``X-Trace-Id`` header so callers running their
    own tracing can correlate their span IDs with our log lines, but
    only if the value passes the whitelist gate in
    ``backend.app.core.trace.normalise_inbound_trace_id`` — anything
    rejected (too long, contains control chars, etc.) silently triggers
    a freshly minted server-side ID rather than failing the request.

    The minted (or echoed) ID is set on a ContextVar so that every log
    record emitted during the request — application logs *and* uvicorn's
    access log — carries it via TraceIDFilter, and is also written to
    the ``X-Trace-Id`` response header so clients can pin a server-side
    log search to the exact request they made.
    """
    from backend.app.core.trace import (
        generate_trace_id,
        normalise_inbound_trace_id,
        trace_id_var,
    )

    inbound = normalise_inbound_trace_id(request.headers.get("X-Trace-Id"))
    trace_id = inbound if inbound is not None else generate_trace_id()

    token = trace_id_var.set(trace_id)
    try:
        response = await call_next(request)
    finally:
        # Reset the ContextVar so a record emitted in a totally
        # unrelated background task that just happens to inherit this
        # context doesn't keep referencing this request's ID forever.
        # In practice ContextVar.reset is best-effort under asyncio
        # task-spawn semantics, but the cost is one attribute write so
        # we may as well do it.
        trace_id_var.reset(token)

    response.headers["X-Trace-Id"] = trace_id
    return response


# API routes
app.include_router(auth.router, prefix=app_settings.api_prefix)
app.include_router(mfa.router, prefix=app_settings.api_prefix)
app.include_router(bug_report.router, prefix=app_settings.api_prefix)
app.include_router(users.router, prefix=app_settings.api_prefix)
app.include_router(groups.router, prefix=app_settings.api_prefix)
app.include_router(printers.router, prefix=app_settings.api_prefix)
app.include_router(printer_locations.router, prefix=app_settings.api_prefix)
app.include_router(archives.router, prefix=app_settings.api_prefix)
app.include_router(filaments.router, prefix=app_settings.api_prefix)
app.include_router(finance.router, prefix=app_settings.api_prefix)
app.include_router(inventory.router, prefix=app_settings.api_prefix)
app.include_router(labels.router, prefix=app_settings.api_prefix)
app.include_router(project_labels.router, prefix=app_settings.api_prefix)
app.include_router(label_templates.router, prefix=app_settings.api_prefix)
app.include_router(settings_routes.router, prefix=app_settings.api_prefix)
app.include_router(overlay_branding.router, prefix=app_settings.api_prefix)
app.include_router(cloud.router, prefix=app_settings.api_prefix)
app.include_router(orca_cloud.router, prefix=app_settings.api_prefix)
app.include_router(threedfp.router, prefix=app_settings.api_prefix)
app.include_router(threedfp.links_router, prefix=app_settings.api_prefix)
app.include_router(local_presets.router, prefix=app_settings.api_prefix)
app.include_router(smart_plugs.router, prefix=app_settings.api_prefix)
app.include_router(ha_sensors.router, prefix=app_settings.api_prefix)
app.include_router(location_ha_sensors.router, prefix=app_settings.api_prefix)
app.include_router(print_log.router, prefix=app_settings.api_prefix)
app.include_router(print_queue.router, prefix=app_settings.api_prefix)
app.include_router(scheduled_dryings.router, prefix=app_settings.api_prefix)
app.include_router(kprofiles.router, prefix=app_settings.api_prefix)
app.include_router(notifications.router, prefix=app_settings.api_prefix)
app.include_router(notification_templates.router, prefix=app_settings.api_prefix)
app.include_router(user_notifications.router, prefix=app_settings.api_prefix)
app.include_router(spoolman.router, prefix=app_settings.api_prefix)
app.include_router(spoolman_inventory.router, prefix=app_settings.api_prefix)
app.include_router(updates.router, prefix=app_settings.api_prefix)
app.include_router(sponsor_prompt.router, prefix=app_settings.api_prefix)
app.include_router(announcements.router, prefix=app_settings.api_prefix)
app.include_router(maintenance.router, prefix=app_settings.api_prefix)
app.include_router(camera.router, prefix=app_settings.api_prefix)
app.include_router(camwall.router, prefix=app_settings.api_prefix)
app.include_router(external_links.router, prefix=app_settings.api_prefix)
app.include_router(projects.router, prefix=app_settings.api_prefix)
app.include_router(library.router, prefix=app_settings.api_prefix)
app.include_router(library_tags.router, prefix=app_settings.api_prefix)
app.include_router(library_trash.router, prefix=app_settings.api_prefix)
app.include_router(library_variants.router, prefix=app_settings.api_prefix)
app.include_router(slice_jobs.router, prefix=app_settings.api_prefix)
app.include_router(slicer_pipelines.router, prefix=app_settings.api_prefix)
app.include_router(pipeline_runs.pipeline_run_create_router, prefix=app_settings.api_prefix)
app.include_router(pipeline_runs.pipeline_run_router, prefix=app_settings.api_prefix)
app.include_router(slicer_presets.router, prefix=app_settings.api_prefix)
app.include_router(archive_purge.router, prefix=app_settings.api_prefix)
app.include_router(makerworld.router, prefix=app_settings.api_prefix)
app.include_router(manyfold.router, prefix=app_settings.api_prefix)
app.include_router(api_keys.router, prefix=app_settings.api_prefix)
app.include_router(connected_apps.router, prefix=app_settings.api_prefix)
app.include_router(webhook.router, prefix=app_settings.api_prefix)
app.include_router(ams_history.router, prefix=app_settings.api_prefix)
app.include_router(printer_sensor_history.router, prefix=app_settings.api_prefix)
app.include_router(system.router, prefix=app_settings.api_prefix)
app.include_router(support.router, prefix=app_settings.api_prefix)
app.include_router(websocket.router, prefix=app_settings.api_prefix)
app.include_router(discovery.router, prefix=app_settings.api_prefix)
app.include_router(pending_uploads.router, prefix=app_settings.api_prefix)
app.include_router(firmware.router, prefix=app_settings.api_prefix)
app.include_router(bulk.router, prefix=app_settings.api_prefix)
app.include_router(github_backup.router, prefix=app_settings.api_prefix)
app.include_router(local_backup.router, prefix=app_settings.api_prefix)
app.include_router(obico.router, prefix=app_settings.api_prefix)
app.include_router(octoeverywhere.router, prefix=app_settings.api_prefix)
app.include_router(metrics.router, prefix=app_settings.api_prefix)
app.include_router(virtual_printers.router, prefix=app_settings.api_prefix)
app.include_router(spoolbuddy.router, prefix=app_settings.api_prefix)

# MCP endpoint (#3818). Answers 404 until the mcp_enabled setting is on. Added
# here so it comes before the SPA catch-all route at the end of this module.
install_mcp_endpoint(app)


# Serve static files (React build)
if app_settings.static_dir.exists() and any(app_settings.static_dir.iterdir()):
    # Compressed, and cached for good where Vite hashed the name (#3175).
    app.mount(
        "/assets",
        AssetStaticFiles(directory=app_settings.static_dir / "assets"),
        name="assets",
    )
    if (app_settings.static_dir / "img").exists():
        app.mount(
            "/img",
            StaticFiles(directory=app_settings.static_dir / "img"),
            name="img",
        )
    if (app_settings.static_dir / "icons").exists():
        app.mount(
            "/icons",
            StaticFiles(directory=app_settings.static_dir / "icons"),
            name="icons",
        )
    # Self-hosted Inter woff2 files (#1460). Without this mount /fonts/*.woff2
    # falls through to the SPA catch-all and returns index.html, which the
    # browser's font sanitizer rejects ("downloadable font: rejected by
    # sanitizer").
    if (app_settings.static_dir / "fonts").exists():
        app.mount(
            "/fonts",
            StaticFiles(directory=app_settings.static_dir / "fonts"),
            name="fonts",
        )


@app.get("/")
async def serve_frontend():
    """Serve the React frontend."""
    index_file = app_settings.static_dir / "index.html"
    if index_file.exists():
        return FileResponse(index_file, headers=_HTML_CACHE_HEADERS)
    return {
        "message": "Bambuddy API",
        "docs": "/docs",
        "frontend": "Build and place React app in /static directory",
    }


# index.html must always be revalidated — Vite emits content-hashed JS/CSS
# bundles (e.g. `index-JRaF_JhW.js`), so the JS itself is safe to cache
# forever, but the HTML wrapping it is the only file that knows which hash
# is current. Without explicit cache-control headers Chromium decides
# heuristically (typically 10% of the time since Last-Modified) and on
# long-running kiosks happily serves stale HTML across browser restarts.
# That stale HTML references an old bundle hash, the old bundle is also
# in the disk cache, and the user ends up running pre-update JS forever
# without ever knowing why. ``no-cache`` (revalidate every time, but a
# 304 is cheap) is the correct setting for an SPA's entry HTML.
_HTML_CACHE_HEADERS = {"Cache-Control": "no-cache, must-revalidate"}


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy"}


# GET + HEAD on the three PWA bootstrap routes (#1460). Scanners and a plain
# `curl -I` use HEAD; FastAPI's @app.get only registers GET, so HEAD answers
# with 405 Method Not Allowed and shows up as a "broken manifest" red herring
# in deployment debugging. One decorator per method, not api_route(methods=
# [...]): api_route gives both methods the same OpenAPI operation id.
@app.get("/manifest.json")
@app.head("/manifest.json")
async def serve_manifest():
    """Serve PWA manifest."""
    manifest_file = app_settings.static_dir / "manifest.json"
    if manifest_file.exists():
        return FileResponse(manifest_file, media_type="application/manifest+json")
    return {"error": "Manifest not found"}


@app.get("/sw.js")
@app.head("/sw.js")
async def serve_service_worker():
    """Serve service worker."""
    sw_file = app_settings.static_dir / "sw.js"
    if sw_file.exists():
        return FileResponse(
            sw_file,
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    return {"error": "Service worker not found"}


@app.get("/sw-register.js")
@app.head("/sw-register.js")
async def serve_sw_register():
    """Serve the service-worker registration bootstrap script.

    Served as a real JS file so the strict `script-src 'self'` CSP covers it
    without needing 'unsafe-inline' or per-build hashes on the inline tag.
    """
    reg_file = app_settings.static_dir / "sw-register.js"
    if reg_file.exists():
        return FileResponse(reg_file, media_type="application/javascript")
    return {"error": "sw-register.js not found"}


# ── GCode viewer static files ────────────────────────────────────────────────


# Catch-all route for React Router (must be last)
@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    """Serve React app for client-side routing."""
    # Don't intercept API routes - raise proper 404 so FastAPI can handle redirects
    if full_path.startswith("api/"):
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Not found")

    index_file = app_settings.static_dir / "index.html"
    if index_file.exists():
        return FileResponse(index_file, headers=_HTML_CACHE_HEADERS)

    return {"error": "Frontend not built"}
