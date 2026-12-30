"""Print scheduler service - processes the print queue."""

import asyncio
import dataclasses
import json
import logging
import math
import re
import time
import uuid
import zipfile
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from fastapi import HTTPException
from sqlalchemy import delete, false, func, or_, select, true, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.core.config import settings
from backend.app.core.database import async_session, run_with_retry
from backend.app.core.filament_scope import (
    ALL_FILAMENTS,
    FilamentScope,
    file_hold_message,
    judged_requirements,
    print_anyway_hold_message,
    resolve_user_id_filament_scope,
    spool_hold_message,
    unlisted_file_hold_message,
)
from backend.app.core.printer_scope import ALL_PRINTERS, PrinterScope, resolve_user_id_printer_scope
from backend.app.core.tasks import spawn_background_task
from backend.app.core.websocket import ws_manager
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.models.scheduled_drying import ScheduledDrying
from backend.app.models.settings import Settings
from backend.app.models.smart_plug import SmartPlug
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.schemas.settings import (
    QUEUE_MAX_WAIT_HOURS_DEFAULT,
    QUEUE_MAX_WAIT_HOURS_MAX,
    QUEUE_MAX_WAIT_HOURS_MIN,
)
from backend.app.services import (
    drying_preflight,
    kprofile_drift,
    plate_clear,
    print_dispatch_context,
    slicer_ams_pick,
    stock_forecast,
)
from backend.app.services.ams_rfid_reread import MAX_SLOTS as _RFID_MAX_SLOTS, reread_slots, unread_slots
from backend.app.services.ams_slot_presence import spool_present
from backend.app.services.bambu_ftp import (
    BambuFTPClient,
    FtpFailureKind,
    FtpFailureReport,
    UploadCancelled,
    cache_3mf_download,
    delete_file_async,
    describe_upload_failure,
    get_ftp_retry_settings,
    upload_file_async,
    with_ftp_retry,
)
from backend.app.services.bambu_mqtt import _RACK_NOZZLE_IDS, HMS_MQTT_VERIFY_FAILED, resolve_rack_plan_mapping
from backend.app.services.color_catalog_lookup import catalog_color_name
from backend.app.services.drying_plan import (
    DEFAULT_MATERIAL_TABLE,
    MATERIAL_KEY_ALIASES,
    blank_slot_trays,
    dryer_humidity_percent,
    dryer_trays,
    dryer_type,
    load_material_table,
    normalize_material,
    plan_drying,
    resolve_material_key,
)
from backend.app.services.external_spool import ON_EXTERNAL_SPOOL, matchable_trays
from backend.app.services.filament_deficit import FilamentDeficit, _live_trays, compute_deficit_for_queue_item
from backend.app.services.finance_budget import (
    create_budget_reservation,
    is_billing_enabled,
    release_budget_reservation,
    validate_print_budget,
)
from backend.app.services.ha_sensor_manager import ha_sensor_manager
from backend.app.services.inventory_stock import StockEntry, inventory_stock, stock_in
from backend.app.services.mqtt_relay import mqtt_relay
from backend.app.services.notification_content import NotificationFilament
from backend.app.services.notification_service import notification_service
from backend.app.services.plate_changer import is_count_pending, is_count_unknown
from backend.app.services.print_cost_estimate import estimate_queue_source_cost
from backend.app.services.printer_manager import (
    printer_manager,
    printer_tray_layout,
    supports_airduct,
    supports_chamber_heater,
    supports_chamber_temp,
    supports_drying,
    supports_drying_while_printing,
)
from backend.app.services.queue_item_printer import drop_printer_resolved
from backend.app.services.queue_print_time import job_print_time_sql
from backend.app.services.queue_todo import (
    FilamentHold,
    ShortTray,
    TodoFilament,
    filament_identity,
    todo_filament_from_requirement,
)
from backend.app.services.slot_nozzle import (
    RackHotend,
    normalise_flow,
    rack_hotend_fits,
    rack_hotend_nozzle,
    reports_two_nozzles,
    volume_type_flow,
)
from backend.app.services.smart_plug_manager import is_monitor_only, publish_plug_state, smart_plug_manager
from backend.app.services.spool_assignment_notifications import (
    _global_tray_from_assignment,
    _slot_label_from_global_tray,
)
from backend.app.services.spool_identity import forced_trays, forced_variant
from backend.app.utils.ams_drying import is_countdown_parked
from backend.app.utils.approved_colors import accepted_colors, accepted_label
from backend.app.utils.archive_paths import archive_photos_dir
from backend.app.utils.color_utils import color6_key, forced_colors_match, perceptual_color_distance
from backend.app.utils.filament_types import canonical_filament_type
from backend.app.utils.filename import InvalidFilenameError, derive_remote_filename, validate_print_filename
from backend.app.utils.library_paths import move_library_photos
from backend.app.utils.local_time import utcnow_naive
from backend.app.utils.mixed_filaments import (
    extract_mixed_filaments_from_3mf,
    pad_mapping_for_mixed_slots,
    project_slot_count,
)
from backend.app.utils.printer_models import (
    gcode_mismatch_message,
    is_dual_nozzle_model,
    is_gcode_compatible,
    is_nozzle_rack_model,
    model_rack_ams,
    normalize_printer_model,
)
from backend.app.utils.threemf_tools import (
    default_plate_number,
    extract_extruder_flows_from_3mf,
    extract_extruder_nozzles_from_3mf,
    extract_rack_plan_from_3mf,
    extract_slot_extruders_from_3mf,
    plate_bed_temperature,
    select_plate_gcode_name,
)
from backend.app.utils.tray_ids import (
    EXTERNAL_AMS_ID,
    AmsType,
    TrayLayout,
    external_slot_index,
    is_ams_ht_id,
    is_external_tray,
    rack_slot_in_hotend,
    reconcile_use_ams,
    reports_no_ams,
    unit_label,
)

logger = logging.getLogger(__name__)

# `ams_status` main value while the AMS loads or unloads filament (#4051).
AMS_MAIN_FILAMENT_CHANGE = 1


def _plate_clear_holds(printer_id: int, require_plate_clear: bool) -> bool:
    """Whether the plate-clear gate holds this printer's queue right now.

    ``require_plate_clear`` is the app setting; the printer's own setting
    overrides it (#2860).
    """
    return plate_clear.applies(printer_id, require_plate_clear) and printer_manager.is_awaiting_plate_clear(printer_id)


def plate_changer_reads_empty(printer_id: int, plates_remaining: int | None) -> bool:
    """Whether a plate changer counts as having no plate left (#3575).

    No remaining count, or one whose count could not be booked, reads as empty:
    the safe side. Shared by the queue pass and the "To do" list (#3615).
    """
    return plates_remaining is None or plates_remaining <= 0 or is_count_unknown(printer_id)


def _ams_slot_label(ams_id: int, tray_id: int, layout: TrayLayout | None = None) -> str:
    """Human slot name for an assignment tuple, in the spelling already in use.

    Composed from the notification side's own pair rather than spelled out again
    here. The hand-rolled version this replaces got three real slot kinds wrong:
    ams_id 254 fell into its ``>= 128`` branch and came out as ``HT-`` plus
    ``chr(191)``; both externals collapsed to one label, because an external
    assignment stores ams_id 255 with tray_id picking left or right
    (inventory.py:1771, ``ext_id = data.tray_id + 254``); and an A2L AMS-Lite,
    normalised to unit 6, read as ``AMS-G`` instead of ``Lite-``.

    Naming the same slot two ways is its own defect once an alert and the
    Inventory page are meant to be talking about the same tray, so this defers
    rather than adding a fifth spelling.

    ``layout`` is the printer's (``printer_tray_layout``): an H3C names its
    per-hotend external inputs "Ext-n".
    """
    return _slot_label_from_global_tray(_global_tray_from_assignment(ams_id, tray_id, layout), layout)


# (printer_id, ams_id, tray_id, spool_id) -> (remaining %, threshold %, colour name, the spool as a filament)
_FilamentLowSlots = dict[tuple[int, int, int, int], tuple[float, float, str | None, NotificationFilament | None]]

# Minimum seconds between low-filament checks. Matches the scheduler's idle
# interval: the fast path runs every 3 s while an upload is in flight, and a
# low spool does not need answering at that resolution (#2913).
_FILAMENT_LOW_MIN_INTERVAL = 30.0

# Minimum seconds between stock forecast checks (#2955). The forecast is in whole
# days, so a finer check would only repeat the same answer.
_STOCK_FORECAST_MIN_INTERVAL = 3600.0

# The settings row that holds which stock alerts have already been sent (#2955).
_STOCK_ALERTS_SETTING_KEY = "stock_alerts_notified"

# The Inventory page asks for this many usage records and the forecast panel
# builds its rates from them; the alert reads the same window so the two agree.
_STOCK_FORECAST_HISTORY_LIMIT = 5000


def _spoolman_time(value: object) -> datetime | None:
    """A Spoolman ISO timestamp, or None when missing or unreadable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _remaining_percent(label_weight: int | float | None, weight_used: float | None) -> float | None:
    """Remaining filament as a percentage of the label weight.

    The same arithmetic the Inventory page's Low Stock count uses, and it works
    unchanged in both inventory modes: internal spools store ``weight_used``
    directly, and ``_map_spoolman_spool`` derives it from Spoolman's
    ``remaining_weight`` so the shape matches. Returns None when there is no
    label weight to be a percentage of -- a spool that cannot say how full it
    started cannot say how empty it is.
    """
    if not label_weight or label_weight <= 0:
        return None
    remaining = max(0.0, float(label_weight) - float(weight_used or 0.0))
    return remaining / float(label_weight) * 100.0


# Dispatch-toast progress throttling (#1625 follow-up). Mirrors the legacy
# background_dispatch.py upload_progress_callback (200 ms time gate + 256 KB
# byte gate) from before the scheduler unification. Time gate keeps small
# files from going silent (a single 8 KB chunk fires once and that's it);
# byte gate caps the broadcast rate on slow LAN where 200 ms covers many
# chunks. uploaded >= total always emits so the bar closes cleanly even on
# sub-200 ms files.
_DISPATCH_PROGRESS_BYTE_STEP = 256 * 1024
_DISPATCH_PROGRESS_MIN_INTERVAL_SECS = 0.2
# How far back chamber temperature samples are retained. 2h comfortably spans
# any soak a user can configure (capped at 30 min) plus the plate-clearing gap
# before the next print.
_CHAMBER_HISTORY_TTL_SECONDS = 7200
# Fallback for `queue_keep_warm_max_minutes` — how long the bed may be held
# warm on a printer sitting in FINISH before the heaters are shut off. Users
# who clear plates promptly will want far less than this; it is deliberately
# the cautious end, since the cost of it being too short is only a re-soak.
_KEEP_WARM_MAX_MINUTES_DEFAULT = 120
# Max acceptable gap between two consecutive chamber samples before we treat
# the older one as belonging to a separate observation run (printer went
# offline and came back). Above ~30s cadence with a safety margin.
_CHAMBER_SAMPLE_MAX_GAP_SECONDS = 60.0
# How long the chamber must read below target before we accept that it really
# cooled. An enclosed chamber's thermal mass cannot lose and regain several
# degrees quickly: measured on an X1C, falling from ~55°C to below 48°C took
# 23-73 minutes (~0.2 C/min), while the fastest drop ever recorded was
# 27 C/min — impossible for that mass, i.e. a sensor artifact. Brief
# sub-target readings are therefore a door opening or noise, not lost soak,
# and a plate swap (exactly when keep-warm is running) produces one. Six
# minutes clears the longest such artifact observed (~5 min once bracketed by
# its neighbouring samples) and still sits far below the 23-minute floor for
# real cooling.
_CHAMBER_DIP_GRACE_SECONDS = 360.0
# How often the preheat stage re-checks that the item it is heating for still
# wants to be printed. Cancelling only writes `status` to the database — it
# cannot interrupt a coroutine parked in `asyncio.sleep` — so without this the
# heaters run for the rest of max_wait + soak (45 min at the default settings)
# and the printer stays in `busy_printers`, blocking every other queued item
# behind a print that is not happening.
_PREHEAT_CANCEL_CHECK_SECONDS = 10.0
# set_airduct_mode modeId values (bambu_mqtt.py:5937 — 0 cooling, 1 heating).
_AIRDUCT_MODE_COOLING = 0
_AIRDUCT_MODE_HEATING = 1

# How long a queue row may stay 'printing' while its printer sits in a terminal
# state before the scheduler closes it itself (#2829).
#
# A real completion arrives within seconds of the printer going terminal, so
# five minutes is far outside the normal path — this only ever sees a row whose
# completion was refused or never delivered. It is the whole cost of the
# failure to the user, though: a stranded row blocks every later job for that
# printer, so it should not be raised without reason.
_STRANDED_PRINTING_GRACE_SECONDS = 300.0

# gcode_state values that mean the print is over, mapped to the queue status
# they imply. Mirrors the mapping in bambu_mqtt's completion detection
# (FINISH -> completed, FAILED -> failed, anything else terminal -> aborted,
# which the queue calls cancelled) so a recovered row cannot disagree with one
# closed by the normal path.
_TERMINAL_STATE_QUEUE_STATUS = {
    "FINISH": "completed",
    "FAILED": "failed",
    "IDLE": "cancelled",
}


def _terminal_queue_status(state) -> str | None:
    """Queue status implied by *state*, or None if the print is not over.

    None for a disconnected printer as well as a busy one: a printer we are not
    talking to has a stale ``state`` field that proves nothing about what it is
    doing now.
    """
    if state is None or not getattr(state, "connected", False):
        return None
    return _TERMINAL_STATE_QUEUE_STATUS.get(getattr(state, "state", None))


@dataclass
class _KeepWarmEntry:
    """Per-printer keep-warm state.

    - ``started``: monotonic time when keep-warm first fired for this printer.
      Used by the max-duration timeout.
    - ``held_target``: last bed target we successfully published. On release
      we only send bed-off when firmware still reports this value, so a user
      or subsequent print that changed the target isn't clobbered.
    - ``expired``: latched True when the max-duration timeout fires. Prevents
      re-engagement (and re-seeding of ``started``) on subsequent ticks. The
      release sweep drops the entry entirely once the printer leaves the
      candidate set.
    """

    started: float
    held_target: int
    expired: bool = False


# Auto-drying re-arm guards (#2770).
#
# An AMS reports HIGHER relative humidity while it is warm than once it has
# cooled: measured on an H2D/AMS 2 Pro at 10-13% cold against 15-20% throughout
# every drying cycle, and the same unit read 16-20% across a full 12 h dry. A
# threshold set inside that band therefore cannot be satisfied while the box is
# hot, and the firmware is free to end a cycle whenever it decides the filament
# is dry — so the next 30 s pass sees dry_time 0 with the reading still above
# the threshold and arms another cycle. The reporter's log has five 12-hour
# cycles armed inside four hours, one of them six seconds after the previous
# ended.
#
# The cooldown stops the six-second re-arm; the unproductive-cycle cap stops the
# loop. Neither ever stops a running cycle — both only gate STARTING one, so a
# manual or firmware-run dry is untouched.
AUTO_DRY_REARM_COOLDOWN_SECONDS = 30 * 60
AUTO_DRY_MAX_UNPRODUCTIVE_CYCLES = 2
# A cycle whose timer stood still (#3478): the firmware took the command and
# left the heater off, so dry_time stays put with dry_status Off. It tells
# nothing about humidity, so it has its own counter; this many in a row
# suspends the unit with a message that says the unit did not heat, not that
# the threshold is too low.
AUTO_DRY_MAX_NEVER_HEATED_CYCLES = 2


def _never_heated(unit_state: dict[str, object]) -> int:
    """Cycles in a row whose timer stood still on this unit (#3478)."""
    count = unit_state.get("never_heated")
    return count if isinstance(count, int) else 0


# Sustained-humidity wait (#2518): an above-threshold streak is only
# "continuous" if some pass observed it within the gap ceiling. A unit that
# goes unobserved longer (print running, printer disconnected, sensor silent)
# restarts its streak rather than inheriting a stale one. The ceiling is
# derived from the scheduler cadence — four missed passes — with this floor so
# a fast-polling configuration does not void streaks on a single hiccup.
AUTO_DRY_SUSTAINED_GAP_FLOOR_SECONDS = 120

# The dryers auto-drying starts cycles on (drying_plan.dryer_type): AMS 2 Pro,
# AMS HT and the H3C's AMS 3H (#3892).
AUTO_DRYING_DRYERS = frozenset({"n3f", "n3s", "n10a"})

# How long a finished scheduled drying row is kept before it is pruned.
SCHEDULED_DRYING_RETENTION_DAYS = 7
# How often that prune actually runs. The check itself is called on every queue
# pass — every 3s while dispatching — and issuing the DELETE is what begins a
# write transaction, which SQLite serialises against every other writer. Rows
# only become prunable a week after they finish, so anything short of hourly is
# paying that cost for nothing.
SCHEDULED_DRYING_PRUNE_INTERVAL_SECONDS = 60 * 60


class _UploadProgressBridge:
    """Thread-safe bridge from ``upload_file_async`` to the WS broadcaster.

    ``upload_file_async`` runs the FTP transfer in an executor thread and
    invokes its ``progress_callback`` from that thread, so the callback
    body cannot ``await`` directly. This bridge captures the asyncio loop
    at construction (on the scheduler thread) and uses
    ``run_coroutine_threadsafe`` to hop back. The byte/time throttle
    matches the legacy background_dispatch.py path 1:1 so the toast feels
    identical to the pre-#1625 experience.

    Failures inside the emit are swallowed — progress is a UX nicety, the
    upload itself must not fail because of a WS hiccup.
    """

    def __init__(self, user_id: int | None, queue_item_id: int):
        self._user_id = user_id
        self._queue_item_id = queue_item_id
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._last_emit_bytes = 0
        self._last_emit_monotonic = 0.0
        self._has_emitted = False

    def __call__(self, bytes_transferred: int, total_bytes: int) -> None:
        if self._loop is None or total_bytes <= 0:
            return
        now = time.monotonic()
        # Mirrors legacy bg-dispatch: emit if first call OR upload complete
        # OR 200 ms elapsed OR ≥256 KB transferred since last emit. Two of
        # the four matter most: first-call so the user sees something even
        # for sub-chunk-size files; uploaded >= total so the bar locks at
        # 100% even when the throttle would otherwise eat it.
        should_emit = (
            not self._has_emitted
            or bytes_transferred >= total_bytes
            or now - self._last_emit_monotonic >= _DISPATCH_PROGRESS_MIN_INTERVAL_SECS
            or bytes_transferred - self._last_emit_bytes >= _DISPATCH_PROGRESS_BYTE_STEP
        )
        if not should_emit:
            return
        self._has_emitted = True
        self._last_emit_bytes = bytes_transferred
        self._last_emit_monotonic = now
        try:
            asyncio.run_coroutine_threadsafe(
                ws_manager.send_queue_item_upload_progress(
                    user_id=self._user_id,
                    queue_item_id=self._queue_item_id,
                    bytes_transferred=bytes_transferred,
                    total_bytes=total_bytes,
                ),
                self._loop,
            )
        except Exception:
            pass  # progress is best-effort, never block the upload


# Bambu firmware states that mean the project_file has actually been accepted
# and the printer is now processing / running / paused mid-print. Used by the
# dispatch watchdog (#1370): a transition into one of these states means the
# print landed, anything else (e.g. FINISH -> IDLE after the user dismisses
# a post-print prompt) is NOT a valid "command landed" signal even though the
# state value did change. SLICING is included because some firmwares park
# briefly in SLICING between PREPARE and RUNNING while parsing the g-code.
_ACTIVE_PRINT_STATES: frozenset[str] = frozenset({"PREPARE", "SLICING", "RUNNING", "PAUSE"})


def _print_running(printer_id: int, printing_ids: set[int] | None) -> bool:
    """Whether a print runs or is being started on *printer_id* (#4021).

    ``printing_ids`` are the scheduler's own (a queue job printing, a printer
    claimed or uploaded to); a print started on the printer itself shows in its
    reported state. Its last print is then still to end, so a failed one before
    it does not hold the printer.
    """
    if printing_ids and printer_id in printing_ids:
        return True
    if not printer_manager.is_connected(printer_id):
        return False
    status = printer_manager.get_status(printer_id)
    return status is not None and getattr(status, "state", None) in _ACTIVE_PRINT_STATES


# Active, but the print has not begun: a printer can still refuse the file here
# (H3C HMS 0502-4014 a few seconds into PREPARE), so the start watchdog keeps
# watching through these instead of taking them as a start (#3886).
_PREPARING_STATES: frozenset[str] = frozenset({"PREPARE", "SLICING"})

# How many times the start-watchdog may revert an item to 'pending' before it
# gives up and fails the row instead (#2555). Each attempt costs a full 3MF
# re-upload plus the watchdog's wait, so a wedged printer left to retry forever
# both never recovers and starves the other printers of dispatch slots. Three
# is chosen to clear the transient causes the watchdog already recovers from —
# a lost MQTT publish on a half-broken session (#887/#936) is fixed by the
# force-reconnect on the very next attempt — while still bounding the loop.
DISPATCH_MAX_ATTEMPTS = 3

# Upload failures that mean the file never reached the printer's storage: the
# file service refused or never answered (#3210). These put the item back in
# the queue instead of failing it, because nothing about the job is wrong --
# and failing it left the printer idle, so the next pass handed it the next
# item, which failed the same way. One P2S whose file service was out of
# connection slots ate 43 queued jobs in ten minutes that way.
#
# STORAGE (a missing, full or unusable card or USB drive) and AUTH (a rejected
# access code) were left out at first, because they need the user. But
# failing the item leaves the printer just as idle, and #3409's H2D with an
# unusable USB stick ate seven jobs within an hour. Every job sent to that
# printer fails the same way, so they wait too; the retry finds the fix once
# the user has made it.
#
# A 553 can also be this one file: a name the card's filesystem cannot hold.
# That one fails the item, see `_start_print`.
#
# Not here: NOT_FOUND (a path problem, which can be this one file), UNKNOWN,
# and an upload that overran its deadline -- each retry of that costs a whole
# upload that would be just as slow.
_UPLOAD_REQUEUE_KINDS: frozenset[FtpFailureKind] = frozenset(
    {
        FtpFailureKind.HANDSHAKE,
        FtpFailureKind.SESSIONS,
        FtpFailureKind.COOLOFF,
        FtpFailureKind.TIMEOUT,
        FtpFailureKind.NETWORK,
        FtpFailureKind.STORAGE,
        FtpFailureKind.AUTH,
    }
)


def _rfid_read_hold_reason(printer_label: str) -> str:
    """The queue row's wording while the AMS reads spools before the job (#3131).

    Busy-shaped: the job starts by itself when the read is over.
    """
    return f"Busy: {printer_label} (reading AMS spools)"


def _trashed_library_files(item: PrintQueueItem) -> tuple[str, ...]:
    """The names of the files in the library trash that keep ``item`` from printing (#3968).

    Read from the loaded relationships, which keep a trashed row (library
    deletes are soft). A file that is gone altogether is left to dispatch.

    A job with versions for several models (#671) has no file of its own: the
    row carries the version a pass checked last. It is held only when none of
    its versions is left to print (#4023); a trashed version is skipped like a
    deleted one, and the job runs on another model's printer. Its trashed
    versions are all named then, as restoring any one lets it print.
    """
    if item.variants:
        if any(_variant_can_print(v) for v in item.variants):
            return ()
        return tuple(dict.fromkeys(v.library_file.filename or "" for v in item.variants if v.library_file is not None))
    library_file = item.library_file
    if library_file is None or library_file.deleted_at is None:
        return ()
    return (library_file.filename or "",)


_TRASH_HOLD_ONE = " is in the library trash — restore it to print this job"
_TRASH_HOLD_MANY = " are in the library trash — restore one to print this job"
# Between the trash text and what a staged job waits for behind it (#4023).
_TRASH_HOLD_SEP = "; "


def _trashed_file_hold_reason(filenames: tuple[str, ...]) -> str:
    """The waiting text of a job whose file, or every version's file, is in the library trash (#3968)."""
    names = ", ".join(f"'{name}'" for name in filenames)
    return f"{names}{_TRASH_HOLD_ONE if len(filenames) == 1 else _TRASH_HOLD_MANY}"


def _reason_behind_trash(reason: str | None) -> str | None:
    """What a staged job waited for before its file went to the trash (#4023).

    The trash hold writes its text in front of a staged job's wait, as
    "<trash text>; Needs PLA Red", so the wait is still there once the file
    is restored, also after a restart. Any other reason comes back as it is;
    the trash text alone comes back as None.
    """
    if not reason or not reason.startswith("'"):
        return reason
    for marker in (_TRASH_HOLD_ONE, _TRASH_HOLD_MANY):
        if (at := reason.find(marker)) != -1:
            rest = reason[at + len(marker) :]
            return rest[len(_TRASH_HOLD_SEP) :] if rest.startswith(_TRASH_HOLD_SEP) else None
    return reason


def _last_print_failed_clause(names: list[str]) -> str:
    """The waiting-reason clause naming printers held by a failed last print (#3965)."""
    return f"{LAST_PRINT_FAILED_PREFIX}{', '.join(names)}"


def _without_trays(state: tuple) -> tuple:
    """A hold state (``PrintScheduler._hold_state``) without the printer's trays (#3968)."""
    return state[:3] + state[4:]


def _scheduled_later(item: PrintQueueItem, now: datetime) -> bool:
    """Whether ``item`` is scheduled for later than ``now`` (stored as UTC)."""
    sched = item.scheduled_time
    if sched is None:
        return False
    if sched.tzinfo is None:
        sched = sched.replace(tzinfo=timezone.utc)
    return sched > now


def _hex(mask: int | None) -> str:
    return "-" if mask is None else f"{mask:x}"


def _refused_upload_hold_reason(printer_label: str, kind: FtpFailureKind | None) -> str:
    """What a job waiting on a printer that refused its last upload shows.

    Storage and the access code need the user to do something, so they say
    what, and so does a printer out of FTP sessions: those have been seen to
    stay until the printer restarts (#3474). The rest clear on their own.
    """
    if kind is FtpFailureKind.STORAGE:
        return f"{printer_label} refused to store the file — check its SD card or USB drive. {_REFUSED_UPLOAD_TAIL}"
    if kind is FtpFailureKind.AUTH:
        return (
            f"{printer_label} refused the file transfer — check its access code on the Printers page. "
            f"{_REFUSED_UPLOAD_TAIL}"
        )
    if kind is FtpFailureKind.SESSIONS:
        return (
            f"{printer_label} has no file-transfer sessions left (421 too many connections) — "
            f"if this does not clear within a few minutes, restart the printer. {_REFUSED_UPLOAD_TAIL}"
        )
    return f"{printer_label} is not accepting files — {_REFUSED_UPLOAD_TAIL}"


_REFUSED_UPLOAD_TAIL = "Bambuddy will retry automatically"


def _asks_nothing_new(waiting_reason: str) -> bool:
    """A model job's reason made only of busy printers and printers that refused an upload.

    The refusal sent its own notification (`_requeue_after_upload_refused`),
    so this one has nothing to add.
    """
    parts = [p.strip() for p in waiting_reason.split(" | ")]
    return all(p.startswith("Busy:") or p.endswith(_REFUSED_UPLOAD_TAIL) for p in parts)


# How long a printer whose upload was put back stays out of dispatch (#3210).
# The first window matches the FTP client's own handshake cool-off, so the
# retry lands after the client would talk to the printer again anyway. Each
# further refusal in a row doubles it, up to the cap: #3210's printer refused
# for some 40 hours, and every retry costs a preheat cycle where preheat is on,
# five connection attempts and a page of log. A successful upload resets it.
UPLOAD_FAILURE_BACKOFF_SECONDS = 300
UPLOAD_FAILURE_BACKOFF_MAX_SECONDS = 3600


def _upload_backoff_seconds(refusals: int) -> int:
    """Backoff after the *refusals*-th refused upload in a row (1-based)."""
    return min(UPLOAD_FAILURE_BACKOFF_SECONDS * 2 ** max(refusals - 1, 0), UPLOAD_FAILURE_BACKOFF_MAX_SECONDS)


@dataclass(slots=True)
class _ModelCandidate:
    """One (file, printer model) pair the model-based matcher may try.

    Model-based assignment used to have exactly one of these per item, held
    directly in the item's own columns. Cross-model queue items (#671) have
    several, held in ``print_queue_variants``. Both shapes are normalised into
    this so the matching, the cross-model gate and the waiting-reason handling
    are written once and an item without variants provably takes the same path
    it took before variants existed.

    ``variant`` is None for the item's own columns and set for a real variant
    row, which is what :meth:`PrintScheduler._resolve_variant` writes onto the
    item once that candidate wins.
    """

    target_model: str | None
    sliced_for: str | None
    required_filament_types: str | None
    filament_overrides: str | None
    variant: "PrintQueueVariant | None" = None
    # Nozzle diameter (mm) the file was sliced for, None when unknown (#3536).
    sliced_nozzle: float | None = None
    # Size per MQTT extruder the plate prints with, None when unknown (#3814).
    extruder_nozzles: dict[int, float] | None = None
    # Flow per MQTT extruder the plate prints with, None when unknown (#4152).
    extruder_flows: dict[int, str] | None = None
    # This file prints from an external spool only (#4128).
    external_spool_only: bool = False


def _external_only(source) -> bool:
    """Whether a queue item or one of its versions prints from an external spool only (#4128)."""
    return getattr(source, "external_spool_only", None) is True


def _names_ams_tray(mapping: list | None) -> bool:
    """Whether ``mapping`` sends a slot anywhere but to an external spool; an unresolved slot is not a tray."""
    return any(_is_tray_id(t) and t >= 0 and not _is_external_tray(t) for t in mapping or ())


def _variant_can_print(variant) -> bool:
    """Whether a version's file is there to print: not deleted, not in the trash.

    The same test ``_candidates_for`` drops the others with; the queue API
    reports it per version, so the page leaves them out of a job's time too.
    """
    return variant.library_file is not None and variant.library_file.deleted_at is None


def _sjf_print_time(item) -> int | None:
    """The time Shortest Job First orders a pending job by.

    A job with alternatives (#671) that no printer has taken could run any of
    its versions that can print, so it orders by the shortest of them; a time
    of 0 or less is unknown, and a job with none known sorts last. The row's
    own time is only the job's once a printer has taken a version. Worked out
    from the versions rather than stored, so a deleted version or a row
    written before this rule cannot leave a stale time behind.
    ``_sjf_print_time_sql`` is the same in the queue query; the queue page's
    ``schedulingPrintTime`` too.
    """
    if item.printer_id is None and item.variants:
        known = [
            v.print_time_seconds
            for v in item.variants
            if _variant_can_print(v) and v.print_time_seconds is not None and v.print_time_seconds > 0
        ]
        return min(known) if known else None
    return item.print_time_seconds


def _sjf_print_time_sql():
    """``_sjf_print_time`` as a column expression, for ORDER BY."""
    return job_print_time_sql(func.min)


def _sliced_for_model(archive, library_file) -> str | None:
    """Model a 3MF declares it was sliced for, from whichever source holds it."""
    if archive is not None:
        return archive.sliced_for_model
    if library_file is not None and library_file.file_metadata:
        return library_file.file_metadata.get("sliced_for_model")
    return None


def _sliced_nozzle(archive, library_file) -> float | None:
    """Nozzle diameter (mm) a 3MF was sliced for, None when unknown (#3536).

    Fail-safe: a missing, unparsable or non-positive value means "unknown", and
    unknown never excludes a printer. Not rounded here; the tolerance lives in
    ``_nozzle_mismatch_message``.
    """
    if archive is not None:
        raw = archive.nozzle_diameter
    elif library_file is not None and library_file.file_metadata:
        raw = library_file.file_metadata.get("nozzle_diameter")
    else:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# (path, mtime_ns, size, plate) -> the reader's answer, one cache per reader:
# sizes (#3814) and flows (#4152). Candidates are rebuilt on every scheduler
# pass, the file rarely changes.
_EXTRUDER_NOZZLES_CACHE: "OrderedDict[tuple, dict | None]" = OrderedDict()
_EXTRUDER_FLOWS_CACHE: "OrderedDict[tuple, dict | None]" = OrderedDict()
_EXTRUDER_NOZZLES_CACHE_MAX = 256


def _file_extruder_nozzles(archive, library_file, plate_id: int | None) -> dict[int, float] | None:
    """Nozzle size per MQTT extruder a queued file's plate prints with (#3814).

    None when unknown, which never holds a printer back: no file, a file that
    cannot be read, or a single-nozzle one (see
    ``extract_extruder_nozzles_from_3mf``). Never raises.
    """
    return _file_extruder_read(
        _EXTRUDER_NOZZLES_CACHE, extract_extruder_nozzles_from_3mf, archive, library_file, plate_id
    )


def _file_extruder_flows(archive, library_file, plate_id: int | None) -> dict[int, str] | None:
    """Nozzle flow per MQTT extruder a queued file's plate prints with (#4152).

    None when unknown, which never holds a printer back (see
    ``extract_extruder_flows_from_3mf``). Never raises.
    """
    return _file_extruder_read(_EXTRUDER_FLOWS_CACHE, extract_extruder_flows_from_3mf, archive, library_file, plate_id)


def _file_extruder_read(cache: OrderedDict, reader, archive, library_file, plate_id: int | None):
    """``reader``'s answer for a queued file's plate, cached by file revision."""
    try:
        if archive is not None:
            path = settings.base_dir / archive.file_path
        elif library_file is not None:
            lib_path = Path(library_file.file_path)
            path = lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path
        else:
            return None
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size, plate_id)
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        needed = reader(path, plate_id=_effective_plate_id(plate_id, path))
    except Exception:
        return None
    cache[key] = needed
    while len(cache) > _EXTRUDER_NOZZLES_CACHE_MAX:
        cache.popitem(last=False)
    return needed


def _filament_constraints(candidate: _ModelCandidate) -> tuple[list[str] | None, list[dict] | None]:
    """The filament a candidate needs, as ``(types, overrides)``.

    Both columns are JSON text written by the slicer step. Malformed content is
    treated as no constraint rather than as an error: a job whose overrides
    cannot be parsed still prints, it just gets no filament-based narrowing.

    Overrides carry their own types, so the returned type list is the union of
    the two — an override on one slot must not drop the requirements of the
    slots it says nothing about.

    Shared by the matcher and by the smart-plug wake step so both ask a printer
    for the same filament (#2876). Waking a printer the matcher would then
    reject on colour is the bug this exists to prevent.
    """
    required_types = None
    if candidate.required_filament_types:
        try:
            required_types = json.loads(candidate.required_filament_types)
        except json.JSONDecodeError:
            pass

    filament_overrides = None
    if candidate.filament_overrides:
        try:
            filament_overrides = json.loads(candidate.filament_overrides)
        except json.JSONDecodeError:
            pass

    if candidate.external_spool_only and isinstance(filament_overrides, list):
        # So the texts and the "To do" list say where to load it (#4128).
        filament_overrides = [{**o, "external_only": True} for o in filament_overrides]

    effective_types = required_types
    if filament_overrides:
        override_types = sorted({o["type"] for o in filament_overrides if "type" in o})
        if override_types:
            effective_types = sorted(set(required_types or []) | set(override_types))

    return effective_types, filament_overrides


def _could_take_printer(item: PrintQueueItem, printer_id: int, printer_model: str | None) -> bool:
    """Whether ``item`` was competing for the printer another item just took.

    The SJF starvation guard marks a job as jumped when a shorter one lower in
    the queue takes a printer it wanted. A pinned job and an "Any <model>" job
    compete for the same printer, so the guard has to look across both lanes
    (#3200); looking only inside the dispatched item's own lane let a stream of
    short model-based jobs hold a longer pinned job back indefinitely.

    Location filters are not checked: over-marking only lifts an item that was
    going to wait anyway, while under-marking is the starvation this prevents.
    """
    if item.printer_id is not None:
        return item.printer_id == printer_id
    if not printer_model:
        return False
    wanted = (normalize_printer_model(printer_model) or printer_model).lower()
    models = [v.target_model for v in item.variants] if item.variants else [item.target_model, *item.extra_models]
    return any(m and (normalize_printer_model(m) or m).lower() == wanted for m in models)


def _candidates_for(item: PrintQueueItem) -> list[_ModelCandidate]:
    """Candidate files for ``item``, best first.

    An item with no variant rows yields exactly one candidate built from its own
    columns — the pre-#671 behaviour, unchanged.

    Variants come back least-attempted first, ties broken by the user's
    ``position``. On the first pass every count is zero, so this is purely the
    user's priority order. After a start-watchdog bounce the printer that failed
    drops behind, so the next lap tries the other machine rather than spending the
    item's whole retry budget on the one that is wedged. Once every candidate has
    been tried equally often they cycle again, which keeps the item-level
    ``DISPATCH_MAX_ATTEMPTS`` bound from #2555 intact — a job with alternatives
    still gives up, it just does not give up without trying them.
    """
    if not item.variants:
        if not item.archive_id and not item.library_file_id:
            # Nothing to print at all. Dispatching would fail deep in the upload
            # on "No archive_id or library_file_id"; the caller holds the item
            # with an explanation instead.
            return []
        # The same file for each model the job may run on: its target model
        # first, then the ones the operator added (#2590). Each passes the
        # cross-model gate below against the file, and an added model must
        # share the target model's G-code too: a file that does not say what
        # it was sliced for would pass that gate for any model, and a row
        # written past the queue routes could name one from another family.
        models = [
            item.target_model,
            *(m for m in item.extra_models if item.target_model and is_gcode_compatible(item.target_model, m)),
        ]
        return [
            _ModelCandidate(
                target_model=model,
                sliced_for=_sliced_for_model(item.archive, item.library_file),
                required_filament_types=item.required_filament_types,
                filament_overrides=item.filament_overrides,
                sliced_nozzle=_sliced_nozzle(item.archive, item.library_file),
                extruder_nozzles=_file_extruder_nozzles(item.archive, item.library_file, item.plate_id),
                external_spool_only=_external_only(item),
                extruder_flows=_file_extruder_flows(item.archive, item.library_file, item.plate_id),
            )
            for model in models
        ]

    # Drop candidates whose file is gone or in the trash. Both are reachable and
    # neither is covered by the schema: library deletes are soft (the row lives
    # on with ``deleted_at`` set, which no foreign key can express), and SQLite
    # ships with ``PRAGMA foreign_keys`` off, so the ON DELETE CASCADE never
    # fires there and a hard delete leaves the variant row pointing at nothing.
    usable = [v for v in item.variants if _variant_can_print(v)]

    ordered = sorted(usable, key=lambda v: (v.attempt_count or 0, v.position, v.id))
    return [
        _ModelCandidate(
            target_model=v.target_model,
            sliced_for=_sliced_for_model(None, v.library_file),
            required_filament_types=v.required_filament_types,
            filament_overrides=v.filament_overrides,
            variant=v,
            sliced_nozzle=_sliced_nozzle(None, v.library_file),
            extruder_nozzles=_file_extruder_nozzles(None, v.library_file, v.plate_id),
            external_spool_only=_external_only(v),
            extruder_flows=_file_extruder_flows(None, v.library_file, v.plate_id),
        )
        for v in ordered
    ]


# Why a job for any printer of a model waits when every free one's last print
# failed. The queue page matches it to offer Resume for the model.
MODEL_GATE_WAIT_REASON = "The last print failed on every free matching printer"
# The clause naming them next to what else a model job waits for (#3965).
LAST_PRINT_FAILED_PREFIX = "Last print failed: "


def _collapse_waiting_reasons(per_model: list[tuple[str | None, str]]) -> str | None:
    """Fold one waiting reason per candidate into a single line for the item.

    A cross-model item produces a reason per candidate, and pasting them
    together unlabelled reads as gibberish ("No idle printer; PETG not loaded"
    — on which machine?). Each reason is prefixed with its model, except in the
    single-candidate case where the item already displays its target model and
    the prefix would be noise.

    Identical reasons collapse rather than repeat, so three idle-less models
    read as one clause.

    When *every* candidate is merely busy the parts are joined with the ``" | "``
    separator :meth:`PrintScheduler._is_busy_only` already parses, and left
    unprefixed. That case must keep testing busy-only: a fleet that is simply
    printing needs no user action, and labelling the clauses would turn each pass
    over a two-model item into a "job waiting" notification.
    """
    reasons = [(model, reason) for model, reason in per_model if reason]
    if not reasons:
        return None
    if len(reasons) == 1:
        return reasons[0][1]

    distinct = list(dict.fromkeys(reason for _model, reason in reasons))
    if len(distinct) == 1:
        return distinct[0]

    if all(PrintScheduler._is_busy_only(reason) for _model, reason in reasons):
        return " | ".join(distinct)

    return "; ".join(f"{model or 'unassigned'}: {reason}" for model, reason in reasons)


def _candidate_model_label(candidates: list[_ModelCandidate]) -> str | None:
    """Human label for the models an item is waiting on ("H2S or H2C").

    Notifications take a single target model. For a cross-model item the item's
    own ``target_model`` is whichever variant happens to be first, which reads as
    a lie once it is the H2C that actually runs — so name all of them.
    """
    models = list(dict.fromkeys(c.target_model for c in candidates if c.target_model))
    if not models:
        return None
    return " or ".join(models)


def _mapping_is_all_unresolved(mapping: list | None) -> bool:
    """True if ``mapping`` is a non-empty list whose every entry is the
    unresolved sentinel (-1 / None) — i.e. no required slot ever matched a tray.

    Such a mapping is a bug artifact: a frontend status-load race can serialize
    ``[-1]`` before the printer's AMS trays are known (#2589). It must be
    recomputed from live status at dispatch rather than trusted, otherwise it
    reaches the print command and is silently downgraded to external-spool mode.

    A partially-resolved mapping (``[-1, -1, 5]`` where slot 3 matched, or a
    padding ``-1`` for a slot this plate does not print) is NOT unresolved. An
    explicit external selection (``>= 254``) is NOT unresolved either — those
    keep their meaning.
    """
    if not isinstance(mapping, list) or not mapping:
        return False
    return all(t is None or (isinstance(t, int) and t < 0) for t in mapping)


def _is_tray_id(value: object) -> bool:
    """True when ``value`` can be read as a global tray ID.

    ``bool`` is a subclass of ``int``, so a hand-written API payload carrying
    ``true`` would otherwise be read as tray 1 and judged — or dispatched —
    against whatever happens to be loaded there.
    """
    return isinstance(value, int) and not isinstance(value, bool)


# Prefix of the waiting_reason `_block_on_unmatched_filament` writes when it
# stages an item (#2799). The manual_start branch clears every other reason on
# a staged item (#3074); this one is the reason it was staged, so it stays.
# A job held on its own printer names it: "A1 Left needs PLA Lava Red" (#3590).
# A job released to the pool has no printer and keeps the bare "Needs ...".
_UNMATCHED_HOLD_PREFIX = "Needs "
_UNMATCHED_HOLD_VERB = " needs "

# Appended to a forced filament in a waiting reason when the built-in inventory
# knows the filament and has no spool of it left (#3590). Stable text, no grams,
# so the reason does not change from pass to pass.
_NO_STOCK_SUFFIX = " \u2013 none left in inventory"


def held_by_scheduler(item: PrintQueueItem) -> bool:
    """Whether the scheduler, not the user, staged *item* for a manual start.

    Two gates do: the filament deficit (#1496, ``filament_short``) and the
    unmatched-filament hold (#2799, its waiting_reason). A copy of such a job
    is a new job that the same gates check on its own; carrying the
    ``manual_start`` over without the hold's marker would stage it as though
    the user had, for good (#3137).
    """
    return bool(item.filament_short) or _is_unmatched_hold_reason(item.waiting_reason)


# "Loaded filament first" (#3587): the reason a job skipped for filament shows,
# and the suffix that says when it gets priority. Wire format, parsed by the
# queue page (frontend/src/utils/waitingReason.ts) - change both together.
_FILAMENT_WAIT_PREFIX = "Waiting for filament: "
_NO_MATCH_PREFIX = "No matching material/color"
_PRIORITY_IN = " · priority in {hours} h"
_HAS_PRIORITY = " · has priority"
_PRIORITY_IN_RE = re.compile(r" · priority in \d+ h$")
# The grams of a short spool in a saved reason, as ``_deficit_amounts`` writes
# them. Only for a reason read back from the row: a pass knows its short
# printers by id. "more filament" is what a reason saved before #4033 says until
# the next pass writes it again.
_SHORT_SPOOL_RE = re.compile(r"\((?:(?:\d+ g left, )?needs \d+ g|needs more filament)\)")
# What separates entries and clauses in a reason, kept out of the colour names in it.
_REASON_SEPARATORS_RE = re.compile(r"[\s,;:|]+")
# A job held until the filament it uses is in its hotend (#4051). Wire format,
# parsed by the queue page (frontend/src/utils/waitingReason.ts) - change both together.
_NOT_LOADED_PREFIX = "Waiting for filament to be loaded: "

# How often an "any model" job held for low filament looks for another printer
# of its model that has enough (#3137). Each look matches its filament on every
# idle printer again, which a 30 s queue pass would otherwise repeat each time.
_SHORT_HOLD_RECHECK_SECONDS = 120


def _unmatched_hold_reason(printer_name: str, wanted: str) -> str:
    """The reason the unmatched-filament hold writes; ``printer_name`` is empty for a job no printer holds."""
    name = printer_name.strip()
    return f"{name}{_UNMATCHED_HOLD_VERB}{wanted}" if name else f"{_UNMATCHED_HOLD_PREFIX}{wanted}"


def _ams_slots_reported(raw_data: Mapping | None) -> bool | None:
    """Has every AMS slot firmware marks occupied reported its filament (#4079)?

    None when no AMS unit is reported (yet, or at all). A slot whose presence
    bit is set but which carries no type and no colour has not sent its
    filament; a slot without the bit is not waited for.
    """
    units = (raw_data or {}).get("ams") or []
    if not isinstance(units, list) or not any(isinstance(u, dict) for u in units):
        return None
    for unit in units:
        if not isinstance(unit, dict):
            continue
        for tray in unit.get("tray") or []:
            if spool_present(tray) is not True:
                continue
            tray_type = str(tray.get("tray_type") or "").strip()
            colour = str(tray.get("tray_color") or "").strip().upper()
            if not tray_type and colour in ("", "00000000"):
                return False
    return True


def _is_unmatched_hold_reason(reason: str | None, printer_name: str = "") -> bool:
    """True for the reason the unmatched-filament hold wrote when it staged the item.

    ``printer_name`` is the name of the printer the item is on. The form naming
    a printer is recognised only as that printer's own "<name> needs ": other
    reasons hold the word too, such as the filament scope hold "This file needs
    a filament ..." (#3522), and those are cleared on a staged item (#3074).
    """
    if not reason:
        return False
    if reason.startswith(_UNMATCHED_HOLD_PREFIX):
        return True
    name = printer_name.strip()
    return bool(name) and reason.startswith(f"{name}{_UNMATCHED_HOLD_VERB}")


def _filament_overrides_of(item: "PrintQueueItem | PrintQueueVariant") -> list:
    """The item's stored filament overrides, or an empty list when there are none or they don't parse."""
    try:
        overrides = json.loads(item.filament_overrides) if item.filament_overrides else []
    except (json.JSONDecodeError, TypeError):
        return []
    return overrides if isinstance(overrides, list) else []


def _is_filament_wait(reason: str | None) -> bool:
    """True when a model job's reason says it waits on filament (#3587).

    Busy-only and offline-only reasons are not: nothing needs loading there.
    Cross-model reasons carry a "<model>: " prefix, hence "in" and not startswith.
    """
    return bool(reason) and (_FILAMENT_WAIT_PREFIX in reason or _NO_MATCH_PREFIX in reason)


def _hold_part(reason: str | None) -> str:
    """The printer's own hold in a pinned job's reason, without the priority suffix (#4077).

    A taken printer's reason is the filament it lacks first, then the hold:
    "Waiting for filament: <wanted> | <hold>". Cut at the first separator, since
    the hold ends with the printer's name, which may contain one itself. Any
    other reason is returned whole.
    """
    stripped = _PRIORITY_IN_RE.sub("", reason or "").removesuffix(_HAS_PRIORITY)
    if stripped.startswith(_FILAMENT_WAIT_PREFIX) and " | " in stripped:
        return stripped.split(" | ", 1)[1]
    return stripped


def _describe_unmatched(unmatched: list[dict]) -> str:
    """The unmatched requirements as the queue row names them ("PLA #FFFFFF")."""
    return ", ".join(_describe_filament(r, "nozzle_id") for r in unmatched)


def _deficit_amounts(d: FilamentDeficit) -> str:
    """One short spool's grams: "(20 g left, needs 300 g)", or "(needs 300 g)" when the spool is unreadable."""
    if d.remaining_grams is None:
        return f"(needs {d.required_grams:.0f} g)"
    return f"({d.remaining_grams:.0f} g left, needs {d.required_grams:.0f} g)"


def _describe_deficit(
    deficits: list[FilamentDeficit],
    color_names: Mapping[int, str] | None = None,
    layout: TrayLayout | None = None,
) -> str:
    """The short spools of one printer: "PLA Red in A4 (20 g left, needs 300 g), PETG in HT-A (needs 80 g)" (#4033).

    The one wording for the queue row and the notifications, of a pinned job
    and of an "any model" job. ``color_names`` is by 3MF slot
    (``_deficit_color_names``); without a name it is the material alone. The
    slot is named the way the other alerts name it (A2, HT-A, Ext-L), from the
    printer's ``layout``, and left out when it is not known. Parsed by the
    queue page (frontend/src/utils/waitingReason.ts) - change both together.
    """
    parts = []
    for d in deficits:
        name = d.filament_type or "Filament"
        if color := _REASON_SEPARATORS_RE.sub(" ", (color_names or {}).get(d.slot_id, "")).strip():
            name += f" {color}"
        if d.ams_id is not None and d.tray_id is not None:
            name += f" in {_ams_slot_label(d.ams_id, d.tray_id, layout)}"
        parts.append(f"{name} {_deficit_amounts(d)}")
    return ", ".join(parts)


def _describe_deficit_for_notification(
    deficits: list[FilamentDeficit],
    printer_name: str | None = None,
    layout: TrayLayout | None = None,
    color_names: Mapping[int, str] | None = None,
) -> str:
    """The filament-short hold as a sentence for the notification (#3642).

    "Not enough filament on Workshop: PLA Red in A2 (12 g left, needs 40 g)",
    the spools worded as in the queue row.
    """
    on = f" on {printer_name}" if printer_name else ""
    return f"Not enough filament{on}: {_describe_deficit(deficits, color_names, layout)}"


def _override_filaments(overrides: list[dict]) -> list[NotificationFilament]:
    """A job's filament requirements (override or unmatched dicts) as notification filaments, once each (#3641).

    In slot order: the matcher walks the slots in its own order, which is no order to read them in.
    A slot with several approved colours names them all (#3721); the dot is the first one's.
    """
    found: dict[tuple, NotificationFilament] = {}

    def slot_order(o: dict) -> int:
        slot_id = o.get("slot_id")
        return slot_id if isinstance(slot_id, int) else 0

    for o in sorted(overrides, key=slot_order):
        filament = NotificationFilament(
            type=o.get("type") or None,
            color_hex=o.get("color") or None,
            color_name=(accepted_label(o) if _has_alternatives([o]) else o.get("color_name")) or None,
        )
        found.setdefault((filament.type, filament.color_hex, filament.color_name), filament)
    return list(found.values())


def _notice_filaments(by_printer: Mapping[int, list[NotificationFilament]]) -> list[NotificationFilament]:
    """The filaments of several printers' waits as one list for the notification, each named once (#3641)."""
    return list(dict.fromkeys(f for filaments in by_printer.values() for f in filaments))


def _filament_wait_suffix(item: PrintQueueItem, now: datetime, max_wait_hours: int | None) -> tuple[str, bool]:
    """``(suffix, has_priority)`` for a job skipped for filament (#3587).

    The wait runs from the later of when the job was queued and when it was
    scheduled to start: a job scheduled for next week has not been waiting
    since today. Naive datetimes are UTC, as for the scheduled-time gate.
    """
    if max_wait_hours is None:
        return "", False

    def _aware(moment: datetime) -> datetime:
        return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment

    ready_since = _aware(item.created_at) if item.created_at else now
    if item.scheduled_time:
        ready_since = max(ready_since, _aware(item.scheduled_time))
    deadline = ready_since + timedelta(hours=max_wait_hours)
    if now >= deadline:
        return _HAS_PRIORITY, True
    hours_left = max(1, math.ceil((deadline - now).total_seconds() / 3600))
    return _PRIORITY_IN.format(hours=hours_left), False


# What a queue wait asks the user for, read from its waiting reason (#3967).
# An ask is (kind, text): ``_ASK`` for a clause about a printer or the job (a
# plate to confirm, a plate changer to refill, a printer to switch on),
# ``_FILAMENT`` for one filament to load and ``_STOCK`` for one the inventory
# has none left of. Printer names, "Busy" clauses and refused uploads (told by
# their own notice) are left out, so the same thing to do reads the same from
# every job and copy, whichever printer happens to be named.
_ASK = "ask"
_FILAMENT = "filament"
_STOCK = "stock"
_NO_MATCH_WAITING_ON = f"{_NO_MATCH_PREFIX}. Waiting on "
_NEEDS = " (needs "
_GRAMS_RE = re.compile(r" \((?:-?\d+ g left, )?needs -?\d+ g\)")
_SHORT_MARK = "\x00"
_SLOT_RE = re.compile(rf" in \S+{_SHORT_MARK}$")
# "PLA (Lava Red)", as a switched-off printer's trays and the model matcher name
# a colour, against "PLA Lava Red" from a live printer's mapping: one filament.
_PAREN_COLOUR_RE = re.compile(r"^(\S+) \((?!(?:left|right) nozzle\))([^()]+)\)")
# Holds about the job itself rather than its printer (its file, its owner, the
# spools its owner may use): another job with the same words is another thing
# to do, so these are the job's own ask, as a short spool is.
_JOB_OWN_ASKS = (
    "File was sliced for ",
    "It would print from a loaded spool ",
    "This file doesn't list its filaments",
    "Print anyway leaves ",
    "Its owner no longer has access",
    "This file needs a filament ",
    "Every file for this job has been deleted",
)
# Where what was told is kept across a restart (#3967), as the stock alerts are.
_WAIT_NOTICES_SETTING_KEY = "queue_wait_notified"

_NoticeScope = tuple[str, int | tuple[str, ...]]
_NoticeKey = tuple[_NoticeScope, str, str]


def _filaments_named(body: str, printer: str | None = None) -> list[tuple[str, bool]]:
    """The filaments a "Waiting for filament" or "Waiting on" clause names, without printers.

    Reads both "X1C-2 (needs PLA (Red)); X1C-3: PLA Red in A1 (40 g left, needs
    120 g)" from the model matcher and the pinned "PLA Red in A1 (40 g left,
    needs 120 g), PLA #FFFFFF". Each comes with whether it is a spool too short
    rather than a filament missing: a name that came with grams. It is named
    without its slot, which differs between printers for the same filament.
    With *printer*, only what the model matcher says that printer needs.
    """
    names: list[tuple[str, bool]] = []
    for entry in _GRAMS_RE.sub(_SHORT_MARK, body).split("; "):
        if printer is not None and not entry.startswith((f"{printer}{_NEEDS}", f"{printer}: ")):
            continue
        start = entry.find(_NEEDS)
        if start != -1 and entry.endswith(")"):
            entry = entry[start + len(_NEEDS) : -1]
        elif _SHORT_MARK in entry:
            # "X1C-3: PLA Red in A1", the printer a short spool sits in.
            entry = entry.rpartition(": ")[2]
        for name in entry.split(", "):
            short = name.endswith(_SHORT_MARK)
            if name := _SLOT_RE.sub("", name).replace(_SHORT_MARK, "").strip():
                names.append((name, short))
    return names


def _priority_state(text: str) -> str:
    """The priority state a filament ask carries ("" while it has none to show)."""
    if text.endswith(_HAS_PRIORITY):
        return _HAS_PRIORITY
    return " · priority in" if text.endswith(" · priority in") else ""


def _one_spelling(name: str) -> str:
    """*name* as one filament ask, whichever way the reason spelled its colour (#3967)."""
    return _PAREN_COLOUR_RE.sub(lambda m: f"{m[1].upper()} {m[2]}", name, count=1)


def _asks_for(text: str, name: str, models: tuple[str, ...]) -> bool:
    """Whether a filament ask names *name*, whatever its model label, nozzle or hotend (#3967)."""
    for model in models:
        text = text.removeprefix(f"{model}: ")
    return text == name or text.startswith(f"{name} (")


def _wait_asks(
    reason: str | None, models: tuple[str, ...] = (), job: str = "", on: str | None = None
) -> set[tuple[str, str]]:
    """What *reason* asks the user for, as ``(kind, text)`` pairs (#3967).

    *models* are the job's models: a job with versions for several models
    words its reason per model ("X1C: ...; P1S: ..."), and each part's asks
    keep their model. A filament ask carries the wait's priority state, so
    gaining priority is a new ask, as the queue has always told it. A spool
    too short says nothing of which spool or how much, so it is *job*'s own
    ask (the file it prints, shared by its copies): another job short on the
    same printer may need another spool. With *on* (a printer name), only
    the filament asks the reason makes of that printer.
    """
    if not reason:
        return set()
    tag = ""
    if reason.endswith(_HAS_PRIORITY):
        reason, tag = reason[: -len(_HAS_PRIORITY)], _HAS_PRIORITY
    elif match := _PRIORITY_IN_RE.search(reason):
        reason, tag = reason[: match.start()], " · priority in"
    prefixes = [f"{model}: " for model in (*models, "unassigned") if model] if len(models) > 1 else []
    parts = [reason]
    if prefixes and reason.startswith(tuple(prefixes)):
        parts = re.split("; (?=" + "|".join(re.escape(p) for p in prefixes) + ")", reason)
    asks: set[tuple[str, str]] = set()
    for part in parts:
        label = next((p for p in prefixes if part.startswith(p)), "")
        for clause in part[len(label) :].split(" | "):
            clause = clause.strip()
            if not clause or clause.startswith("Busy:") or clause.endswith(_REFUSED_UPLOAD_TAIL):
                continue
            if clause.startswith(_FILAMENT_WAIT_PREFIX):
                names = _filaments_named(clause[len(_FILAMENT_WAIT_PREFIX) :], on)
            elif clause.startswith(_NO_MATCH_WAITING_ON):
                names = _filaments_named(clause[len(_NO_MATCH_WAITING_ON) :], on)
            elif on is not None:
                continue
            else:
                own = clause.startswith(_JOB_OWN_ASKS)
                if clause.startswith("'"):
                    # A hold for the job's file in the library trash (#3968). A
                    # staged job's wait may stand behind it (#4023): it asks
                    # for nothing until the file is back.
                    for marker in (_TRASH_HOLD_ONE, _TRASH_HOLD_MANY):
                        if (at := clause.find(marker)) != -1:
                            clause, own = clause[: at + len(marker)], True
                whose = f" [{job}]" if job and own else ""
                asks.add((_ASK, f"{label}{clause}{whose}"))
                continue
            for name, short in names:
                base = _one_spelling(name.removesuffix(_NO_STOCK_SUFFIX))
                whose = f" [{job}]" if short and job else ""
                asks.add((_FILAMENT, f"{label}{base}{whose}{tag}"))
                if name.endswith(_NO_STOCK_SUFFIX):
                    asks.add((_STOCK, f"{label}{base}"))
    return asks


def _item_models(item: PrintQueueItem) -> tuple[str, ...]:
    """The models an unpinned job may print on: its own, the added ones (#2590) and its versions' (#671)."""
    # Only when loaded: the queue pass loads them, and a lazy load would raise.
    variants = vars(item).get("variants") or ()
    return tuple(sorted({m for m in (item.target_model, *item.extra_models, *(v.target_model for v in variants)) if m}))


def _notice_scope(item: PrintQueueItem) -> _NoticeScope:
    """Whom a job's waits are told for: its printer, or the models it may take (#3967)."""
    if item.printer_id:
        return ("printer", item.printer_id)
    return ("model", _item_models(item))


def _names_printer(clause: str, name: str) -> bool:
    """Whether a waiting-reason clause lists the printer *name* ("Offline: A, B")."""
    return re.search(rf"(?:^|: |, ){re.escape(name)}(?:,|$| )", clause) is not None


def _job_identity(item: PrintQueueItem) -> str:
    """The file and plate a job prints, which its copies share (#3967).

    Another plate of the same 3MF is another job: it may need another spool.
    """
    plate = f" plate {item.plate_id}" if item.plate_id else ""
    if item.library_file_id:
        return f"file {item.library_file_id}{plate}"
    if item.archive_id:
        return f"archive {item.archive_id}{plate}"
    return f"job {item.id}"


def _asks_of(item: PrintQueueItem, reason: str | None = None) -> set[tuple[str, str]]:
    """What *reason* (by default the job's own) asks for, read for this job."""
    return _wait_asks(item.waiting_reason if reason is None else reason, _item_models(item), _job_identity(item))


class _WaitNotices:
    """The one place that decides whether a queue wait was already told (#3967).

    Several jobs and copies waiting for the same thing on the same printer (or
    for the same models) each wrote their own reason, and each sent its own
    "Queue Job Waiting" or "Filament Out of Stock". Here every ask that was told
    is kept per printer or model (the scope) and kind of ask, together with the
    pending jobs whose reason still shows it. A notice whose asks are all still
    standing is not sent again, whichever job or copy would send it.

    *Where* a notice is due stays with the code that writes the reason: this
    only answers "was it told already". An ask stops standing when no pending
    job shows it any more:

    - a job whose reason no longer names it lets go of it at the end of the
      pass, so a printer that prints in between asks for its next plate, and
      a printer going offline twice is told twice, as before;
    - a filament or out-of-stock ask is kept over a reason that names no
      filament (a busy printer hides the colour wait), as the per-job memory
      of the filament wait did before (#3587); a reason naming other
      filaments, or no reason at all, lets go of it;
    - a job matched to a printer keeps its asks while its upload runs, so a
      refused upload that hands it back does not tell them again, unless
      another job of the same printer or model shows the ask has ended;
    - a job matched to a printer lets go of what it asked of that printer, and
      a filament it waited for on that printer goes for every job;
    - a job staged for a missing filament keeps its reason until the user starts
      it, so it lets go once that filament is loaded on its printer (or, for a
      job for a model, on one of its printers), whoever prints with it;
    - a job leaving the queue lets go of everything, and a printer's job that
      leaves having started takes that printer's filament asks with it for
      every job; one deleted or cancelled before it started does not.

    Only what was sent, or shared by a job showing an ask that was sent, is
    kept. It is saved in a settings row and read back after a restart, so a
    restart neither tells it again nor takes an ask that was never sent for
    told.
    """

    def __init__(self) -> None:
        self._held: dict[int, set[_NoticeKey]] = {}
        self.loaded = False
        self.saved = ""

    @staticmethod
    def _keys(scope: _NoticeScope, asks: set[tuple[str, str]]) -> set[_NoticeKey]:
        return {(scope, kind, text) for kind, text in asks}

    def standing(self) -> set[_NoticeKey]:
        """Every ask told and still shown by a pending job."""
        return set().union(*self._held.values())

    def held_by(self, item_id: int) -> set[_NoticeKey]:
        return set(self._held.get(item_id, ()))

    def claim(
        self, item_id: int, scope: _NoticeScope, asks: set[tuple[str, str]], *, once_per_job: bool = False
    ) -> bool:
        """True when *asks* hold something not told yet, which is told now; the job holds them either way.

        With *once_per_job* (a job's filament wait, #3587), a filament ask is
        told already when the job still holds one of that scope and priority
        state, however it is worded: a switched-off printer's trays name the
        filament differently ("PETG" for "PETG #000000", no nozzle) from a
        live printer's mapping. The rewording is held as told, as its job
        showed it: another job on that printer whose own wait is worded the
        same way while the printer is off ("PLA") is then not told either.
        """
        keys = self._keys(scope, asks)
        standing = self.standing()
        new = keys - standing
        if once_per_job and new:
            told = {(key[0], _priority_state(key[2])) for key in self._held.get(item_id, set()) if key[1] == _FILAMENT}
            new = {key for key in new if key[1] != _FILAMENT or (key[0], _priority_state(key[2])) not in told}
        self._held.setdefault(item_id, set()).update(keys)
        return bool(new)

    def settle(
        self,
        shown: dict[int, tuple[_NoticeScope, set[tuple[str, str]]] | None],
        sent_to: dict[int, tuple[int, str]] | None = None,
        met: set[_NoticeKey] | None = None,
    ) -> None:
        """At the end of a pass, from the jobs the pass looked at.

        *shown* maps a job to its scope and what its reason asks for, or to
        None for a job sent out (its upload may be refused). A job not in it
        (an upload still running) or sent out keeps what it held, unless the
        jobs of its scope that were looked at show that ask ended, or it was
        about the printer the job was sent to (*sent_to*: job -> printer id
        and name): that printer took it, so what it asked for there is done.
        *met* are filament asks a job sent out had made of the printer that
        took it: that printer has the filament now, so every job lets go of
        them, and the filament running out again is new; unless a job this
        pass still shows it, waiting for it on another printer.
        """
        if met:
            met = met - {key for entry in shown.values() if entry for key in self._keys(*entry)}
            self._held = {item_id: keys - met for item_id, keys in self._held.items() if keys - met}
        for item_id, (printer_id, name) in (sent_to or {}).items():
            if item_id in self._held:
                self._held[item_id] = {
                    key
                    for key in self._held[item_id]
                    if key[1] != _ASK
                    or not (key[0] == ("printer", printer_id) or (name and _names_printer(key[2], name)))
                }
        standing = self.standing()
        seen: dict[_NoticeScope, set[_NoticeKey]] = {}
        names_filament: set[_NoticeScope] = set()
        for entry in shown.values():
            if entry is None:
                continue
            scope, asks = entry
            seen.setdefault(scope, set()).update(self._keys(scope, asks))
            if any(kind != _ASK for kind, _text in asks):
                names_filament.add(scope)
        for item_id in list(self._held):
            old = self._held[item_id]
            entry = shown.get(item_id)
            if item_id in shown and entry is not None:
                scope, asks = entry
                held = self._keys(scope, asks) & standing
                if not any(kind != _ASK for kind, _text in asks):
                    held |= {key for key in old if key[0] == scope and key[1] != _ASK}
            else:
                held = {
                    key
                    for key in old
                    if key[0] not in seen or key in seen[key[0]] or (key[1] != _ASK and key[0] not in names_filament)
                }
            if held:
                self._held[item_id] = held
            else:
                del self._held[item_id]
        # A job that had nothing yet shares an ask its reason shows and another job told.
        for item_id, entry in shown.items():
            if entry is not None and item_id not in self._held:
                scope, asks = entry
                if held := self._keys(scope, asks) & standing:
                    self._held[item_id] = held

    def release(self, keys: set[_NoticeKey]) -> None:
        """Every job lets go of *keys*: what they asked for was done, so the same ask later is new."""
        self._held = {item_id: held - keys for item_id, held in self._held.items() if held - keys}

    def forget(self, item_id: int) -> None:
        self._held.pop(item_id, None)

    def left(self, pending_ids: set[int]) -> set[int]:
        """The jobs holding something that are no longer pending."""
        return set(self._held) - pending_ids

    def prune(self, pending_ids: set[int], printed: Set[int] = frozenset()) -> None:
        """Jobs that left the queue let go of what they held.

        A filament or out-of-stock ask for a printer goes for every job when one
        of that printer's jobs that held it leaves having started (*printed*):
        printed there, its filament was there, so it running out again is new.
        A job deleted or cancelled before it started says nothing of the
        filament, so the jobs still waiting keep it. A job for a model may have
        printed on another printer than the one still waiting, so its asks stay.
        """
        gone = {
            key
            for item_id, keys in self._held.items()
            if item_id not in pending_ids and item_id in printed
            for key in keys
        }
        gone = {key for key in gone if key[1] != _ASK and key[0][0] == "printer"}
        self._held = {
            item_id: keys - gone for item_id, keys in self._held.items() if item_id in pending_ids and keys - gone
        }

    def dumps(self) -> str:
        """What is held, as JSON in a fixed order, so an unchanged state compares equal."""
        rows = [
            [item_id, [scope[0], list(scope[1]) if isinstance(scope[1], tuple) else scope[1], kind, text]]
            for item_id, keys in self._held.items()
            for scope, kind, text in keys
        ]
        rows.sort(key=json.dumps)
        return json.dumps(rows)

    def loads(self, raw: str | None, keep: bool = False) -> None:
        """Read what :meth:`dumps` wrote; anything unreadable is nothing told.

        With *keep*, what was told before the read (a pass whose read failed)
        stays as well.
        """
        held: dict[int, set[_NoticeKey]] = {}
        try:
            for item_id, (scope_kind, scope_value, kind, text) in json.loads(raw or "[]"):
                value = tuple(str(m) for m in scope_value) if isinstance(scope_value, list) else int(scope_value)
                held.setdefault(int(item_id), set()).add(((str(scope_kind), value), str(kind), str(text)))
        except (ValueError, TypeError):
            logger.warning("Ignoring unreadable %s setting", _WAIT_NOTICES_SETTING_KEY)
            held = {}
        before, self._held = self._held, held
        # What the row holds; anything kept on top of it is still to be written.
        self.saved = self.dumps()
        if keep:
            for item_id, keys in before.items():
                self._held.setdefault(item_id, set()).update(keys)


def _alt_colors_of(override: Mapping) -> dict:
    """The override's further approved colours as a requirement carries them, empty without any (#3721)."""
    return {"alt_colors": override["alt_colors"]} if override.get("alt_colors") else {}


def _forced_override_requirements(item: "PrintQueueItem | PrintQueueVariant") -> list[dict]:
    """The item's force_color_match overrides as filament requirements (#3280).

    What ``_build_override_direct_mapping`` matches when the 3MF cannot be
    read, so the checks after it judge the same list. Each keeps the colour
    name its override came with, so a held job names the colour here too (#3590).
    """
    overrides = _filament_overrides_of(item)
    return [
        {
            "slot_id": o.get("slot_id"),
            "type": o.get("type", ""),
            "color": o.get("color", ""),
            "color_name": o.get("color_name") or "",
            "tray_info_idx": o.get("tray_info_idx", ""),
            "force_color_match": True,
            **_alt_colors_of(o),
            **({"external_only": True} if _external_only(item) else {}),
        }
        for o in overrides
        if isinstance(o, dict) and o.get("force_color_match") and isinstance(o.get("slot_id"), int)
    ]


@dataclass(frozen=True)
class FilamentScopeHold:
    """``_ensure_ams_mapping``'s answer when the job's creator may not print it as it stands (#3522).

    Not a failure: like a printer its creator lost (#1727), the job is held
    pending with ``reason`` on its queue row, and starts by itself on the first
    pass after the group's rules, the loaded spools or the job allow it. Also
    the answer for a job that must print from an external spool and would not
    (#4128); ``held_by`` says which for the log.
    """

    reason: str
    held_by: str = "its creator's filament rules"


class _ForcedPicks:
    """Which tray each forced slot takes, one tray per slot.

    Shared by the check that a printer has the forced filaments and by the
    matcher, so a printer is not picked for a job it then cannot map. A slot
    takes the first free tray of its ranked list (``forced_trays``). With
    several approved colours (#3721) that could be the only tray a stricter slot
    accepts, so a slot left without one moves the others to another tray they
    accept as well, when there is one.
    """

    def __init__(self) -> None:
        self._ranked: dict[int, list[int]] = {}  # slot key -> tray ids, best first
        self._holder: dict[int, int] = {}  # tray id -> slot key

    def take(self, slot: int, tray_ids: list[int], *, may_move: bool) -> bool:
        """Give ``slot`` a tray; False when none is left for it."""
        self._ranked[slot] = tray_ids
        tray = self._free_tray(slot, set(), may_move)
        if tray is None:
            return False
        self._holder[tray] = slot
        return True

    def trays(self) -> dict[int, int]:
        """slot key -> tray id."""
        return {slot: tray for tray, slot in self._holder.items()}

    def _free_tray(self, slot: int, asked: set[int], may_move: bool) -> int | None:
        for tray in self._ranked[slot]:
            if tray not in self._holder:
                return tray
        if not may_move:
            return None
        for tray in self._ranked[slot]:
            if tray in asked:
                continue
            asked.add(tray)
            holder = self._holder[tray]
            other = self._free_tray(holder, asked, may_move)
            if other is not None:
                self._holder[other] = holder
                return tray
        return None


def _with_slots_from(mapping: list, computed: list | None, slots: set[int]) -> list | None:
    """``mapping`` with the trays ``computed`` found for ``slots``; None when it found none."""
    if not computed:
        return None
    merged = list(mapping) + [-1] * max(0, len(computed) - len(mapping))
    filled = False
    for slot_id in slots:
        tray = computed[slot_id - 1] if slot_id <= len(computed) else None
        if _is_tray_id(tray) and tray >= 0:
            merged[slot_id - 1] = tray
            filled = True
    return merged if filled else None


def _trays_for_slot(req: Mapping, trays: Iterable[dict], fts_installed: bool) -> list[dict]:
    """The ``trays`` that can feed the slot at all, whatever they hold."""
    # Nozzle-aware filtering: restrict to trays on the correct nozzle.
    # Hard filter — cross-nozzle assignment causes print failures
    # ("position of left hotend is abnormal"), so never fall back.
    # Skipped when an FTS is installed: it routes any AMS slot to either
    # extruder, so restricting to one nozzle would wrongly exclude the
    # correct spool sitting in the other nozzle's AMS (#2186).
    nozzle_id = req.get("nozzle_id")
    if nozzle_id is not None and not fts_installed:
        trays = [f for f in trays if f.get("extruder_id") == nozzle_id]

    # Rack hotend filtering (#3883): on an H3C every slot is extruder 0,
    # but each feeds its own hotend of the rack. Only a slot whose hotend
    # has the size and flow the file was sliced for is picked, with no
    # fallback: the job is held instead. See _tray_feeds_sliced_hotend
    # for what is not filtered.
    if req.get("nozzle_diameter"):
        trays = [f for f in trays if _tray_feeds_sliced_hotend(req, f)]
    return list(trays)


def _has_alternatives(entries: Iterable[Mapping]) -> bool:
    """Whether a forced slot accepts more than one colour (#3721)."""
    return any(len(accepted_colors(e)) > 1 for e in entries)


def _unresolved_required(required: list[dict], mapping: list) -> list[dict]:
    """The requirements in ``required`` that ``mapping`` gives no tray (#2799).

    Only slots the plate prints are judged: a ``-1`` anywhere else is padding
    for a filament this plate does not use. A slot past the end of the mapping
    is unresolved too.
    """
    unresolved = []
    for req in required:
        slot_id = req.get("slot_id") or 0
        if slot_id <= 0:
            continue
        tray = mapping[slot_id - 1] if slot_id <= len(mapping) else None
        if not _is_tray_id(tray) or tray < 0:
            unresolved.append(req)
    return unresolved


# Global tray ids at or above this are the external spool(s), not an AMS slot:
# 254 is the deputy feed and 255 the main one. Mirrors the sentinel documented
# on `_mapping_is_all_unresolved`.
_EXTERNAL_TRAY_ID_MIN = 254


def _consumed_mapping_entries(mapping: list | None, required: list[dict] | None) -> list | None:
    """The ``mapping`` entries for the slots this plate actually prints.

    ``required`` comes from ``extract_filament_requirements``, which drops any
    filament with ``used_g <= 0`` the slicer does not mark used — so a slot_id
    present there is one the plate consumes, and one absent from it is padding. That distinction is why this
    decision lives here and not in the MQTT command builder: a ``-1`` in the
    mapping means either "this plate does not print filament N" or "we never
    worked out which tray", and only the plate's own filament list separates
    them. The builder sees both as the same byte, which is how a plate whose one
    printed filament sat on the external spool went out as `use_ams=true` with a
    mapping of nothing but -1 and stalled at preheat until the firmware gave up
    with 07FF_8012 (#3087).

    Returns None whenever the two cannot be lined up — no mapping, no parsed
    requirements, or a requirement the mapping is too short to cover — so every
    caller falls back to existing behaviour rather than acting on a guess.
    """
    if not isinstance(mapping, list) or not mapping or not required:
        return None
    entries = []
    for filament in required:
        slot_id = filament.get("slot_id")
        if not isinstance(slot_id, int) or not 1 <= slot_id <= len(mapping):
            # The mapping and the requirements disagree about how many filaments
            # the file has. They came from different reads, so judge nothing.
            return None
        entries.append(mapping[slot_id - 1])
    return entries or None


def _mixed_project_slot_count(file_path: Path | None) -> int | None:
    """The project's slot count when the file has mixed filament slots, else None (#3901).

    Read from the file being sent before G-code injection swaps it for a copy:
    that copy is deleted right after the upload, long before the print command
    is built. Never raises; a file it cannot read counts as having no mixes,
    and the print goes out as it would have before.
    """
    if file_path is None:
        return None
    try:
        with zipfile.ZipFile(file_path) as zf:
            return project_slot_count(zf) if extract_mixed_filaments_from_3mf(zf) else None
    except Exception as e:
        logger.warning("Could not read mixed filament slots from %s: %s", file_path, e)
        return None


def _pad_ams_mapping_for_mixed_slots(ams_mapping: list | None, slot_count: int | None, item_id: int) -> list | None:
    """Give a file with mixed filament slots one mapping entry per project slot (#3901).

    Bambu Studio sends -1 for every mixed slot after the physical ones (31
    entries for a P3C print with 5 physical slots and 26 mixes, captured
    2026-12-07); the MQTT builder already turns each -1 into ``{255, 255}`` in
    ``ams_mapping2``, as Studio does. Only the command being sent is changed,
    not the queue item. ``slot_count`` is None for a file without mixes, which is
    passed through as the very same list. The mapping stops at 32 entries, unless
    a real slot comes later (#4089).
    """
    if not isinstance(ams_mapping, list) or slot_count is None:
        return ams_mapping
    padded = pad_mapping_for_mixed_slots(ams_mapping, slot_count)
    if len(padded) != len(ams_mapping):
        logger.info(
            "Queue item %s: AMS mapping resized from %d to %d entries for mixed filament slots (#3901)",
            item_id,
            len(ams_mapping),
            len(padded),
        )
    return padded


def _plate_uses_only_external(mapping: list | None, required: list[dict] | None, rack: bool = False) -> bool:
    """Whether every slot this plate prints is mapped to an external spool (#3087).

    Exact, because the plate's own filament list (``required``) tells padding
    from a slot that never resolved (see ``_consumed_mapping_entries``). The
    dispatch sends it to the command builder, and the filament-permission
    check (#3522) judges the feed by it, so both read it the same way.
    """
    consumed = _consumed_mapping_entries(mapping, required)
    return bool(consumed) and all(_is_external_tray(t, rack) for t in consumed or ())


def _is_external_tray(tray_id, rack: bool = False) -> bool:
    """True for an explicit external-spool selection (254/255, and 247-253 on a
    ``rack`` printer), not for an unresolved slot and not for an AMS tray."""
    if tray_id is None:
        return False
    try:
        value = int(tray_id)
    except (TypeError, ValueError):
        return False
    return value >= _EXTERNAL_TRAY_ID_MIN or is_external_tray(value, rack)


def _might_be_dual_nozzle(printer_model: str | None, status) -> bool:
    """Whether this printer could have two extruders, judged generously.

    On a dual-nozzle printer ``use_ams`` is nozzle routing rather than an
    AMS on/off flag — H2D Pro firmware reads it as an extruder index — which is
    why the MQTT command builder skips its own use_ams reconcile there. Anything
    that might be dual-nozzle therefore keeps whatever ``use_ams`` it arrived
    with, external spools or not.

    Deliberately over-eager: a wrong "yes" only means this printer keeps the
    behaviour it has always had, while a wrong "no" would rewrite a field that
    steers which nozzle prints. The model name is the first answer (it is what
    the command builder falls back to as well), then the same live evidence the
    dispatcher's extruder annotation uses — a second nozzle reporting a
    diameter, a populated ``ams_extruder_map``, or more than one external feed,
    since a single-nozzle printer has exactly one.
    """
    if is_dual_nozzle_model(printer_model):
        return True
    nozzles = getattr(status, "nozzles", None) or []
    if len(nozzles) > 1 and getattr(nozzles[1], "nozzle_diameter", ""):
        return True
    raw = getattr(status, "raw_data", None) or {}
    if raw.get("ams_extruder_map"):
        return True
    vt_trays = raw.get("vt_tray") or []
    # Not a nozzle-rack printer's one external input per hotend (H3C, 247-255).
    return isinstance(vt_trays, list) and len(vt_trays) > 1 and not TrayLayout.from_units(None, vt_trays).rack


def _int_or(value, default: int) -> int:
    """``int(value)``, or ``default`` when the field is missing or junk.

    AMS telemetry types its ids inconsistently — `"0"` in one firmware, `0` in
    the next — and a tray id that fails to parse must not take the whole
    derivation down with it.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# What a queue job's dispatch is worked out from, and an edit can change.
_DISPATCH_INPUTS = (
    "printer_id",
    "status",
    "ams_mapping",
    "plate_id",
    "filament_overrides",
    "skip_filament_check",
    # Decides the feed, so it is part of the filament check too (#3522).
    "use_ams",
    # Decides which spools count (#4128).
    "external_spool_only",
    "target_model",
    "extra_target_models",
    "target_location",
)


async def _edited_since_loaded(db: AsyncSession, item: PrintQueueItem) -> bool:
    """Whether ``item`` was changed or removed since ``check_queue`` loaded it.

    The pass works on the jobs as loaded at its start, and it may have waited
    since: a plug powering a printer on takes minutes. A job edited meanwhile
    (moved to another printer, given a mapping or another plate, cancelled)
    is left to the next pass, which reads it fresh: deciding from the stale
    copy would overwrite the edit, or send the job where it no longer goes.
    The query flushes the pass's own pending changes first, so those don't
    count as edits.
    """
    row = (
        await db.execute(
            select(*(getattr(PrintQueueItem, name) for name in _DISPATCH_INPUTS)).where(PrintQueueItem.id == item.id)
        )
    ).one_or_none()
    if row is not None and all(getattr(item, name) == value for name, value in zip(_DISPATCH_INPUTS, row, strict=True)):
        return False
    logger.info("Queue item %s changed during this pass; leaving it to the next", item.id)
    return True


def _global_tray_id(ams_id: int, tray_id: int, layout: TrayLayout | None = None) -> int:
    """Bambu Studio's global tray id (``utils.tray_ids``) of a slot on the printer ``layout`` describes.

    Mirrors the calculation in ``_build_loaded_filaments``, which is what
    produces the ids stored in ``PrintQueueItem.ams_mapping`` — the two must
    agree or a mapping cannot be read back against live tray telemetry.
    """
    return (layout or TrayLayout()).global_tray_id(ams_id, tray_id)


def _used_global_tray_ids(item: PrintQueueItem | None) -> set[int] | None:
    """The global tray ids ``item`` actually prints from, or None if unknown.

    ``ams_mapping`` is the array the print command carries: position = filament
    slot, value = global tray id, ``-1`` / ``None`` for a slot this plate does
    not use. None means "no usable statement" — no mapping, unparseable JSON,
    an all-unresolved mapping (the artifact ``_mapping_is_all_unresolved``
    documents), or one that resolves to no tray at all. Callers must treat None
    as "consider every loaded tray" rather than "consider none": narrowing on
    an absent mapping would silently drop requirements the print really has.
    """
    raw = getattr(item, "ams_mapping", None)
    if not raw:
        return None
    if isinstance(raw, str):
        try:
            mapping = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
    else:
        mapping = raw
    if not isinstance(mapping, list) or _mapping_is_all_unresolved(mapping):
        return None
    used = {t for t in mapping if isinstance(t, int) and not isinstance(t, bool) and t >= 0}
    return used or None


def _unloaded_rack_slots(status, item: PrintQueueItem) -> list[int]:
    """Global tray ids of the AMS 3P slots ``item`` prints from whose filament is not in a hotend (#4051).

    The P3C reads a spool's tag on its own, but feeds its filament into a
    hotend only when asked on its screen, and a print started before that
    finds no filament there. Its hotends say which slot each one holds
    (``rack_slot_in_hotend``). Other printers, the AMS 3H included, are not
    checked. Empty when the mapping is not known.
    """
    used = _used_global_tray_ids(item)
    if not used or status is None:
        return []
    return _unloaded_rack_trays(status, used)


def _unloaded_rack_trays(status, used: set[int]) -> list[int]:
    """``_unloaded_rack_slots`` for the global tray ids ``used``."""
    layout = TrayLayout.from_state(status)
    hotends = getattr(status, "nozzle_rack", None) or []
    unloaded: list[int] = []
    for tray_id in sorted(used):
        slot = layout.rack_slot(tray_id)
        if slot is None or layout.ams_type(slot[0]) != AmsType.ZMULTI_B:
            continue
        if not rack_slot_in_hotend(AmsType.ZMULTI_B, slot[0], slot[1], None, hotends):
            unloaded.append(tray_id)
    return unloaded


def _not_loaded_reason(status, tray_ids: list[int], printer_name: str) -> str:
    """The reason a job held by ``_unloaded_rack_slots`` shows: "Waiting for filament to be loaded: P3C B-1"."""
    layout = TrayLayout.from_state(status)
    slots = ", ".join(_slot_label_from_global_tray(t, layout) for t in tray_ids)
    name = printer_name.strip()
    return f"{_NOT_LOADED_PREFIX}{name} {slots}" if name else f"{_NOT_LOADED_PREFIX}{slots}"


def _mqtt_commands_rejected(status) -> bool:
    """True when the printer is currently reporting that it refused a command.

    ``HMS_MQTT_VERIFY_FAILED`` means the firmware's authorization check rejected
    a control command it could not verify. Queries still answer, so the printer
    looks connected and idle while project_file, gcode_line and
    ams_change_filament are all dropped — no amount of waiting or re-uploading
    changes that (#2732).

    Tolerates a missing status and errors without a ``full_code`` (the 8-char
    ``print_error`` path builds HMSError differently), so this is safe to call on
    every watchdog poll.
    """
    for err in getattr(status, "hms_errors", None) or []:
        if getattr(err, "full_code", "") == HMS_MQTT_VERIFY_FAILED:
            return True
    return False


def _format_fault_code(full_code: str) -> str:
    """A fault code the way the printer screen and Bambu's wiki write it.

    "05024014" (a ``print_error``) reads "0502-4014"; a 16-digit ``hms[]`` code
    reads "0300-0200-0001-8012".
    """
    return "-".join(full_code[i : i + 4] for i in range(0, len(full_code), 4))


def _fault_codes(status) -> frozenset[str]:
    """The fault codes a printer status holds."""
    return frozenset(
        err.full_code for err in getattr(status, "hms_errors", None) or [] if getattr(err, "full_code", "")
    )


def _start_failure_faults(status, pre_codes: frozenset[str] = frozenset()) -> list:
    """The faults a start-failure message quotes, at most three.

    Faults that appeared since the send are preferred over ones the printer
    already held (``pre_codes``), which can be left from an earlier job.
    Among those, faults that stopped the task (level 1) are preferred. The
    command verification fault has its own path (#2732) and is never quoted.
    """
    faults = [
        err
        for err in getattr(status, "hms_errors", None) or []
        if getattr(err, "full_code", "") and getattr(err, "full_code", "") != HMS_MQTT_VERIFY_FAILED
    ]
    faults = [err for err in faults if err.full_code not in pre_codes] or faults
    stopping = [err for err in faults if getattr(err, "severity", 0) == 1]
    return (stopping or faults)[:3]


def _start_failure_message(status, pre_codes: frozenset[str] = frozenset()) -> str:
    """The queue item's error when the printer answered the start with FAILED.

    Quotes the faults the printer reported, so the user sees the printer's own
    reason (#3886: "The slice file is incomplete ...") rather than a guess.
    """
    quoted = _start_failure_faults(status, pre_codes)
    if not quoted:
        return (
            "The printer refused to start the print and reported no error code. "
            "Check the printer's screen, then start the job again."
        )
    parts = []
    for err in quoted:
        text = f"HMS {_format_fault_code(err.full_code)}"
        description = getattr(err, "description", None)
        if description:
            text += f": {description}"
        parts.append(text)
    return (
        f"The printer refused to start the print ({'; '.join(parts)}). "
        "Sending the same file again would be refused the same way."
    )


def _drying_ams_ids(status) -> list[int]:
    """AMS unit ids currently running a drying cycle, per firmware telemetry.

    ``dry_time`` is minutes remaining, so >0 is the firmware's own statement that
    a cycle is active. Used by the dispatch watchdog to say *why* a print never
    started (#2758) — it is a diagnostic, not a gate.

    Deliberately not used to block or stop drying before dispatch. This printer
    class supports drying concurrently with an active print
    (``supports_drying_while_printing``), so drying is not incompatible with
    printing in general; what #2758 shows is one X2D refusing to *begin* a print
    while two AMS units were drying, one of them without its external PSU. Until
    it is known whether the blocker is drying itself or the power budget
    (``dry_sf_reason`` 1 / 8), acting on this would tear down drying that the
    hardware is perfectly happy to continue.
    """
    ids: list[int] = []
    for unit in (getattr(status, "raw_data", None) or {}).get("ams") or []:
        if not isinstance(unit, dict):
            continue
        try:
            if int(unit.get("dry_time") or 0) > 0:
                ids.append(int(unit.get("id", 0)))
        except (TypeError, ValueError):
            continue
    return ids


def _parse_diameter(raw) -> float | None:
    """``"0.4"`` → ``0.4``; anything unparseable or non-positive → None."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _nozzle_info_by_id(status) -> dict[int, dict]:
    """Index ``PrinterState.nozzle_rack`` by nozzle id.

    The field name is historical: on the H2 series ``nozzle_info`` carries an
    entry for *every* nozzle the printer knows about — the L/R hotends under
    ids 0/1 and, on a rack model, the dock positions under ids 16-21. Only the
    latter are the rack proper; :func:`_rack_nozzle_diameters` and
    :func:`_installed_nozzle_diameters` each take the half they need.
    """
    by_id: dict[int, dict] = {}
    for entry in getattr(status, "nozzle_rack", None) or []:
        if not isinstance(entry, dict):
            continue
        try:
            by_id[int(entry.get("id"))] = entry
        except (TypeError, ValueError):
            continue
    return by_id


# What the firmware puts in a nozzle's serial number when it has none to report:
# an empty carriage or dock, and also a nozzle without a chip. The H2C's fixed
# left hotend (id 1) has no chip and reads "N/A" with max_temp 0 whatever is
# fitted (#3803), so this alone never means "empty" there.
_EMPTY_NOZZLE_SERIAL = "N/A"

# On a rack machine, the hotend on the tool-changer carriage: the only one that
# can hand its nozzle back to the rack and stand empty. Physical id 0 on the
# H2C; the fixed hotend is id 1 (bambu_mqtt._FIXED_NOZZLE_ID).
_RACK_HOTEND_ID = 0


def _nozzle_is_mounted(entry: dict | None) -> bool:
    """Whether the rack carriage's ``nozzle_info`` entry describes a nozzle that is there.

    Only asked about the tool-changer carriage of a rack machine (see
    :func:`_installed_nozzle_diameters`): a hotend entry is reported whether or
    not a nozzle is mounted, and a carriage that has parked its nozzle in the
    rack may keep the *last* nozzle's diameter, so the diameter alone is not a
    presence signal (#2885). It is not asked about the H2C's fixed hotend: that
    one has no chip and reads ``serial_number "N/A"`` with ``max_temp 0`` with
    a nozzle fitted, which #2885 first misread as an empty carriage (#3803).

    Emptiness has to be stated, not merely unstated. The serial must be the
    firmware's explicit ``"N/A"`` marker *and* the temperature rating must be
    absent — an empty serial only means the printer didn't say, and a firmware
    that reports neither field normalises to exactly that. Treating "didn't
    say" as "empty" would silently switch the #1899 guard off on any such
    machine, so everything we cannot positively call empty counts as mounted.
    """
    if entry is None:
        return True
    serial = str(entry.get("serial_number") or "").strip().upper()
    if serial != _EMPTY_NOZZLE_SERIAL:
        return True
    try:
        max_temp = float(entry.get("max_temp") or 0)
    except (TypeError, ValueError):
        return True
    return max_temp > 0


def _installed_nozzle_diameters(status) -> list[float]:
    """Parse the mounted nozzle diameters from a PrinterState (#1899).

    Returns the diameters the printer actually reports (e.g. [0.4] single-nozzle,
    [0.4, 0.6] dual-nozzle), skipping the empty-string defaults that populate a
    NozzleInfo before MQTT fills it in. An empty list means "the printer hasn't
    told us its nozzle hardware" — callers must treat that as unknown, not as a
    mismatch, so we never block a print on missing data.

    On a rack machine, the carriage hotend is skipped when its ``nozzle_info``
    entry says nothing is mounted, even though ``nozzles`` still carries a
    diameter for it: that value may be stale, and counting it would let a slice
    match a nozzle the machine does not have (#2885). Every other hotend counts
    whenever it reports a diameter: the H2C's fixed hotend and all hotends of a
    machine without a rack can't park their nozzle, and a nozzle without a chip
    reads like an empty one there (#3803).
    """
    info = _nozzle_info_by_id(status)
    has_rack = any(nozzle_id in _RACK_NOZZLE_IDS for nozzle_id in info)
    diameters: list[float] = []
    for index, nozzle in enumerate(getattr(status, "nozzles", None) or []):
        raw = getattr(nozzle, "nozzle_diameter", "") or ""
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        if has_rack and index == _RACK_HOTEND_ID and not _nozzle_is_mounted(info.get(index)):
            continue
        diameters.append(value)
    return diameters


def _rack_nozzle_diameters(status) -> list[float]:
    """Diameters sitting in the tool-changer rack, nearest dock first (#2885).

    Keyed off the nozzle ids themselves rather than the printer model: only a
    rack machine ever reports ids 16 and up (16-21 on an H2C, 16-24 on an H3C),
    so there is no model registry to keep in sync. An empty dock is simply absent from the payload — measured on an
    H2C whose R2 (id 17) was empty and unlisted while R1/R3/R4/R5/R6 were all
    present — so appearing here already means "a nozzle is in that dock".

    ``stat`` is deliberately not interpreted: its values aren't known, and
    reading it wrongly could hide a nozzle the printer would happily fetch.
    """
    diameters: list[float] = []
    for nozzle_id, entry in sorted(_nozzle_info_by_id(status).items()):
        if nozzle_id not in _RACK_NOZZLE_IDS:
            continue
        # PrinterState spells it "diameter"; the REST schema renames it to
        # "nozzle_diameter". Accept either so a caller holding the serialised
        # shape gets the same answer.
        value = _parse_diameter(entry.get("diameter") or entry.get("nozzle_diameter"))
        if value is not None:
            diameters.append(value)
    return diameters


def _format_diameters(diameters: list[float]) -> str:
    """``[0.4, 0.4, 0.6]`` → ``"0.4mm / 0.6mm"``, in first-seen order.

    Deduplicated because a loaded rack holds several nozzles of the same size,
    and "0.4mm / 0.4mm / 0.4mm / 0.6mm / 0.2mm" tells the reader nothing the
    short form doesn't. Matching still runs over the full list.
    """
    return " / ".join(f"{d:g}mm" for d in dict.fromkeys(diameters))


def _nozzle_mismatch_message(
    sliced_nozzle: float | None,
    installed: list[float],
    rack: list[float] | None = None,
) -> str | None:
    """Return an actionable error message when the sliced nozzle can't be
    printed on any nozzle the machine can reach, else None (#1899).

    Fail-safe: returns None whenever we lack the data to judge — no sliced
    diameter, or the printer reported no nozzles — so a print is only ever
    blocked on a POSITIVE mismatch. On dual-nozzle printers a match against
    EITHER installed nozzle passes (a 0.6 slice is fine if one hotend is 0.6).
    The 0.05 tolerance absorbs float noise while staying well inside the 0.2
    gap between adjacent nozzle sizes (0.2/0.4/0.6/0.8).

    *rack* holds the diameters parked in a tool-changer dock (H2C). Those count
    as reachable: the printer fetches one as part of starting the print, so a
    slice that matches a docked nozzle is not a mismatch. Without this the
    guard blocked every job whose nozzle happened not to be on a hotend at
    dispatch time — on a rack loaded with 0.2/0.4/0.6 that meant only the
    diameter already mounted could ever print, and the user had to fetch the
    nozzle by hand on the printer's own UI first (#2885).
    """
    reachable = [*installed, *(rack or [])]
    if not sliced_nozzle or not reachable:
        return None
    if any(abs(d - sliced_nozzle) < 0.05 for d in reachable):
        return None
    where = f"{_format_diameters(installed)} installed" if installed else "no nozzle mounted"
    if rack:
        where += f" and {_format_diameters(rack)} in the nozzle rack"
    return (
        f"File sliced for a {sliced_nozzle:g}mm nozzle, but the printer has "
        f"{where}. Re-slice for an available nozzle, or fit the matching "
        f"nozzle before printing."
    )


# The side each MQTT extruder id is on, on every Bambu dual-nozzle printer.
_EXTRUDER_SIDE = {0: "right", 1: "left"}


def _extruder_nozzle_misses(status, extruder_nozzles: dict[int, float] | None) -> list[tuple[int, float, float]]:
    """``(MQTT extruder id, size sliced for, size fitted)`` per extruder whose
    fitted nozzle is not the size the file prints with there (#3814).

    #1899 passes a dual-nozzle printer when either nozzle is the file's size,
    so an H2D with 0.2 on the left and 0.4 on the right took a 0.4 file that
    prints on the left. Only a POSITIVE mismatch counts: an extruder the
    printer reports no size for, an unknown file, and a nozzle-rack machine
    (H2C, which fetches the nozzle a part needs) give none.
    """
    if status is None or not extruder_nozzles:
        return []
    if any(nozzle_id in _RACK_NOZZLE_IDS for nozzle_id in _nozzle_info_by_id(status)):
        return []
    nozzles = getattr(status, "nozzles", None) or []
    misses: list[tuple[int, float, float]] = []
    for extruder_id, needed in sorted(extruder_nozzles.items(), reverse=True):
        if not 0 <= extruder_id < len(nozzles):
            continue
        try:
            fitted = float(getattr(nozzles[extruder_id], "nozzle_diameter", "") or 0)
        except (TypeError, ValueError):
            continue
        if fitted > 0 and abs(fitted - needed) >= 0.05:
            misses.append((extruder_id, needed, fitted))
    return misses


def _side(extruder_id: int) -> str:
    return _EXTRUDER_SIDE.get(extruder_id, f"extruder {extruder_id}")


def _extruder_mismatch_message(status, extruder_nozzles: dict[int, float] | None) -> str | None:
    """The start guard's message for ``_extruder_nozzle_misses``, else None."""
    misses = _extruder_nozzle_misses(status, extruder_nozzles)
    if not misses:
        return None
    sliced = ", ".join(f"the {_side(e)} nozzle for {needed:g}mm" for e, needed, _ in misses)
    fitted = ", ".join(f"{have:g}mm on the {_side(e)}" for e, _, have in misses)
    return (
        f"File sliced to print with {sliced}, but the printer has {fitted}. "
        f"Re-slice it for the side that has the nozzle, or fit the matching nozzle before printing."
    )


# A flow code (``normalise_flow``) as the slicer and the printer name it.
_FLOW_NAMES = {
    "HS": "Standard",
    "HH": "High Flow",
    "HB": "E3D High Flow",
    "HU": "TPU High Flow",
    "HT": "TPU 2.85 mm",
}

# The rack carriage's MQTT extruder id on a nozzle-rack printer (H2C, H3C).
_RACK_CARRIAGE_ID = 0


def _extruder_flow_misses(
    status,
    extruder_flows: dict[int, str] | None,
    sliced_nozzle: float | None = None,
    extruder_nozzles: dict[int, float] | None = None,
) -> list[tuple[int, str, tuple[str, ...], bool]]:
    """``(MQTT extruder id, flow sliced for, flows fitted, from the rack)`` per
    extruder whose nozzle is not the flow the file prints with there (#4152).

    The diameter check passed a 0.4 High Flow file onto a 0.4 Standard
    nozzle, and the printer then warned that the nozzle does not match the
    file (HMS 0500-803C). Flows are compared as the codes the printer reports
    (``HH01`` is High Flow). Only a POSITIVE mismatch counts: a file flow with
    no known code (``Hybrid``), a nozzle that reports a material instead of a
    flow (X1, P1) or nothing, and an extruder the printer does not report give
    none.

    On a nozzle-rack printer the carriage prints with whichever rack nozzle a
    part needs, so it fits when any nozzle it can reach of the file's size has
    the flow, or doesn't say.
    """
    if status is None or not extruder_flows:
        return []
    info = _nozzle_info_by_id(status)
    has_rack = any(nozzle_id in _RACK_NOZZLE_IDS for nozzle_id in info)
    nozzles = getattr(status, "nozzles", None) or []
    misses: list[tuple[int, str, tuple[str, ...], bool]] = []
    for extruder_id, name in sorted(extruder_flows.items(), reverse=True):
        wanted = volume_type_flow(name)
        if wanted is None:
            continue
        if has_rack and extruder_id == _RACK_CARRIAGE_ID:
            size = (extruder_nozzles or {}).get(extruder_id) or sliced_nozzle
            reachable = [
                entry
                for nozzle_id, entry in info.items()
                if nozzle_id in _RACK_NOZZLE_IDS or (nozzle_id == _RACK_CARRIAGE_ID and _nozzle_is_mounted(entry))
            ]
            flows = set()
            for entry in reachable:
                diameter = _parse_diameter(entry.get("diameter") or entry.get("nozzle_diameter"))
                if size and diameter is not None and abs(diameter - size) >= 0.05:
                    continue
                flows.add(normalise_flow(entry.get("type") or entry.get("nozzle_type")))
            if not flows or None in flows or wanted in flows:
                continue
            misses.append((extruder_id, wanted, tuple(sorted(flows)), True))
            continue
        if not 0 <= extruder_id < len(nozzles):
            continue
        fitted = normalise_flow(getattr(nozzles[extruder_id], "nozzle_type", None))
        if fitted is not None and fitted != wanted:
            misses.append((extruder_id, wanted, (fitted,), False))
    return misses


def _flow_name(code: str) -> str:
    return _FLOW_NAMES.get(code, code)


def _flow_mismatch_message(
    status,
    extruder_flows: dict[int, str] | None,
    sliced_nozzle: float | None = None,
    extruder_nozzles: dict[int, float] | None = None,
) -> str | None:
    """The start guard's message for ``_extruder_flow_misses``, else None."""
    misses = _extruder_flow_misses(status, extruder_flows, sliced_nozzle, extruder_nozzles)
    if not misses:
        return None
    two = reports_two_nozzles(status)

    def where(extruder_id: int) -> str:
        return f" on the {_side(extruder_id)}" if two else ""

    def size(extruder_id: int) -> str:
        value = (extruder_nozzles or {}).get(extruder_id) or sliced_nozzle
        return f"{value:g}mm " if value else ""

    sliced = ", ".join(f"a {size(e)}{_flow_name(wanted)} nozzle{where(e)}" for e, wanted, _, _ in misses)
    fitted = ", ".join(
        f"only {' / '.join(_flow_name(f) for f in have)} nozzles of that size in the nozzle rack"
        if rack
        else f"a {_flow_name(have[0])} nozzle{where(e)}"
        for e, _, have, rack in misses
    )
    return (
        f"File sliced for {sliced}, but the printer has {fitted}. "
        f"Re-slice it for the fitted nozzle, or fit the matching nozzle before printing."
    )


def describe_extruder_flows(
    extruder_flows: dict[int, str], extruder_nozzles: dict[int, float], sliced_nozzle: float | None
) -> str:
    """``{0: "High Flow"}`` -> ``"0.4mm High Flow"``.

    Per side, left first, when ``extruder_nozzles`` names the sides the file
    prints from: ``"left 0.4mm High Flow"``.
    """
    names = sorted(extruder_flows.items(), reverse=True)
    if extruder_nozzles:
        return ", ".join(
            f"{_side(e)} {f'{extruder_nozzles[e]:g}mm ' if e in extruder_nozzles else ''}{name}" for e, name in names
        )
    size = f"{sliced_nozzle:g}mm " if sliced_nozzle else ""
    return ", ".join(f"{size}{name}" for name in dict.fromkeys(name for _, name in names))


def describe_extruder_nozzles(extruder_nozzles: dict[int, float]) -> str:
    """``{1: 0.4}`` -> ``"left 0.4mm"``, left first."""
    return ", ".join(f"{_side(e)} {d:g}mm" for e, d in sorted(extruder_nozzles.items(), reverse=True))


def _wrong_nozzle_label(
    printer_name: str,
    status,
    sliced_nozzle: float | None,
    extruder_nozzles: dict[int, float] | None = None,
    extruder_flows: dict[int, str] | None = None,
) -> str | None:
    """Label of a printer that cannot print a *sliced_nozzle* file, else None (#3536).

    Used by the "Any <model>" pick, which before #3536 ignored the nozzle and
    handed a 0.6 file to a 0.4 printer that then failed in ``_start_print``.
    None means "fits or unknown" (no status, no sliced diameter, no reported
    nozzles), so a printer is only ever skipped on a POSITIVE mismatch. The
    decision stays in ``_nozzle_mismatch_message`` (same tolerance, same rack
    rule as the start guard); this only formats the name for the wait reason.
    ``extruder_nozzles`` adds the start guard's per-side check (#3814), and
    ``extruder_flows`` its flow check (#4152).
    """
    if status is None:
        return None
    installed = _installed_nozzle_diameters(status)
    rack = _rack_nozzle_diameters(status)
    if _nozzle_mismatch_message(sliced_nozzle, installed, rack) is None:
        misses = _extruder_nozzle_misses(status, extruder_nozzles)
        if misses:
            return f"{printer_name} ({', '.join(f'{_side(e)} {have:g}mm' for e, _, have in misses)})"
        flow_misses = _extruder_flow_misses(status, extruder_flows, sliced_nozzle, extruder_nozzles)
        if not flow_misses:
            return None
        two = reports_two_nozzles(status)
        fitted = ", ".join(
            f"{f'{_side(e)} ' if two and not rack else ''}{' / '.join(_flow_name(f) for f in have)}"
            for e, _, have, rack in flow_misses
        )
        return f"{printer_name} ({fitted})"
    where = _format_diameters(installed) if installed else "no nozzle mounted"
    if rack:
        where += f", rack {_format_diameters(rack)}"
    return f"{printer_name} ({where})"


def _todo_for_types(
    types: list[str], force_overrides: list[dict] | None, external_only: bool = False
) -> list[TodoFilament]:
    """Structured form of a missing-type list (#3615).

    The colour is the one the waiting text shows: only a force-colour override
    names it, matched by the upper-case type, the last one winning.
    """
    by_type = {(o.get("type") or "").upper(): o for o in force_overrides or []}
    where = {"external_only": True} if external_only else {}
    return [todo_filament_from_requirement({**by_type.get(t.upper(), {}), "type": t, **where}) for t in types]


def _describe_filament(entry: dict, nozzle_key: str) -> str:
    """One-line "PETG #000000 (left nozzle)" for an error message (#2771), or
    "PETG Black (left nozzle)" when the entry names its colour.

    Shared by the required and loaded sides, which name their extruder
    differently: a 3MF requirement carries ``nozzle_id``, a loaded tray carries
    ``extruder_id``. Both are MQTT extruder ids — 0 is the right/main nozzle,
    1 the left/deputy — and both are absent on single-nozzle printers, where
    naming a nozzle would be noise.
    """
    parts = [(entry.get("type") or "filament").upper()]
    # The name the user picked the colour by, when the entry has one: "Lava
    # Red" says which spool to load, "#ED2F2E" does not (#3590).
    # A forced slot names every colour it accepts (#3721).
    color = accepted_label(entry)
    if color:
        parts.append(color)
    nozzle = entry.get(nozzle_key)
    if nozzle == 0:
        parts.append("(right nozzle)")
    elif nozzle == 1:
        parts.append("(left nozzle)")
    # The rack hotend an H3C / P3C file was sliced for (#3883): the spool has to
    # go in a slot whose hotend is that one, so the text names it.
    hotend = _describe_hotend(entry)
    if hotend:
        parts.append(f"({hotend})")
    # Loading it into the AMS would not help this job (#4128).
    where = ON_EXTERNAL_SPOOL if entry.get("external_only") is True else ""
    return " ".join(parts) + where


def _describe_hotend(entry: dict) -> str:
    """The rack hotend a requirement was sliced for (#3883): ``"0.6mm High Flow hotend"``, else ""."""
    try:
        diameter = float(str(entry.get("nozzle_diameter") or "").strip())
    except ValueError:
        return ""
    if diameter <= 0:
        return ""
    flow = str(entry.get("volume_type") or "").strip()
    return f"{diameter:g}mm {flow} hotend" if flow else f"{diameter:g}mm hotend"


def _describe_rack_hotend(hotend: RackHotend | None) -> str:
    """The rack hotend a tray feeds, as reported, for a log line: ``"a 0.4mm HS hotend"``."""
    if hotend is None:
        return "an unreported hotend"
    return f"a {hotend.diameter:g}mm {hotend.flow} hotend" if hotend.flow else f"a {hotend.diameter:g}mm hotend"


def _tray_feeds_sliced_hotend(req: dict, tray: dict) -> bool:
    """Whether a loaded tray feeds a rack hotend of the size and flow a requirement was sliced for (#3883).

    On an H3C or P3C each slot feeds its own hotend, and the printer prints a
    filament from the hotend of the slot it is mapped to, whichever rack
    position the file placed it on (#3895). So any slot whose hotend fits will
    do. Unknown on either side is not filtered: a file naming no hotend, a tray
    off the rack, a hotend the printer has not reported.
    """
    if not req.get("nozzle_diameter"):
        return True
    return rack_hotend_fits(tray.get("rack_hotend"), req.get("nozzle_diameter"), req.get("volume_type"))


def _unmatched_filament_message(required: list[dict], loaded: list[dict]) -> str:
    """Explain that nothing loaded matches what the file needs (#2771).

    Only ever built for a printer with no AMS, where the loaded list is short
    enough to quote in full and there is no "load another spool and hit Resume"
    recovery — the external spool holder is all there is, so the user needs to
    be told which filament to put on it.
    """
    want = ", ".join(_describe_filament(r, "nozzle_id") for r in required)
    have = ", ".join(_describe_filament(f, "extruder_id") for f in loaded)
    return (
        f"No filament loaded on this printer matches the file. It needs {want}; "
        f"the printer has {have} and no AMS. Load the required filament on the "
        f"external spool holder, or send this job to a printer that has it."
    )


async def _queued_plate_bed_temperature(item: PrintQueueItem, archive: PrintArchive | None) -> int:
    """Bed temperature for the plate a queued job prints, 0 when unknown.

    The archive stores the highest bed temperature of any filament in the
    project, while the job may print another plate than the one archived: a
    PLA plate of a project that also holds PETG is heated for PLA. Read from
    the archive's file for the job's own plate, falling back to the stored
    value when the file can't be read.
    """
    stored = int(archive.bed_temperature) if archive and archive.bed_temperature else 0
    if archive is None or not archive.file_path:
        return stored
    temperature = await asyncio.to_thread(plate_bed_temperature, settings.base_dir / archive.file_path, item.plate_id)
    return temperature or stored


def _effective_plate_id(explicit_plate_id: int | None, file_path: Path) -> int:
    """The plate to dispatch, resolved once in ``_start_print`` and reused at
    every call site below it: G-code injection, usage registration, rack-plan
    lookup, slot-extruder lookup, the external-spool check, and the actual
    print command.

    A positive explicit ``plate_id`` on the queue item always wins. A
    non-positive one is treated as "not set" and resolved from the archive,
    the way the rest of the queue code already reads it (``if item.plate_id:``
    in ``api/routes/print_queue.py``): the schemas put no lower bound on the
    field, and passing a 0 straight through would build a print command for
    ``Metadata/plate_0.gcode``, which is the same wedge this function exists
    to prevent. The ``item.plate_id or 1`` this replaced mapped 0 to 1.

    Falling back to a bare ``1`` instead of reading the archive assumes a
    single-plate file's one G-code is numbered 1, which only holds for a
    plate exported on its own: one cut out of a larger project keeps its
    ORIGINAL plate number, so a printer asked to print "plate 1" of a file
    whose only G-code is ``plate_2.gcode`` accepts the command, can't find
    the file, throws an HMS error, and sits wedged in IDLE until
    power-cycled (#2947).

    The call sites agreed on a fallback only by accident before this:
    with G-code injection on, ``inject_gcode_into_3mf`` already falls back to
    the archive's own default plate internally whenever the plate id it's
    handed isn't in the file, so it could silently inject into a different
    plate than the one the print command itself asked for.

    Falls back to 1 when the archive can't be read, holds no G-code member at
    all, or its default member doesn't follow the ``plate_N`` naming
    convention (a slicer that doesn't use it has no number to dispatch).

    An explicit plate the archive doesn't hold is logged and then sent
    anyway. It wedges the printer exactly like #2947 did, but redirecting it
    to a plate that is in the file would print a model nobody asked for,
    which is the worse of the two.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()
    except (OSError, zipfile.BadZipFile) as exc:
        logger.warning(
            "Dispatch plate: cannot read %s (%s), so the archive's own plate numbering "
            "is unavailable; dispatching plate %s",
            file_path,
            exc,
            explicit_plate_id if explicit_plate_id is not None and explicit_plate_id > 0 else 1,
        )
        names = None

    if explicit_plate_id is not None and explicit_plate_id > 0:
        if (
            names is not None
            and default_plate_number(names) is not None
            and select_plate_gcode_name(names, explicit_plate_id) is None
        ):
            logger.warning(
                "Dispatch plate: %s was queued for plate %s but holds no G-code for it "
                "(it has %s). Sending plate %s as asked; expect the printer to reject the "
                "file, since printing a different plate would print the wrong model (#2947)",
                file_path,
                explicit_plate_id,
                ", ".join(sorted(n for n in names if n.endswith(".gcode"))),
                explicit_plate_id,
            )
        return explicit_plate_id

    resolved = default_plate_number(names) if names is not None else None
    return resolved if resolved is not None else 1


def _wear_order(printer: Printer) -> tuple[float, int]:
    """Sort key for printers a model job could run on: fewest print hours, then id (#3480).

    The same hours as maintenance's ``get_printer_total_hours``: the runtime
    counter plus the baseline offset a user set for a second-hand or reset
    machine.
    """
    hours = (printer.runtime_seconds or 0) / 3600.0 + (printer.print_hours_offset or 0.0)
    return hours, printer.id


def _hours_of(printer: Printer) -> float:
    return (printer.runtime_seconds or 0) / 3600.0 + (printer.print_hours_offset or 0.0)


def _order_printers(
    printers: list[Printer], order: str, last_finished: dict[int, datetime] | None = None
) -> list[Printer]:
    """Sort the printers an "Any model" job could take into the order they are picked (#2915).

    Whatever the strategy, ties fall back to the printer id, so the outcome is
    reproducible.

    * ``fewest_hours`` (the default, #3480): the least worn machine first.
    * ``most_hours``: the most worn first, to use up the machines already near
      replacement.
    * ``least_recently_used``: the printer that finished a print longest ago;
      one that never has goes first.
    * ``priority``: the printers' own ``dispatch_priority``, lowest first; one
      without goes last.
    """
    if order == "most_hours":
        return sorted(printers, key=lambda p: (-_hours_of(p), p.id))
    if order == "least_recently_used":
        finished = last_finished or {}
        never = datetime.min
        return sorted(printers, key=lambda p: (finished.get(p.id, never), p.id))
    if order == "priority":
        return sorted(
            printers,
            key=lambda p: (
                p.dispatch_priority is None,
                p.dispatch_priority if p.dispatch_priority is not None else 0,
                p.id,
            ),
        )
    return sorted(printers, key=_wear_order)


def finish_needs_plate_confirmation(
    override: bool | None, require_plate_clear: bool, *, job_clears_plate: bool = False
) -> bool:
    """Whether a printer waits for someone to confirm its plate after a print.

    ``override`` is the printer's own setting (#2860): True and False decide on
    their own, None follows the app setting. Without ``job_clears_plate`` this
    is ``plate_clear.applies``. A job that clears its own plate needs no
    confirmation where the app setting would otherwise ask for it (#3576).
    """
    if override is not None:
        return override
    return require_plate_clear and not job_clears_plate


async def load_plate_clear_policy(db: AsyncSession, printer_id: int) -> tuple[bool | None, bool]:
    """The printer's own plate-clear setting and the app setting, read now."""
    from backend.app.api.routes.settings import get_setting, setting_is_true

    return plate_clear.override(printer_id), setting_is_true(await get_setting(db, "require_plate_clear"))


class PrintScheduler:
    """Background scheduler that processes the print queue."""

    # The material table's built-in rows (the ``drying_presets`` setting until
    # the user edits it). Lives with the shared drying plan now (#3892).
    DEFAULT_DRYING_PRESETS: dict[str, dict[str, int]] = DEFAULT_MATERIAL_TABLE

    def __init__(self):
        self._running = False
        self._check_interval = 30  # seconds
        # After a pass that actually dispatched something, loop again almost
        # immediately instead of sleeping the full interval (#2555). A dispatch
        # changes printer state — a batch launch fans out over several passes as
        # printers free up, a wedged head-of-line job reverts to pending, an
        # upload slot opens — and the next batch of ready work should not have to
        # wait 30 s behind an idle sleep. When a pass dispatches nothing (all
        # pending items are behind printers that are genuinely busy printing),
        # there is nothing to react to, so we fall back to the normal interval;
        # that also means this can never tight-loop, since fast ticks only
        # continue while dispatches keep happening and the queue is draining.
        self._fast_check_interval = 3  # seconds
        self._power_on_wait_time = 180  # seconds to wait for printer after power on (3 min)
        self._power_on_check_interval = 10  # seconds between connection checks
        # After a power-on the AMS sends its slots some seconds after the
        # connect (#4079); the filament match waits for them, this long at most.
        self._power_on_ams_wait = 60  # seconds
        # A printer that reports no AMS unit by then has none to wait for.
        self._power_on_no_ams_wait = 15  # seconds
        # Printers whose class-target power-on failed, mapped to the monotonic
        # time their cool-off expires (#2786).
        #
        # Without this, one printer with an unreachable plug starves every
        # sibling of its model forever: the wake step walks candidates in id
        # order, spends the pass's single attempt on the same broken printer
        # every time, and the healthy one two slots down is never reached. It
        # also costs a full ``_power_on_wait_time`` out of every 30 s pass,
        # which delays the whole queue, not just this job.
        #
        # Entries expire on read rather than being cleared on success: a printer
        # inside its cool-off is skipped before the power-on is reached, so a
        # live entry can never be overwritten by a success anyway. A printer
        # that comes back by any other route stops being a wake candidate the
        # moment it connects.
        self._wake_failures: dict[int, float] = {}
        # What each held job waits for in filament, as structured records the
        # "To do" list reads (#3615). Rebuilt every pass in ``_pass_holds`` and
        # swapped in when the pass ends; None outside a pass.
        self._filament_holds: dict[int, list[FilamentHold]] = {}
        self._pass_holds: dict[int, list[FilamentHold]] | None = None
        # Models whose printers a waiting "any model" job is held from by their
        # failed last print (#3965), for the queue's Resume banner. Swapped the
        # same way.
        self._gate_models: dict[int, list[str]] = {}
        self._pass_gate_models: dict[int, list[str]] | None = None
        # Printers a pinned job could not switch on this pass, swapped the same way.
        self._power_failed_pinned: set[int] = set()
        self._pass_power_failed: set[int] | None = None
        # The unmatched filaments ``_unmatched_on`` found, by (item, printer), for the matcher (#3615).
        self._unmatched_todo_memo: dict[tuple, list[TodoFilament]] = {}
        # The short spools ``_filament_short_on`` found this pass, same key, for the matcher's reason (#4033).
        self._short_deficit_memo: dict[tuple, list[FilamentDeficit]] = {}
        # The catalogue's name for a job's slot this pass, the same on every printer (#4033).
        self._catalog_name_memo: dict[tuple, str | None] = {}
        # The same requirements as found, the data behind a notification's filaments (#3641).
        self._unmatched_req_memo: dict[tuple, list[dict]] = {}
        # Rebuilds of a staged job's hold already tried, so one that found
        # nothing is not repeated every pass (#3615). Keyed by what the answer
        # depends on; keys of jobs the pass did not ask about are dropped.
        self._rebuild_tried: set[tuple] = set()
        self._rebuild_seen: set[tuple] = set()
        # What each staged job's filament hold was read from (#3968): the job,
        # its printer's trays and the spools assigned there. A carried hold
        # whose inputs changed is read again rather than carried.
        self._hold_states: dict[int, tuple] = {}
        # The filaments a staged job needs that a printer has loaded, with the
        # trays and job columns they were read from (#3967), by job and by
        # printer, file and plate.
        self._staged_loaded: dict[int, dict[tuple, tuple[tuple, frozenset[str]]]] = {}
        self._wake_failure_cooloff = 600  # seconds
        # Printers whose last upload never reached them, mapped to the monotonic
        # time they may be dispatched to again (#3210). Same expire-on-read shape
        # as `_wake_failures`. Without it, a printer that cannot take files is
        # idle on every pass, so it is picked on every pass.
        self._upload_backoff: dict[int, float] = {}
        # Refused uploads in a row per printer, which sets the next backoff
        # window. Cleared by a successful upload to that printer.
        self._upload_refusals: dict[int, int] = {}
        # Why each printer in `_upload_backoff` refused its last upload, for
        # the reason its jobs show. Cleared with `_upload_refusals`.
        self._upload_refusal_kind: dict[int, FtpFailureKind] = {}
        # The "job waiting" text last sent for each printer's current run of
        # refusals. A refusal notifies only when its text differs, so a run
        # notifies once, and again only if it turns into something the user
        # has to fix. Cleared with `_upload_refusals`.
        self._upload_refusal_notified: dict[int, str] = {}
        # Track which printers are currently auto-drying (printer_id -> start timestamp)
        self._drying_in_progress: dict[int, float] = {}
        # Per-AMS memory of the auto-drying cycles WE armed, keyed by
        # (printer_id, ams_id) (#2770). Entries only exist between arming a
        # cycle and the humidity finally coming down, so the normal steady
        # state is an empty dict. Fields:
        #   running      — a cycle we armed is (or should be) on the firmware
        #   ended_at     — monotonic when we observed that cycle end
        #   unproductive — consecutive armed cycles that ended with the reading
        #                  still above the threshold
        #   suspended    — we have stopped arming this unit and said so
        self._auto_dry_units: dict[tuple[int, int], dict[str, object]] = {}
        # Sustained-humidity streaks for the ambient-drying wait (#2518). Keyed
        # like _auto_dry_units but deliberately a SEPARATE dict: membership in
        # _auto_dry_units means "Bambuddy armed a cycle on this unit", and the
        # print-takes-priority stop, the manual-cycle adoption guard, and the
        # arming setdefault all act on that meaning -- a unit that is merely
        # waiting out its streak must not become stoppable or judgeable.
        #   since -- monotonic stamp when the current continuous above-threshold
        #            streak began
        #   last  -- monotonic stamp of the last pass that observed the streak
        self._auto_dry_above: dict[tuple[int, int], dict[str, float]] = {}
        # Slots already notified as low on filament:
        # {(printer_id, ams_id, tray_id, spool_id)}.
        # Cleared when the slot goes back above its threshold rather than on a
        # timer, mirroring _notified_hms_errors — a spool hovering at the
        # boundary must not produce an alert on every pass, and a slot that has
        # been refilled has to be able to alert again. See #2913.
        #
        # The spool id is part of the key because the slot alone cannot clear
        # itself. Pull a low spool and put a different part-used one in the same
        # slot: the key survives the pass where the slot resolves to nothing --
        # deliberately, so a brief Spoolman outage does not re-alert everything
        # when it returns -- and the replacement never goes above the threshold,
        # so it can never re-arm. Keyed with the spool, the new spool is simply a
        # different key and the stale one is inert.
        self._notified_filament_low: set[tuple[int, int, int, int]] = set()
        # The same, for the MQTT relay's filament/low event: its own record, so
        # one channel having been told never silences the other.
        self._relayed_filament_low: set[tuple[int, int, int, int]] = set()
        # Both records are stored (#3877): a restart used to send every alert
        # that was still true again. Loaded once, before the first check.
        self._filament_low_loaded = False
        # Earliest monotonic time the next low-filament check may run (#2913).
        self._filament_low_next_check: float = 0.0
        # SKU key -> (condition, events told) for a SKU that is alerting (#2955): the
        # condition is "reorder" or "break", the events are those that had a
        # subscriber when it was sent. Absent means not alerting. Cleared when the
        # condition clears, so it can alert again, and when nobody wants either
        # event. Mirrored to one settings row (_STOCK_ALERTS_SETTING_KEY), because the
        # first check runs as soon as Bambuddy starts and a restart would otherwise
        # re-send one message per SKU that is still low.
        self._notified_stock_alerts: dict[stock_forecast.SkuKey, tuple[str, frozenset[str]]] = {}
        # The JSON last read from or written to that row; None until it has been read.
        self._stock_alerts_persisted: str | None = None
        # Earliest monotonic time the next stock forecast check may run (#2955).
        self._stock_forecast_next_check: float = 0.0
        # Printers with a "running" scheduled drying row (#2638). Rebuilt from the
        # DB on every _check_scheduled_dryings call so route-side cancels show up.
        # Auto-drying's stop-all branches must not stop or untrack these printers;
        # both features share _drying_in_progress.
        self._scheduled_drying_printer_ids: set[int] = set()
        # Monotonic stamp of the last scheduled-drying prune. None = never, so
        # the first pass after a restart reaps anything left behind.
        self._last_scheduled_drying_prune: float | None = None
        # Defensive in-memory dispatch hold (#1157): a printer that just received
        # a project_file command must not get a second dispatch until either it
        # transitions out of pre_state OR the hard timeout expires. The H2D Pro
        # can take 80–210 s to flip FINISH→PREPARE after project_file, and
        # during that window the DB busy_printers seed is empirically unreliable
        # (multi-plate batches double-/triple-dispatched onto the same printer
        # 30 s apart). Keyed by printer_id; cleared by the watchdog on success
        # or revert.
        # printer_id -> (monotonic_started_at, pre_state, pre_subtask_id)
        self._dispatch_holds: dict[int, tuple[float, str, str | None]] = {}
        # Minimum cooldown between dispatches to the same printer (covers the
        # H2D's project_file digestion window).
        self._dispatch_min_cooldown = 60.0
        # Hard timeout — drop the hold even if we never observed a transition,
        # so a lost MQTT session can't lock a printer out of the queue forever.
        # Matches the watchdog timeout (90 s) plus a safety margin so the
        # watchdog runs first on the unhappy path.
        self._dispatch_max_hold = 180.0
        # Refillable upload pool (#2602). Items whose FTP upload was launched by
        # an earlier pass and is still running. `_start_print` flips the row
        # pending -> printing only *after* the upload completes, so until then
        # the row stays `pending`: each tick, check_queue excludes these
        # item_ids from re-selection and their printers from new dispatch /
        # auto-drying, and launches only `limit - len(_inflight)` new uploads so
        # freed slots refill on the next fast tick. check_queue is the sole,
        # sequential caller and the prune done-callbacks run in the same
        # event-loop thread, so this dict needs no lock.
        # item_id -> (task, printer_id)
        self._inflight: dict[int, tuple[asyncio.Task, int | None]] = {}
        # Pre-dispatch reads of AMS spools loaded during a print (#3131),
        # printer_id -> task while one runs; the printer is busy meanwhile.
        # Same threading as `_inflight`.
        self._rfid_reads: dict[int, asyncio.Task] = {}
        # The slots each printer has been asked to read and that are still
        # unread, so a slot that does not read is not tried before every pass.
        # A slot is forgotten once it reads or empties, and a printer's slots
        # once it prints again: spools loaded during that print are new.
        self._rfid_tried: dict[int, set[tuple[int, int]]] = {}
        # Set when a read ends, so the loop runs the next pass straight away
        # instead of sleeping out its interval.
        self._wake = asyncio.Event()
        # The archive each dispatch in flight prints into, held in
        # services/archive_work so a merge leaves it alone until the dispatch
        # ends: item_id -> archive_id. Same threading as above.
        self._held_archives: dict[int, int] = {}
        # The archive a library dispatch created for its print, until the
        # print command is away. Still here when `_dispatch_one` ends means
        # nothing was sent, and the archive is removed again (#4110):
        # item_id -> archive_id. Same threading as above.
        self._unsent_new_archives: dict[int, int] = {}
        # Expected prints registered by `_start_print` that have not yet had a
        # print command sent. Populated at registration, dropped once
        # `start_print()` succeeds, and rolled back by `_dispatch_one` on every
        # other exit. Same threading argument as `_inflight` above: one
        # sequential caller, callbacks on the same loop, so no lock.
        # item_id -> (printer_id, remote_filename, archive_id)
        self._unconfirmed_expected_print: dict[int, tuple[int, str, int]] = {}
        # Budget reservations created for a dispatch whose print command has
        # not been confirmed yet. `_dispatch_one` releases these on every
        # unsuccessful exit; a successful start removes the item id and leaves
        # the reservation for finance_billing to consume with the archive.
        self._unconfirmed_budget_reservations: set[int] = set()
        # The print user `_start_print` handed to printer_manager for an item
        # whose print command has not been sent yet (item_id -> printer_id).
        # `_dispatch_one` takes it back on every unsuccessful exit, like the
        # expected print above: it marks the printer's next print as Bambuddy's.
        self._unconfirmed_print_user: dict[int, int] = {}
        # Prints whose command went out but which the printer has not been
        # seen starting yet: item_id -> (printer_id, remote_filename, archive_id),
        # the file and archive None for a library print. The watchdog drops the
        # entry once the print runs, and withdraws what it stands for when the
        # print never starts (see `_forget_unstarted_print`).
        self._sent_unstarted_print: dict[int, tuple[int, str | None, int | None]] = {}
        # Chamber temperature history for smart soak-time reduction.
        # printer_id -> deque of (monotonic_timestamp, celsius) sampled each scheduler tick.
        # Entries older than _chamber_history_ttl are pruned on write.
        self._chamber_history: dict[int, deque[tuple[float, float]]] = {}
        self._chamber_history_ttl = _CHAMBER_HISTORY_TTL_SECONDS
        # Per-printer keep-warm state (see `_KeepWarmEntry` at module top).
        # Populated on engagement in `_apply_keep_warm`, cleared by
        # `_sweep_keep_warm` when the printer leaves the candidate set (or
        # when a gate setting toggles off mid-hold — the release publishes
        # bed → 0 first).
        self._keep_warm: dict[int, _KeepWarmEntry] = {}
        # Printers with a plate changer capacity set (#3575), and the ones among
        # them that have no plate left: printer id -> name. Refreshed once per
        # queue check; both stay empty while no printer has a capacity.
        self._plate_changer_ids: set[int] = set()
        self._plate_changer_empty: dict[int, str] = {}
        # Connected printers that say their card slot is empty (#3993): printer
        # id -> name. Nothing can be uploaded to them, so they get no jobs.
        # Refreshed once per queue check.
        self._no_sd_card: dict[int, str] = {}
        # Preheat rollback registry: printer_id -> subset of
        # {"bed", "chamber", "airduct"} listing which preheat commands
        # actually fired for the in-flight dispatch. `_dispatch_one` unwinds
        # every entry still present at exit unless the print successfully
        # started, so a failed upload / cancel / exception never leaves the
        # printer heating for a job that isn't happening.
        self._preheat_pin: dict[int, set[str]] = {}
        # Bed target (°C) that the pinned "bed" entry above actually set, so the
        # rollback can tell its own target from one someone else has since
        # chosen — the same guard `_release_keep_warm` applies to a keep-warm
        # hold. Written wherever `"bed"` joins the pin, evicted alongside it.
        self._preheat_pin_bed: dict[int, int] = {}
        # Item ids whose in-flight dispatch has been cancelled or deleted while
        # its preheat was still holding at temperature. Set by
        # `notify_dispatch_cancelled` from the queue routes, consumed by
        # `_preheat_sleep`, and cleared when the dispatch exits.
        self._cancelled_dispatches: set[int] = set()
        # Item ids whose preheat the user cut short with Start now (#3839).
        # Like the cancel set: consumed by `_preheat_sleep`, cleared when the
        # stage ends. `_preheating` holds the items in the stage right now.
        self._skip_preheat: set[int] = set()
        self._preheating: set[int] = set()
        # Item id -> the preheat note (JSON) its dispatch writes with the move
        # to printing; dropped when the dispatch ends without one (#3839).
        self._preheat_notes: dict[int, str] = {}
        # printer_id -> monotonic time it was first seen terminal while one of
        # its queue rows was still 'printing'. Reset by any non-terminal
        # observation, so it measures an unbroken run rather than a total.
        # In-memory on purpose: a restart re-arms the grace period, which only
        # delays a recovery that is already the exceptional path (#2829).
        self._terminal_since: dict[int, float] = {}
        # Per-pass memo for `_get_filament_requirements` (#2799 review). Two
        # gates parse the same 3MF per dispatch attempt, and a one-file fan-out
        # across idle printers repeats that for every one of them in a single
        # pass. Cleared at the top of each pass so a re-sliced file is never
        # served from a previous tick.
        self._filament_req_memo: dict[tuple, list[dict] | None] = {}
        # Per-pass memo for `_unmatched_on` (#3280): choosing a printer asks the
        # matcher about every idle candidate, and a pass can ask again for the
        # same job and printer (another variant, a previous-print retry, the
        # low-filament move). Cleared with the requirement memo.
        self._unmatched_memo: dict[tuple, list[str]] = {}
        # Per-pass memo for `_creator_filament_scope` (#3522): choosing a
        # printer for an "any model" job asks the matcher about every idle
        # candidate, and each asks for the creator's filament scope. Cleared
        # with the requirement memo, so a rule changed between passes applies
        # on the next one.
        self._filament_scope_memo: dict[int, FilamentScope] = {}
        # Inventory stock for this pass (#3590), read lazily by `_stock_entries`;
        # a one-tuple so "not read yet" and "unknown" (None) differ.
        self._stock_memo: tuple[list[StockEntry] | None] | None = None
        # Install-wide opt-in (#3590): when False the whole inventory hint
        # (stock read, suffix, out-of-stock event) is skipped. Set per pass.
        self._inventory_hints: bool = False
        # When each "any model" job held for low filament last looked for
        # another printer (#3137), by queue item id.
        self._short_hold_checked_at: dict[int, float] = {}
        # What the queue's waiting notifications have told, per printer or
        # model and kind of ask (#3967). See `_WaitNotices`.
        self._wait_notices = _WaitNotices()

    async def run(self):
        """Main loop - check queue every interval."""
        self._running = True
        logger.info("Print scheduler started")

        await self._clear_stale_dispatch_claims(at_startup=True)

        while self._running:
            dispatched = False
            try:
                self._sample_chamber_temps()
                # No-op while any upload is in flight; on a quiet tick it releases
                # a claim whose best-effort clear failed (e.g. the database was
                # briefly unreachable), instead of leaving the row wedged until
                # the next restart.
                await self._clear_stale_dispatch_claims()
                await self._close_stranded_printing_items()
                dispatched = await self.check_queue()
            except Exception as e:
                logger.error("Scheduler error: %s", e)

            # Re-check quickly after a productive pass so a draining batch does
            # not stall behind the idle interval; otherwise sleep normally (#2555).
            await self._sleep_or_wake(self._fast_check_interval if dispatched else self._check_interval)

    async def _close_stranded_printing_items(self) -> None:
        """Close a ``printing`` row the completion event never closed (#2829).

        ``on_print_complete`` refuses to close a row when the completion's
        subtask name disagrees with the file the row was dispatched with, so a
        completion meant for something else (the printer's own
        ``auto_pa_line_calib_mode`` run, say) cannot end someone's job early.
        The refusal has no way back, though: nothing else ever closes the row,
        and ``check_queue`` treats every ``printing`` row as a busy printer, so
        one bad comparison wedges that printer's queue until a human presses
        cancel. That is what #2829's reporters hit, and the guard's own
        docstring already called stranding the worse of the two failures.

        This is the way back. When a row has been ``printing`` while its
        printer sat in a terminal state for the whole grace period, the print
        is over however the event was read, and the row is closed with the
        status the printer's own state implies.

        Deliberately conservative:

        * Only a connected printer counts. A disconnected one has a stale
          ``state`` and proves nothing.
        * The clock is reset by any non-terminal observation, so this cannot
          fire on a printer that is merely between stages.
        * The grace period is far longer than the gap between a printer
          finishing and its completion arriving, so the normal path always
          wins the race and this only ever sees genuine strandings.

        What it does *not* do is replay the completion's side effects --
        notifications, billing, auto-off. It restores the queue, which is the
        harm being undone; the archive was updated by the normal path
        regardless, since only the queue block refuses. A recovery that
        silently re-fired notifications minutes late would be its own bug.
        """
        try:
            async with async_session() as db:
                result = await db.execute(
                    select(PrintQueueItem)
                    .where(PrintQueueItem.status == "printing")
                    .where(PrintQueueItem.printer_id.is_not(None))
                )
                items = list(result.scalars().all())
                if not items:
                    self._terminal_since.clear()
                    return

                now = time.monotonic()
                seen_printers: set[int] = set()
                closed = False
                for item in items:
                    printer_id = item.printer_id
                    if printer_id is None:  # excluded by the query; narrows the type
                        continue
                    seen_printers.add(printer_id)
                    state = printer_manager.get_status(printer_id)
                    status = _terminal_queue_status(state)
                    if status is None:
                        self._terminal_since.pop(printer_id, None)
                        continue
                    since = self._terminal_since.setdefault(printer_id, now)
                    if now - since < _STRANDED_PRINTING_GRACE_SECONDS:
                        continue

                    item.status = status
                    item.completed_at = datetime.now(timezone.utc)
                    closed = True
                    # The clock belonged to this item. The next job can be sent
                    # while the printer still shows this FINISH, and must start
                    # its own grace period rather than inherit this one (#4109).
                    self._terminal_since.pop(printer_id, None)
                    # The printer is idle: nothing it prints next is this item's.
                    self._forget_unstarted_print(item.id, unless_printing=True)
                    logger.warning(
                        "Queue item %s was still 'printing' after printer %s reported %s for %.0fs — "
                        "closing it as %s. Its completion event was never matched to it, which blocks "
                        "every later job for this printer (#2829).",
                        item.id,
                        printer_id,
                        getattr(state, "state", None),
                        now - since,
                        status,
                    )
                if closed:
                    await db.commit()
                    from backend.app.services.print_batch import refresh_batches_after

                    await refresh_batches_after([item.id for item in items if item.status != "printing"])
                for printer_id in list(self._terminal_since):
                    if printer_id not in seen_printers:
                        del self._terminal_since[printer_id]
        except Exception as e:
            # Best-effort, same as the claim sweep beside it: a recovery path
            # that can itself break the scheduler loop is worse than the strand.
            logger.error("Stranded-item sweep failed: %s", e)

    async def _clear_stale_dispatch_claims(self, *, at_startup: bool = False) -> None:
        """Clear dispatch claims with no live dispatch coroutine behind them (#2615).

        A claim is only ever held by a live dispatch coroutine, so when this
        process has nothing in ``_inflight`` every ``dispatching_at`` in the table
        is stale. At startup that is trivially true — no coroutine survives a
        restart. It is equally true on any later tick where no upload is running,
        which is what makes this safe to repeat rather than only run once.

        Repeating it matters because ``_clear_dispatch_claim`` is best-effort: if
        the database is briefly unreachable at exactly the moment dispatch ends,
        the claim survives and the row is wedged out of the selection query. That
        used to last until the next restart (#2702 follow-up, seen when
        PostgreSQL refused a connection mid-dispatch).

        ``_inflight`` is populated when the task is spawned, before the coroutine
        claims its row, and pruned by a done-callback that cannot run before the
        coroutine's own ``finally`` — so "claim present, nothing in flight" has no
        race window and needs no age threshold. A size-derived upload deadline
        (``max(600s, size/25KB/s)``) has no safe fixed bound anyway.
        """
        if self._inflight:
            return
        try:
            async with async_session() as db:
                res = await db.execute(
                    update(PrintQueueItem).where(PrintQueueItem.dispatching_at.is_not(None)).values(dispatching_at=None)
                )
                await db.commit()
                if res.rowcount:
                    logger.info(
                        "Cleared %d orphaned dispatch claim(s)%s (#2615)",
                        res.rowcount,
                        " at startup" if at_startup else "",
                    )
        except Exception as exc:
            logger.error("Failed to clear orphaned dispatch claims: %s", exc)

    def stop(self):
        """Stop the scheduler."""
        self._running = False
        logger.info("Print scheduler stopped")

    def forget_printer(self, printer_id: int) -> None:
        """Drop what is kept for a deleted printer, so the next printer given its
        id (SQLite reuses it) starts clean: refused uploads and failed power-ons
        would keep it out of dispatch for up to an hour.

        A dispatch already in flight keeps its own state (_inflight, the preheat
        pins, unconfirmed prints): it unwinds that when it ends.
        """
        for keyed in (
            self._upload_backoff,
            self._upload_refusals,
            self._upload_refusal_kind,
            self._upload_refusal_notified,
            self._wake_failures,
            self._drying_in_progress,
            self._dispatch_holds,
            self._chamber_history,
            self._keep_warm,
            self._terminal_since,
        ):
            keyed.pop(printer_id, None)
        for keyed in (self._auto_dry_units, self._auto_dry_above):
            for key in [key for key in keyed if key[0] == printer_id]:
                del keyed[key]
        for item_id in [i for i, sent in self._sent_unstarted_print.items() if sent[0] == printer_id]:
            del self._sent_unstarted_print[item_id]

    def printer_reconnected(self, printer_id: int, ip_address: str | None) -> None:
        """Let a printer that has just reconnected take an upload on the next pass (#3563).

        A printer whose file service stopped answering is often fixed by a
        restart, but its upload backoff ran on for up to an hour, and nothing
        but the timer ended it. A reconnect ends the window and starts the
        refusal count again: a restarted printer often refuses the first file
        while its storage mounts (553), and counting on from before the restart
        gave that the full hour (#3790). The notified text stays, so a printer
        that still refuses sends no second "job waiting"; a successful upload
        resets it as before.

        The FTP client's handshake cool-off for the printer goes too. It dates
        from before the reconnect, and inside it the first retry would fail
        without reaching the printer and count as another refusal.
        """
        if self._upload_backoff.pop(printer_id, None) is not None:
            logger.info("Printer %s reconnected; retrying uploads to it without waiting for the backoff", printer_id)
        self._upload_refusals.pop(printer_id, None)
        if ip_address:
            BambuFTPClient.clear_handshake_cooloff(ip_address)

    def filament_holds_snapshot(self) -> dict[int, list[FilamentHold]]:
        """Copy of the filament holds recorded by the last queue pass (#3615)."""
        return {item_id: list(holds) for item_id, holds in self._filament_holds.items()}

    def power_on_failed_printers(self) -> set[int]:
        """Printers a power-on failed on: pinned jobs this pass, model wakes while cooling off (#2786, #3615).

        Not one that has connected since: the cool-off keeps its entry until
        it runs out, but a connected printer is no longer waiting to be
        switched on.
        """
        failed = self._power_failed_pinned | {
            pid for pid in list(self._wake_failures) if self._wake_recently_failed(pid)
        }
        return {pid for pid in failed if not printer_manager.is_connected(pid)}

    def _record_hold(
        self, item_id: int, printer_id: int | None, target_model: str | None, filaments: list[TodoFilament]
    ) -> None:
        """Note what a held job waits for, next to the waiting text (#3615)."""
        if self._pass_holds is None or not filaments:
            return
        self._pass_holds.setdefault(item_id, []).append(
            FilamentHold(item_id, printer_id, target_model, tuple(filaments))
        )

    def _record_model_holds(
        self, item_id: int, model_holds: Mapping[int, tuple[str | None, list[TodoFilament]]]
    ) -> None:
        """Note a model job's filament waits, one per printer that lacks something (#3615)."""
        for printer_id, (target_model, filaments) in model_holds.items():
            self._record_hold(item_id, printer_id, target_model, filaments)

    def _tray_state(self, printer_id: int) -> tuple | None:
        """The filaments a printer reports, with the rack hotend each tray feeds; None while it reports none."""
        status = printer_manager.get_status(printer_id)
        loaded = self._build_loaded_filaments(status) if status is not None else []
        if not loaded:
            return None
        return tuple(
            sorted(
                (
                    f["global_tray_id"],
                    f["type"],
                    f["color"],
                    f.get("tray_info_idx"),
                    f.get("extruder_id"),
                    # The rack hotend the tray feeds (#3883): a hotend
                    # swapped since the hold was written reads it again.
                    f.get("rack_hotend"),
                )
                for f in loaded
            )
        )

    async def _hold_state(self, db: AsyncSession, item: PrintQueueItem) -> tuple:
        """What a staged job's filament hold depends on (#3968).

        The job's printer, model, filament overrides and whether only an
        external spool counts (#4128), the filaments its printer reports with
        the rack hotend each tray feeds (not their
        remaining amount, which moves while the printer prints something
        else) and the spools assigned there with
        their weights. A Spoolman spool counts by its id only: its weight
        would take a call to Spoolman on every pass. The trays are None while
        the printer reports none (switched off, not connected yet).
        """
        from backend.app.models.spool import Spool

        trays: tuple | None = None
        internal: tuple = ()
        spoolman: tuple = ()
        if (printer_id := item.printer_id) is not None:
            trays = self._tray_state(printer_id)
            internal = tuple(
                sorted(
                    tuple(row)
                    for row in await db.execute(
                        select(
                            SpoolAssignment.ams_id,
                            SpoolAssignment.tray_id,
                            Spool.id,
                            Spool.label_weight,
                            Spool.weight_used,
                        )
                        .join(Spool, Spool.id == SpoolAssignment.spool_id)
                        .where(SpoolAssignment.printer_id == printer_id)
                    )
                )
            )
            spoolman = tuple(
                sorted(
                    tuple(row)
                    for row in await db.execute(
                        select(
                            SpoolmanSlotAssignment.ams_id,
                            SpoolmanSlotAssignment.tray_id,
                            SpoolmanSlotAssignment.spoolman_spool_id,
                        ).where(SpoolmanSlotAssignment.printer_id == printer_id)
                    )
                )
            )
        return (
            item.printer_id,
            item.target_model,
            item.filament_overrides,
            trays,
            internal,
            spoolman,
            _external_only(item),
        )

    async def _note_hold_state(self, db: AsyncSession, item: PrintQueueItem) -> None:
        """Remember what a hold just written was read from, to carry it while that stays (#3968)."""
        try:
            self._hold_states[item.id] = await self._hold_state(db, item)
        except Exception as e:
            # Without it the next pass reads the hold again: the safe side.
            self._hold_states.pop(item.id, None)
            logger.debug("Queue item %s: hold state not read: %s", item.id, e)

    def _carry_filament_hold(self, item: PrintQueueItem, state: tuple | None = None) -> bool:
        """Keep a staged job's earlier hold: it never reaches the writers again (#3615).

        Re-keyed to where the job is now (its printer, or its model's group),
        one record for the filaments of all the earlier ones. False when there
        was nothing to carry, or when ``state`` is not what the hold was read
        from (#3968): a filament loaded, a spool assigned, the job edited or
        moved. The caller then reads it again.
        """
        if self._pass_holds is None or not (previous := self._filament_holds.get(item.id)):
            return False
        if state is not None:
            stored = self._hold_states.get(item.id)
            if state[3] is None:
                # No trays reported (a switched-off printer): nothing to read
                # the hold against, so the trays are left out of the comparison.
                if stored is None or _without_trays(stored) != _without_trays(state):
                    return False
            elif stored != state:
                return False
        filaments: list[TodoFilament] = []
        seen: set[tuple] = set()
        for hold in previous:
            for f in hold.filaments:
                # Not ``f not in filaments``: equality ignores a short spool's
                # tray, so a second short tray of the same filament was dropped.
                if (identity := filament_identity(f)) not in seen:
                    seen.add(identity)
                    filaments.append(f)
        self._pass_holds[item.id] = [FilamentHold(item.id, item.printer_id, item.target_model, tuple(filaments))]
        return True

    async def _rebuild_filament_hold(
        self, db: AsyncSession, item: PrintQueueItem, printer_name: str = "", state: tuple | None = None
    ) -> None:
        """Structured filaments for a staged job that has none, e.g. after a restart (#3615).

        Read from the same sources as the writers and leaves the waiting text
        alone. Tried once per state of the job: a rebuild that found nothing is
        not repeated while its inputs stay the same. A pinned job's printer
        must have reported its trays first; until then nothing is remembered.

        Also run when what a carried hold was read from changed (#3968):
        ``state`` is that, and part of the key, so a change is read again even
        after a rebuild that found nothing.

        Known limit (#3615): a rebuilt hold for a released model job lists all
        of the plate's filaments, as no printer is there to narrow it.
        """
        key = (
            item.id,
            item.waiting_reason,
            item.filament_short,
            item.filament_overrides,
            item.printer_id,
            state,
        )
        self._rebuild_seen.add(key)
        if key in self._rebuild_tried:
            return
        try:
            filaments: list[TodoFilament] = []
            if item.filament_short:
                deficit = await compute_deficit_for_queue_item(db, item)
                if deficit:
                    filaments = await self._deficit_todo_filaments(db, item, deficit)
            if not filaments and _is_unmatched_hold_reason(item.waiting_reason, printer_name):
                if item.printer_id:
                    status = printer_manager.get_status(item.printer_id)
                    if status is None or not self._trays_judgeable(status, item):
                        # No trays reported: the printer is switched off or
                        # has not sent its AMS yet (a client and its status
                        # exist from connect on). Nothing to map against, and
                        # not remembered as tried; asked again every pass
                        # until the trays are there.
                        return
                    mapping = await self._compute_ams_mapping_for_printer(db, item.printer_id, item)
                    unmatched = await self._unmatched_requirements(db, item, item.printer_id, mapping)
                else:
                    # A released model job: no printer to ask, so what the plate asks for.
                    unmatched = await self._get_filament_requirements(db, item) or []
                    if unmatched:
                        self._apply_filament_overrides(item, unmatched)
                    else:
                        unmatched = _forced_override_requirements(item)
                filaments = [
                    replace(todo_filament_from_requirement(r), no_stock=await self._forced_and_out_of_stock(db, r))
                    for r in unmatched
                ]
            self._record_hold(item.id, item.printer_id, item.target_model, filaments)
            if state is not None:
                self._hold_states[item.id] = state
        except Exception as e:
            logger.debug("Queue item %s: filament hold not rebuilt: %s", item.id, e)
        self._rebuild_tried.add(key)

    async def check_queue(self) -> bool:
        """Run one queue pass and keep the "To do" records of it (#3615)."""
        holds: dict[int, list[FilamentHold]] = {}
        power_failed: set[int] = set()
        gate_models: dict[int, list[str]] = {}
        self._pass_holds = holds
        self._pass_power_failed = power_failed
        self._pass_gate_models = gate_models
        self._rebuild_seen = set()
        failed = False
        try:
            return await self._check_queue_pass()
        except BaseException:
            failed = True
            raise
        finally:
            self._pass_holds = None
            self._pass_power_failed = None
            self._pass_gate_models = None
            if failed:
                # A pass that stopped early did not look at every job: keep what
                # was known about the rest.
                holds = {**self._filament_holds, **holds}
                power_failed |= self._power_failed_pinned
                gate_models = {**self._gate_models, **gate_models}
            self._gate_models = gate_models
            self._filament_holds = holds
            self._power_failed_pinned = power_failed
            if not failed:
                self._rebuild_tried &= self._rebuild_seen
                # Only a job with a hold has one to carry.
                self._hold_states = {k: v for k, v in self._hold_states.items() if k in holds}

    async def _check_queue_pass(self) -> bool:
        """Check for prints ready to start.

        Returns True if this pass dispatched at least one item, so the caller
        can loop again quickly instead of sleeping the full interval (#2555).
        """
        # Scoped to one pass: a file re-sliced between ticks must be re-read.
        self._filament_req_memo.clear()
        self._unmatched_memo.clear()
        self._unmatched_todo_memo.clear()
        self._short_deficit_memo.clear()
        self._catalog_name_memo.clear()
        self._unmatched_req_memo.clear()
        self._filament_scope_memo.clear()
        self._stock_memo = None
        async with async_session() as db:
            # Check if shortest-job-first scheduling is enabled
            sjf_enabled = await self._get_bool_setting(db, "queue_shortest_first")
            # "Loaded filament first" (#3587): a job whose filament is not loaded
            # is skipped, not held, until its maximum wait is up. Off = as before.
            filament_first = await self._get_bool_setting(db, "queue_loaded_filament_first")
            max_wait_hours = (
                await self._get_optional_int_setting(
                    db,
                    "queue_max_wait_hours",
                    QUEUE_MAX_WAIT_HOURS_DEFAULT,
                    min_value=QUEUE_MAX_WAIT_HOURS_MIN,
                    max_value=QUEUE_MAX_WAIT_HOURS_MAX,
                )
                if filament_first
                else None
            )
            # Read once per pass; the inventory hints are off unless enabled (#3590).
            self._inventory_hints = await self._get_bool_setting(db, "filament_override_inventory")

            # Get all pending items in the one order the queue page shows them
            # in (#3200). The first eligible item takes a printer, so this order
            # decides who wins a printer that a pinned job and an "Any <model>"
            # job both want. It used to start with ``printer_id``, which made the
            # lane outrank the position: SQLite sorts NULL first, so model-based
            # jobs always won; PostgreSQL sorts it last, so pinned jobs did.
            # Neither is what the user dragged into place.
            if sjf_enabled:
                # SJF: items already jumped get top priority (starvation guard),
                # then sort by print_time ascending. Items with no print time go
                # last, and position breaks ties.
                result = await db.execute(
                    select(PrintQueueItem)
                    .where(PrintQueueItem.status == "pending")
                    # Never re-select a row a dispatch worker has already claimed
                    # (#2615) — belt-and-suspenders with the _inflight exclusion
                    # below, and the guard that lets an orphaned claim be ignored
                    # until startup reconciliation clears it.
                    .where(PrintQueueItem.dispatching_at.is_(None))
                    # archive/library_file are read by the cross-model gate
                    # (#2578); eager-load once per pass instead of a lazy-load
                    # (which would raise in async) per item.
                    .options(
                        selectinload(PrintQueueItem.archive),
                        selectinload(PrintQueueItem.library_file),
                        # Cross-model candidates (#671), plus each candidate's file
                        # for the same cross-model gate. Lazy-loading either would
                        # raise in async.
                        selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
                    )
                    .order_by(
                        PrintQueueItem.been_jumped.desc(),
                        # A waiting job with alternatives by its shortest version.
                        _sjf_print_time_sql().asc().nullslast(),
                        PrintQueueItem.position,
                        PrintQueueItem.id,
                    )
                )
            else:
                result = await db.execute(
                    select(PrintQueueItem)
                    .where(PrintQueueItem.status == "pending")
                    # Skip rows already claimed by a dispatch worker (#2615).
                    .where(PrintQueueItem.dispatching_at.is_(None))
                    .options(
                        selectinload(PrintQueueItem.archive),
                        selectinload(PrintQueueItem.library_file),
                        # Cross-model candidates (#671), plus each candidate's file
                        # for the same cross-model gate. Lazy-loading either would
                        # raise in async.
                        selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
                    )
                    .order_by(PrintQueueItem.position, PrintQueueItem.id)
                )
            items = list(result.scalars().all())

            # Drop rows whose upload is still in flight from an earlier pass
            # (#2602). They stay `pending` until the upload finishes, so without
            # this a fast tick would re-select and re-dispatch the same row.
            # Belt-and-suspenders with the printer exclusion below.
            if self._inflight:
                inflight_ids = set(self._inflight)
                items = [it for it in items if it.id not in inflight_ids]

            # Read plate-clear setting once per queue check. Default MUST be
            # False to match the schema (SettingsSchema.require_plate_clear
            # defaults False) and the frontend (toggle + card badge both treat a
            # missing value as off). When no settings row exists, a True default
            # here re-enabled the plate-clear gate the UI showed as disabled,
            # blocking dispatch to FINISH-state printers forever with no UI path
            # to clear it (#1865).
            require_plate_clear = await self._get_bool_setting(db, "require_plate_clear", default=False)
            # Off by default: a printer waiting for its plate is not switched on
            # for a job it cannot start yet (#3345).
            wake_awaiting_plate = await self._get_bool_setting(db, "queue_wake_awaiting_plate_clear", default=False)

            # Dispatch and track scheduled drying runs (#2638)
            await self._check_scheduled_dryings(db)

            if not items:
                # No dispatchable pending items — still check auto-drying on idle
                # printers, but keep any printer with an upload still in flight
                # from an earlier pass out of it (#2602): its print is imminent,
                # so it must not be auto-dried in the gap before the row flips to
                # printing. Report the pass as productive while uploads run so the
                # loop stays on the fast interval.
                #
                # Also release any keep-warm holds that got orphaned by the queue
                # emptying — the normal sweep in `_apply_keep_warm` is skipped by
                # this early return, so call it directly with an empty candidate
                # set. Without this, a printer whose queued item was cancelled or
                # deleted would keep its bed at target until the max-duration
                # timeout expired.
                self._sweep_keep_warm(active_candidates=set(), dispatched=set())
                # No job to read for, but a print seen now still resets what was
                # tried (#3131).
                await self._start_rfid_reads(db, [], set(), require_plate_clear)
                inflight_printers = {pid for (_task, pid) in self._inflight.values() if pid is not None}
                # A pre-dispatch RFID read still running has the AMS moving (#3131).
                inflight_printers |= set(self._rfid_reads)
                await self._check_auto_drying(db, [], inflight_printers)
                await self._check_filament_low(db)
                await self._check_stock_forecast(db)
                # A job whose upload is still running is pending all the same.
                await self._load_wait_notices(db)
                await self._prune_wait_notices(db, set(self._inflight))
                await self._save_wait_notices(db, commit=True)
                return bool(self._inflight)

            logger.info(
                "Queue check: found %d pending items: %s",
                len(items),
                [(i.id, i.printer_id, i.archive_id, i.library_file_id) for i in items],
            )
            # Forget jobs that left the queue since they were last checked.
            pending_ids = {i.id for i in items}
            self._short_hold_checked_at = {
                item_id: at for item_id, at in self._short_hold_checked_at.items() if item_id in pending_ids
            }
            # What was told stays with a job whose upload outlasts the pass: a
            # refusal hands it back, and it must not tell it all again (#3967).
            await self._load_wait_notices(db)
            await self._prune_wait_notices(db, pending_ids | set(self._inflight))
            await self._release_loaded_staged_waits(db, items)
            await self._release_restocked_waits(db, items)
            # Whom each job's waits were told for, and its reason, before this pass assigns printers.
            reasons_before = {i.id: (_notice_scope(i), i.waiting_reason) for i in items}

            # Seed busy_printers with printers that already have an item in 'printing'
            # status. _is_printer_idle() alone is not sufficient as a dispatch gate —
            # on H2D / P1 series the MQTT state transition from IDLE to RUNNING can
            # lag several seconds behind the print command, so the next check_queue
            # tick still sees IDLE and would double-dispatch onto the same printer.
            # Without this guard, two pending items targeting the same printer
            # (e.g. a batch with quantity>1) both end up in 'printing' status —
            # surfaced via the "BUG: Multiple queue items" warning in on_print_complete.
            busy_result = await db.execute(
                select(PrintQueueItem.printer_id)
                .where(PrintQueueItem.status == "printing")
                .where(PrintQueueItem.printer_id.is_not(None))
            )
            busy_printers: set[int] = {pid for (pid,) in busy_result.all() if pid is not None}
            # Of those, the printers a print runs or is being started on: the
            # print that decides "Only if the previous print succeeded" has not
            # ended there, so a failed last print does not hold them (#4021).
            # Other reasons to be out of the pass (a plate to confirm, a sensor,
            # drying) leave the failure in force.
            printing_now: set[int] = set(busy_printers)

            # Why each printer left this pass, recorded where the decision is
            # made rather than re-derived when the summary is logged. #3018's
            # bundle shows what the old summary produced: "printer 1 not
            # available -- connected=True, state=IDLE" immediately followed by a
            # dispatch to printer 1. Two things went wrong at once. The line read
            # live state at log time, which by then no longer matched the state
            # the decision was made on; and `busy_printers` holds both printers
            # that cannot take work and printers this pass has claimed for it,
            # which are opposite facts. It is the first line anyone greps for
            # "why did my item not go out", so it has to say which.
            busy_reasons: dict[int, str] = dict.fromkeys(busy_printers, "an item is already printing on it")

            # Printers this pass is dispatching to. They are in busy_printers so
            # nothing else in the pass targets them -- that is a reservation, not
            # an obstruction, and the summary says so.
            claimed_printers: set[int] = set()

            def mark_busy(printer_id: int, reason: str) -> None:
                """Take ``printer_id`` out of this pass, recording why.

                First reason wins: a printer already excluded by a stronger fact
                -- a print running on it -- must not be relabelled by a weaker
                check that ran later and would have excluded it anyway.
                """
                busy_printers.add(printer_id)
                busy_reasons.setdefault(printer_id, reason)

            def claim_printer(printer_id: int) -> None:
                """Reserve ``printer_id`` for an item this pass is dispatching."""
                claimed_printers.add(printer_id)
                printing_now.add(printer_id)
                mark_busy(printer_id, "selected for dispatch in this pass")

            # The user-facing half of `busy_reasons` (#3074). The same decisions
            # worded for a different audience: the log wants "still inside its
            # post-dispatch hold window", the queue row wants to know the printer
            # is taken and nothing is broken. Only the cases that would read wrong
            # as a plain "Busy" are recorded here; the rest fall back to it.
            item_hold_reasons: dict[int, str] = {}

            # Names and models for the printers this pass may have to write a
            # waiting reason about, read once rather than per skip per tick. The
            # model-based branch already has its names from `_printers_for_model`.
            pinned_printer_ids = {i.printer_id for i in items if i.printer_id}
            pinned_printers: dict[int, tuple[str, str]] = {}
            # Pinned printers in maintenance mode (#3922): they get no dispatch.
            pinned_in_maintenance: set[int] = set()
            if pinned_printer_ids:
                pinned_rows = await db.execute(
                    select(Printer.id, Printer.name, Printer.model, Printer.is_active).where(
                        Printer.id.in_(pinned_printer_ids)
                    )
                )
                for pid, name, model, is_active in pinned_rows.all():
                    pinned_printers[pid] = (name or "", model or "")
                    if not is_active:
                        pinned_in_maintenance.add(pid)

            def printer_label(printer_id: int) -> str:
                """What to call this printer in a queue row."""
                entry = pinned_printers.get(printer_id)
                return (entry[0] if entry else "") or f"printer {printer_id}"

            async def hold_item(
                item: PrintQueueItem,
                reason: str | None,
                *,
                notify: bool = True,
                filaments: Sequence[NotificationFilament] = (),
            ) -> None:
                """Record why *item* is not going out, in the words the queue row shows.

                The fixed-printer branch's single writer for ``waiting_reason``
                (#3074). Before this, the sensor interlock was the only thing that
                wrote the field there, so an item pinned to a printer that was
                merely printing sat at `pending` with nothing to show for it —
                indistinguishable from a queue that had stopped working — while
                the same job queued as "Any <model>" explained itself.

                Every exit from that branch now calls this, which is also what
                replaced the interlock's old habit of clearing the field up front:
                a lifted hold cannot leave "Waiting on Enclosure Door" standing,
                because whichever exit runs next overwrites it and the dispatch
                path clears it.

                A notification goes out when this item starts asking for
                something, and only then: the new reason needs the user, and what
                it replaced did not. "What it replaced did not" has to include a
                busy-only reason, not just an empty one. The sequence this branch
                actually produces is a print running (``Busy: X1C-01``) and then
                the plate it left behind (``Waiting for plate confirmation``), and
                testing "was the field empty" would call that no transition at all
                and stay quiet through the one case worth saying out loud.

                The cost is that a printer dropping offline, coming back busy and
                dropping again asks twice rather than once. That is the honest
                reading — it went wrong twice — and the alternative was a rule
                that never fired for the case this was built for.

                *notify* is how a caller opts out. The sensor interlock does: it
                has never sent this notification, and a change about what the
                queue *displays* is not the place to start (#1148).

                Every job on the printer goes through this when the printer
                stops for something: one plate left behind is one ask, so it is
                told once for the printer, not once per job queued on it, and a
                job queued later does not tell it again (#3967).

                *filaments* is what the reason names, as data for the notification (#3641).
                """
                if item.waiting_reason == reason:
                    return
                # Busy-only and empty are the same thing here: neither is the
                # queue asking the user for anything. Of a filament wait named
                # next to the printer's hold, the hold counts (#4077): loading
                # the filament as the printer reaches its plate is still news.
                before = _hold_part(item.waiting_reason)
                was_asking = bool(before) and not self._is_busy_only(before)
                item.waiting_reason = reason
                await db.commit()
                if not notify or not reason or was_asking or self._is_busy_only(reason):
                    return
                await notify_hold(item, reason, filaments)

            async def notify_hold(
                item: PrintQueueItem, reason: str, filaments: Sequence[NotificationFilament] = ()
            ) -> None:
                """Send "Queue Job Waiting" for a pinned *item* with *reason*, unless it was told already."""
                entry = pinned_printers.get(item.printer_id) if item.printer_id else None
                await self._tell_waiting(
                    db,
                    item,
                    reason,
                    target_model=(entry[1] if entry else "") or "",
                    printer_id=item.printer_id,
                    filaments=filaments,
                )

            async def hold_for_printer(
                item: PrintQueueItem,
                printer_id: int,
                log_reason: str,
                item_reason: str,
                *,
                name_short_spool: bool = False,
            ) -> None:
                """Take *printer_id* out of this pass and tell the item's owner why.

                With *name_short_spool* the item's own reason also names a spool
                too short for it (#3964); the printer's reason for the items
                behind it stays *item_reason*.
                """
                mark_busy(printer_id, log_reason)
                item_hold_reasons.setdefault(printer_id, item_reason)
                if name_short_spool and await hold_naming_short_spool(item, item_reason):
                    return
                await hold_item(item, item_reason)

            def filament_wait_suffix(item: PrintQueueItem) -> tuple[str, bool]:
                """``(suffix, has_priority)`` of a job skipped for filament (#3587)."""
                return _filament_wait_suffix(item, datetime.now(timezone.utc), max_wait_hours)

            async def hold_naming_short_spool(item: PrintQueueItem, reason: str, *, notify: bool = True) -> bool:
                """Hold a pinned job whose printer is taken, naming the filament it lacks first (#3964).

                A filament not loaded, then a short spool (#4020, #4077). Its
                printer printing, kept free for a prioritised job, waiting for
                its plate, out of plates or held by a sensor would otherwise be
                the whole reason: the To do list would lose the filament, and
                the job, once the printer is free, would only wait again. With
                Loaded filament first on only, where the filament is what the
                job waits for. False, and nothing written, when it lacks
                nothing. The filament wait is announced once, whether it began
                on an idle printer or here.

                The printer's own hold is announced too when it is new and asks
                for something: a plate to confirm is not told by a filament wait
                that was announced while the printer still printed (#4077). A
                filament notice sent now names it already. *notify* is
                ``hold_item``'s, for that part.
                """
                if not filament_first:
                    return False
                taken = await self._short_on_taken_printer(db, item)
                if not taken:
                    return False
                wanted, wanted_filaments = taken
                suffix, _has_priority = filament_wait_suffix(item)
                combined = f"{_FILAMENT_WAIT_PREFIX}{wanted} | {reason}{suffix}"
                previous_reason = item.waiting_reason
                await hold_item(item, combined, notify=False)
                told = await self._notify_filament_wait_once(
                    db,
                    item,
                    previous_reason,
                    combined,
                    item.printer_id,
                    pinned_printers.get(item.printer_id, ("", ""))[1] if item.printer_id else "",
                    filaments=wanted_filaments,
                )
                known = _hold_part(previous_reason) == reason
                if notify and not told and not known and not self._is_busy_only(reason):
                    await notify_hold(item, reason)
                skip_reasons["filament_wait"] = skip_reasons.get("filament_wait", 0) + 1
                return True

            # Printers kept free for a prioritised job waiting for filament
            # (#3587). Apart from busy_printers so keep-warm can leave them out:
            # no print is about to start there to keep a bed warm for.
            reserved_printers: set[int] = set()

            def reserve_for_filament_wait(printer_id: int) -> None:
                """Keep ``printer_id`` free for a prioritised job waiting for filament (#3587).

                Later items see it as taken and read "Busy" on their row, with
                the reason it is kept free.
                """
                reserved_printers.add(printer_id)
                mark_busy(printer_id, "reserved for a job waiting for filament")
                item_hold_reasons.setdefault(
                    printer_id, f"Busy: {printer_label(printer_id)} (kept free for a job waiting for filament)"
                )

            # Defense-in-depth (#1157): augment busy_printers with any printer
            # still in its post-dispatch hold window. Empirically, the DB seed
            # above can miss in-flight items in a multi-plate batch — same-file
            # plates were being dispatched 30 s apart while the H2D was still
            # digesting the first project_file. The hold is keyed in-memory and
            # released by the watchdog on the success path, so it adds a layer
            # that doesn't depend on DB row visibility or completion-callback
            # timing.
            for held_printer_id in list(self._dispatch_holds.keys()):
                if self._printer_in_dispatch_hold(held_printer_id):
                    printing_now.add(held_printer_id)
                    mark_busy(held_printer_id, "still inside its post-dispatch hold window")

            # Exclude printers whose upload is still in flight from an earlier
            # pass (#2602). The row is `pending` until the upload finishes and
            # the printing-state seed / dispatch hold above only arm once the
            # upload completes, so this is what holds the printer (and, via
            # busy_printers, its auto-drying) out of the pass during the upload.
            for _task, inflight_pid in self._inflight.values():
                if inflight_pid is not None:
                    printing_now.add(inflight_pid)
                    mark_busy(inflight_pid, "an upload to it is still in flight")

            # A pre-dispatch RFID read (#3131) is the start of a job: the
            # printer is held like one, and the AMS is moving.
            # Started here, before any job is matched, on every idle printer a
            # waiting job could take: a job's filament may be in a slot the
            # printer cannot name yet, and the matcher would turn the printer
            # down for it. Before the snapshot below, so auto-drying leaves
            # these printers alone too.
            await self._start_rfid_reads(db, items, busy_printers, require_plate_clear)
            for reading_pid in self._rfid_reads:
                printing_now.add(reading_pid)
                mark_busy(reading_pid, "reading the AMS spools loaded during a print")
                item_hold_reasons.setdefault(reading_pid, _rfid_read_hold_reason(printer_label(reading_pid)))

            # Snapshot taken here, before the item loop adds anything (#2801).
            #
            # The three sources above all mean the same thing: a print on this
            # printer is running or imminent. Everything the loop adds below
            # means only "the queue could not dispatch to it this pass", which
            # is a different statement -- a printer waiting on a plate-clear
            # acknowledgment, an offline printer, one with no matching file.
            #
            # Auto-drying must only see the first kind. Reading the whole set
            # as "is currently printing" is what put a plate-held printer down
            # the mid-print path: it capped the drying temperature, logged the
            # cycle as (mid-print), and skipped the very gate that was supposed
            # to hold it. The interlock block below already documents the same
            # hazard and works around it by staying out of busy_printers; this
            # generalises that workaround instead of repeating it per case.
            dispatching_printers: set[int] = set(busy_printers)

            # Plate changer counts (#3575). Read after the busy seed on purpose:
            # the completion path books the used plate before it closes the
            # printing row, so a printer that no longer reads as printing
            # already has its count. Its print may still be being closed out
            # though (the count is not booked yet), so it sits this pass out.
            # After the #2801 snapshot: that print is over, so auto-drying must
            # not treat the close-out as mid-print.
            await self._load_plate_changers(db)
            await self._load_no_sd_card(db)
            for changer_pid in self._plate_changer_ids:
                if is_count_pending(changer_pid):
                    printing_now.add(changer_pid)
                    mark_busy(changer_pid, "its last print is still being closed out")

            # Printers whose last upload never reached them (#3210). After the
            # snapshot above on purpose: such a printer is idle, not about to
            # print, and auto-drying must keep treating it as idle.
            now_mono = time.monotonic()
            # In backoff this pass. Kept apart from busy_printers so keep-warm
            # can leave them out: there is no print to keep a bed warm for.
            # Their holds are written silently: the refusal that put a printer
            # here sent the "job waiting" notification for its run (#3409).
            backoff_printers: set[int] = set()
            for backoff_pid, retry_at in list(self._upload_backoff.items()):
                if now_mono >= retry_at:
                    del self._upload_backoff[backoff_pid]
                    continue
                backoff_printers.add(backoff_pid)
                mark_busy(
                    backoff_pid,
                    f"its file service refused the last upload; retrying in {retry_at - now_mono:.0f}s",
                )
                item_hold_reasons.setdefault(
                    backoff_pid,
                    _refused_upload_hold_reason(printer_label(backoff_pid), self._upload_refusal_kind.get(backoff_pid)),
                )

            # Printers held by a Home Assistant sensor interlock (#1148) — an
            # enclosure door left open, say. The fixed-printer branch turns
            # this into a waiting_reason the user can act on; the model-based
            # branch hides these printers from the matcher so an "Any <model>"
            # job runs on a sibling instead of queueing behind the held one.
            #
            # Deliberately NOT merged into busy_printers, even though that set
            # already means "unavailable this pass". _check_auto_drying reads
            # it as "is currently printing" and would put an idle-but-held
            # printer down the mid-print drying path, which caps the drying
            # temperature and skips the queue-only gating. A held printer is
            # idle; it should dry exactly as it did before.
            #
            # Only sensors we actually read and found alerting appear here; see
            # ha_sensor_manager.blocked_printers. A Home Assistant that is down
            # holds nothing.
            interlocked: dict[int, str] = {}
            try:
                interlocked = await ha_sensor_manager.blocked_printers(db)
            except Exception as e:
                # Never let the interlock stop the queue running. A broken
                # lookup means no holds, not no dispatches.
                logger.warning("Home Assistant interlock check failed: %s", e)
                interlocked = {}

            # Printers a smart plug can bring back, read once for the whole pass
            # (#2786). Used by the model-based branch both to word "Offline" in
            # the waiting reason and to decide what the wake step may switch on.
            wakeable_printer_ids = await self._wakeable_printer_ids(db)

            # At most one power-on per queue check. Each one blocks this loop
            # for the boot wait, so a queue of ten class-targeted jobs must not
            # switch on ten printers inside a single pass — the next pass wakes
            # the next one (#2786).
            power_on_attempted = False

            # Log skip reasons once per queue check (not per item)
            skip_reasons: dict[str, int] = {}

            # Items selected for dispatch in this pass, one per printer. The
            # loop below only *decides* — the uploads happen afterwards, in
            # parallel (#2555). See _dispatch_selected().
            dispatch_ids: list[int] = []

            # Library rows queued with `cleanup_library_after_dispatch` (the
            # printer-card "upload and print" flow) are CONSUMED by the dispatch
            # that prints them: the row is deleted and the 3MF is unlinked from
            # disk. That was safe only because dispatch was serial. Run two of
            # them against the same row at once and the second DELETE matches no
            # row (StaleDataError), and the winner's unlink can pull the file out
            # from under the loser's in-flight upload.
            #
            # Only the cleanup flag mutates the row. An ordinary library print
            # just reads it, so the common fan-out — one file, many printers,
            # which is exactly the reporter's workload — still goes out fully in
            # parallel. Narrow the guard to the mutating case; do not serialise
            # the case the whole fix exists for.
            dispatch_libs: set[int] = set()
            consumed_libs: set[int] = set()

            def _library_row_conflict(candidate: PrintQueueItem) -> bool:
                """True if dispatching `candidate` now would race another item's cleanup."""
                lib_id = candidate.library_file_id
                if lib_id is None:
                    return False
                if candidate.cleanup_library_after_dispatch:
                    # We would delete a row someone else in this pass is reading.
                    return lib_id in dispatch_libs
                # Someone else in this pass will delete the row out from under us.
                return lib_id in consumed_libs

            def _claim_library_row(candidate: PrintQueueItem) -> None:
                lib_id = candidate.library_file_id
                if lib_id is None:
                    return
                dispatch_libs.add(lib_id)
                if candidate.cleanup_library_after_dispatch:
                    consumed_libs.add(lib_id)

            # Printer scope of each job's creator (#1727), so an "any <model>"
            # job only lands on a printer its creator may use. Loaded lazily,
            # once per creator per pass.
            from backend.app.core.auth import is_auth_enabled

            scope_auth_enabled = await is_auth_enabled(db)
            creator_scopes: dict[int, PrinterScope] = {}

            # Printers a model job passes over while drying blocks the queue,
            # as a pinned job waits for its own. A parked timer never ends,
            # so it does not hold (#2896).
            drying_held: set[int] = (
                {pid for pid in self._drying_in_progress if not self._drying_is_only_parked(pid)}
                if self._drying_in_progress and await self._get_bool_setting(db, "queue_drying_block")
                else set()
            )

            async def _creator_scope(user_id: int | None) -> PrinterScope:
                if not scope_auth_enabled or user_id is None:
                    return ALL_PRINTERS
                if user_id not in creator_scopes:
                    creator_scopes[user_id] = await resolve_user_id_printer_scope(db, user_id)
                return creator_scopes[user_id]

            for item in items:
                # Check scheduled time first (scheduled_time is stored in UTC from ISO string)
                if item.scheduled_time:
                    sched = item.scheduled_time
                    if sched.tzinfo is None:
                        sched = sched.replace(tzinfo=timezone.utc)
                    if sched > datetime.now(timezone.utc):
                        # Waiting on the clock, not on a printer.
                        await hold_item(item, None)
                        skip_reasons["scheduled_future"] = skip_reasons.get("scheduled_future", 0) + 1
                        continue

                # Its file is in the library trash (#3968): it cannot start until
                # the file is restored, so it says so now and asks for nothing
                # else, rather than waiting for filament and a plate like any
                # other job and failing at dispatch.
                if trashed := _trashed_library_files(item):
                    reason = _trashed_file_hold_reason(trashed)
                    if item.manual_start:
                        # A staged job keeps what it waits for behind the trash
                        # text (#4023): it never reaches the writers again, so
                        # the wait would be gone once the file is restored.
                        held_on = pinned_printers.get(item.printer_id, ("", ""))[0] if item.printer_id else ""
                        waits = _reason_behind_trash(item.waiting_reason)
                        if _is_unmatched_hold_reason(waits, held_on):
                            reason = f"{reason}{_TRASH_HOLD_SEP}{waits}"
                    await hold_item(item, reason)
                    skip_reasons["file_in_trash"] = skip_reasons.get("file_in_trash", 0) + 1
                    continue

                # Skip items that require manual start, except an "any model"
                # job held for low filament that another idle printer can now
                # run: that one is moved there and carries on below (#3137).
                if item.manual_start and not (
                    item.filament_short
                    and await self._release_short_model_hold(
                        db,
                        item,
                        busy_printers | interlocked.keys() | drying_held,
                        require_plate_clear,
                        await _creator_scope(item.created_by_id),
                    )
                ):
                    # Waiting on the user, not on a printer. Cleared here because
                    # this is the last pass that will look at the row: a staged
                    # item never reaches the branches below again, so a reason
                    # left from before it was staged would stand forever (#3074).
                    # The one exception is the unmatched-filament hold, whose
                    # reason was written at staging and is why the item waits:
                    # it names the filament to load (#2799). Pressing start
                    # clears manual_start, and the branches below overwrite it.
                    held_on = pinned_printers.get(item.printer_id, ("", ""))[0] if item.printer_id else ""
                    # Its file was in the trash and is back: the wait is behind
                    # the trash text (#4023), and the hold is read from it.
                    item.waiting_reason = _reason_behind_trash(item.waiting_reason)
                    keep = item.waiting_reason if _is_unmatched_hold_reason(item.waiting_reason, held_on) else None
                    if keep or item.filament_short:
                        try:
                            hold_state: tuple | None = await self._hold_state(db, item)
                        except Exception as e:
                            # Not known: carry the hold as before rather than drop it.
                            logger.debug("Queue item %s: hold state not read: %s", item.id, e)
                            hold_state = None
                        if not self._carry_filament_hold(item, hold_state):
                            await self._rebuild_filament_hold(db, item, held_on, hold_state)
                    await hold_item(item, keep)
                    skip_reasons["manual_start"] = skip_reasons.get("manual_start", 0) + 1
                    continue

                if item.printer_id and item.printer_id not in pinned_printers:
                    # Moved by the release above to a printer no row named when
                    # the labels were read.
                    moved_to = await self._get_printer(db, item.printer_id)
                    if moved_to is not None:
                        pinned_printers[item.printer_id] = (moved_to.name or "", moved_to.model or "")

                if item.printer_id:
                    # Its creator may no longer use this printer (#1727): an
                    # admin took it away from their group after the job was
                    # queued, say to keep it free for a training session. Held,
                    # not failed, so it starts if access comes back or the user
                    # moves it to a printer they still have.
                    if not (await _creator_scope(item.created_by_id)).allows(item.printer_id):
                        await hold_item(
                            item,
                            "Its owner no longer has access to this printer — move it to another printer",
                            notify=False,
                        )
                        skip_reasons["printer_out_of_scope"] = skip_reasons.get("printer_out_of_scope", 0) + 1
                        continue

                    # Maintenance mode (#3922): no dispatch, and before the
                    # smart-plug power-on below, which would switch the printer
                    # on and connect it. Silent: maintenance also pauses the
                    # printer's notifications. The job starts once it ends.
                    if item.printer_id in pinned_in_maintenance:
                        await hold_item(item, f"Maintenance: {printer_label(item.printer_id)}", notify=False)
                        skip_reasons["maintenance"] = skip_reasons.get("maintenance", 0) + 1
                        continue

                    # Cross-model safety gate (#2578) for a job on one printer
                    # (#3843): the queue routes refuse it, but a row from
                    # before, a virtual printer or a pipeline run can still
                    # name a printer of another model, which runs whatever it
                    # is sent. Held, not failed: moving it fixes it.
                    printer_model = pinned_printers.get(item.printer_id, ("", ""))[1]
                    sliced_for = _sliced_for_model(item.archive, item.library_file)
                    if gcode_mismatch_message(sliced_for, printer_model):
                        await hold_item(
                            item,
                            f"File was sliced for {sliced_for}, which is not compatible with {printer_model} "
                            "— move it to a printer of a compatible model",
                        )
                        skip_reasons["sliced_model_mismatch"] = skip_reasons.get("sliced_model_mismatch", 0) + 1
                        continue

                    # Only if the previous print succeeded. Before the sensor,
                    # plate, power-on and plate-confirmation waits (#4021): a
                    # job the gate refuses must not wait for those, nor a
                    # switched-off printer be woken for it. Not while a print
                    # runs or starts there: that print becomes its last.
                    if item.require_previous_success and not _print_running(item.printer_id, printing_now):
                        if item.target_model and not await self._check_previous_success(db, item):
                            # An "any model" job the scheduler put on this printer
                            # (staged there for a short spool, then started): it
                            # goes back to its model, which passes this printer
                            # over for another (#3965). A job the user pinned has
                            # no model and is skipped as before.
                            logger.info(
                                "Queue item %s: last print failed on printer %s — back to any %s",
                                item.id,
                                item.printer_id,
                                item.target_model,
                            )
                            item.printer_id = None
                            # Resolved against the printer it leaves (#3239).
                            drop_printer_resolved(item)
                            item.filament_short = False
                            item.waiting_reason = None
                            await db.commit()
                            continue
                        if not await self._check_previous_success(db, item):
                            item.status = "skipped"
                            item.error_message = "Previous print failed or was aborted"
                            item.completed_at = datetime.now(timezone.utc)
                            # Not pending any more, so not waiting for anything.
                            item.waiting_reason = None
                            await db.commit()
                            logger.info("Skipped queue item %s - previous print failed", item.id)

                            # Send notification
                            job_name = await self._get_job_name(db, item)
                            printer = await self._get_printer(db, item.printer_id)
                            await notification_service.on_queue_job_skipped(
                                job_name=job_name,
                                printer_id=item.printer_id,
                                printer_name=printer.name if printer else "Unknown",
                                reason="Previous print failed or was aborted",
                                db=db,
                            )
                            continue

                    # Held by a sensor interlock (#1148). Checked before the
                    # busy_printers test that would otherwise swallow it
                    # silently — "waiting for a printer" and "waiting for you
                    # to shut the enclosure" need to read differently, and only
                    # one of them is something the user can fix.
                    #
                    # It used to be the only thing that wrote a waiting_reason on
                    # this branch, and it cleared the field up front so a lifted
                    # hold could not leave a shut door reading "Waiting on
                    # Enclosure Door". `hold_item` carries that guarantee now —
                    # every exit below writes — so the clear is gone and the
                    # interlock is an ordinary hold like the rest (#3074).
                    interlock_reason = interlocked.get(item.printer_id)
                    if interlock_reason:
                        # Silent, exactly as it has always been. #1148 built this
                        # as a hold that shows on the row, never as an alert, and
                        # routing it through the shared writer must not quietly
                        # turn every open door into a notification.
                        if not await hold_naming_short_spool(item, f"Waiting on {interlock_reason}", notify=False):
                            await hold_item(item, f"Waiting on {interlock_reason}", notify=False)
                        skip_reasons["sensor_interlock"] = skip_reasons.get("sensor_interlock", 0) + 1
                        continue

                    # A plate changer with no plate left gets nothing (#3575).
                    # Before the busy test and the smart-plug power-on: waking
                    # a printer that cannot take work buys nothing.
                    if item.printer_id in self._plate_changer_empty:
                        await hold_for_printer(
                            item,
                            item.printer_id,
                            "its plate changer is empty",
                            f"Plate changer empty: {printer_label(item.printer_id)}",
                            name_short_spool=True,
                        )
                        skip_reasons["plate_changer_empty"] = skip_reasons.get("plate_changer_empty", 0) + 1
                        continue

                    # No card in its slot (#3993): every upload would be refused.
                    if item.printer_id in self._no_sd_card:
                        await hold_for_printer(
                            item,
                            item.printer_id,
                            "it reports no SD card or USB drive",
                            f"No SD card or USB drive: {printer_label(item.printer_id)}",
                            name_short_spool=True,
                        )
                        skip_reasons["no_sd_card"] = skip_reasons.get("no_sd_card", 0) + 1
                        continue

                    # Specific printer assignment (existing behavior)
                    if item.printer_id in busy_printers:
                        # Whatever took the printer out of this pass — a print
                        # already running on it, a post-dispatch hold, an upload
                        # still in flight, an item ahead of this one in the same
                        # pass — reads the same way from the queue: the printer is
                        # taken and this item is in line for it. The exceptions
                        # that do not (an offline printer, say) recorded their own
                        # wording in `item_hold_reasons` when they held it.
                        taken_reason = (
                            item_hold_reasons.get(item.printer_id) or f"Busy: {printer_label(item.printer_id)}"
                        )
                        may_notify = item.printer_id not in backoff_printers
                        if not await hold_naming_short_spool(item, taken_reason, notify=may_notify):
                            await hold_item(item, taken_reason, notify=may_notify)
                        continue

                    # Check if printer is idle
                    printer_idle = self._is_printer_idle(item.printer_id, require_plate_clear)
                    printer_connected = printer_manager.is_connected(item.printer_id)

                    # An offline printer waiting for its plate stays off unless the
                    # user wants it on anyway, e.g. to check the plate on its
                    # camera (#3345). Auto Off and a manual off are respected; the
                    # plate can be confirmed with the printer off, and the next
                    # pass then powers it on for this job.
                    if (
                        not printer_connected
                        and not wake_awaiting_plate
                        and _plate_clear_holds(item.printer_id, require_plate_clear)
                    ):
                        plate_reason = self._pinned_hold_reason(
                            item.printer_id, printer_label(item.printer_id), require_plate_clear
                        )
                        if item.waiting_reason != plate_reason:
                            logger.info(
                                "Not powering on printer %s for queue item %s: it is awaiting plate-clear acknowledgment",
                                item.printer_id,
                                item.id,
                            )
                        await hold_for_printer(
                            item,
                            item.printer_id,
                            "offline, awaiting plate-clear acknowledgment",
                            plate_reason,
                            name_short_spool=True,
                        )
                        continue

                    # If printer not connected, try to power on via smart plug
                    if not printer_connected:
                        plugs = await self._get_smart_plugs(db, item.printer_id)
                        auto_on_plugs = self._auto_on_plugs(plugs)
                        # Loaded filament first (#3587): the job is skipped, not
                        # held, so it stays pending and this branch would switch
                        # the printer on every pass, only for auto-off to switch
                        # it off again. Not for a printer whose last known
                        # filament cannot run it. A file its creator may not
                        # print (#3522) is not waiting for a spool: it goes on
                        # as with the mode off and is held for that below.
                        missing_here = (
                            self._wake_declined_for_filament(item)
                            if filament_first and auto_on_plugs and not await self._filament_scope_violation(db, item)
                            else None
                        )
                        if missing_here is not None:
                            missing_text, missing_filaments = missing_here
                            suffix, has_priority = filament_wait_suffix(item)
                            wake_reason = f"{_FILAMENT_WAIT_PREFIX}{missing_text}{suffix}"
                            previous_reason = item.waiting_reason
                            await hold_item(item, wake_reason, notify=False)
                            if has_priority:
                                reserve_for_filament_wait(item.printer_id)
                            await self._notify_filament_wait_once(
                                db,
                                item,
                                previous_reason,
                                wake_reason,
                                item.printer_id,
                                pinned_printers.get(item.printer_id, ("", ""))[1],
                                filaments=missing_filaments,
                            )
                            skip_reasons["filament_wait"] = skip_reasons.get("filament_wait", 0) + 1
                            continue
                        if auto_on_plugs:
                            logger.info("Printer %s offline, attempting to power on via smart plug(s)", item.printer_id)
                            # Power on using the plug that actually feeds the printer, and
                            # wait for it to boot on that one only (#2629).
                            primary_plug = self._pick_power_plug(auto_on_plugs)
                            powered_on = await self._power_on_and_wait(primary_plug, item.printer_id, db)
                            if powered_on:
                                # Also turn on any remaining auto_on plugs (e.g., filter)
                                for extra_plug in [p for p in auto_on_plugs if p.id != primary_plug.id]:
                                    try:
                                        service = await smart_plug_manager.get_service_for_plug(extra_plug, db)
                                        if await service.turn_on(extra_plug):
                                            await publish_plug_state(
                                                extra_plug.id,
                                                extra_plug.name,
                                                extra_plug.printer_id,
                                                on=True,
                                                ha_entity_id=extra_plug.ha_entity_id,
                                            )
                                        logger.info(
                                            "Also powered on plug '%s' for printer %s", extra_plug.name, item.printer_id
                                        )
                                    except Exception as e:
                                        logger.warning("Failed to power on extra plug '%s': %s", extra_plug.name, e)
                                printer_connected = True
                                printer_idle = self._is_printer_idle(item.printer_id, require_plate_clear)
                            else:
                                logger.warning("Could not power on printer %s via smart plug", item.printer_id)
                                if self._pass_power_failed is not None:
                                    self._pass_power_failed.add(item.printer_id)
                                await hold_for_printer(
                                    item,
                                    item.printer_id,
                                    "smart-plug power-on failed",
                                    f"Offline: {printer_label(item.printer_id)} — the smart plug could not power it on",
                                )
                                continue
                        else:
                            # No plug or auto_on disabled. Worded exactly as the
                            # model-based branch words it (#2786): this is the one
                            # entry on that list the user has to act on, because
                            # Bambuddy will never switch this printer on itself.
                            await hold_for_printer(
                                item,
                                item.printer_id,
                                "offline, with no smart plug to power it on",
                                f"Offline, no Auto On smart plug: {printer_label(item.printer_id)}",
                            )
                            continue

                    # Check if printer is idle (busy with another print)
                    if not printer_idle:
                        await hold_for_printer(
                            item,
                            item.printer_id,
                            "not idle",
                            self._pinned_hold_reason(
                                item.printer_id, printer_label(item.printer_id), require_plate_clear
                            ),
                            name_short_spool=True,
                        )
                        continue

                    # Drying blocks the queue, if the user asked it to. A hold
                    # is a skip like any other, so it belongs here with the
                    # rest of the availability checks.
                    # A parked timer (#2896) never ends, so it must not hold the
                    # queue; it stays tracked so the stop paths still reach it.
                    if (
                        self._drying_in_progress.get(item.printer_id)
                        and not self._drying_is_only_parked(item.printer_id)
                        and await self._get_bool_setting(db, "queue_drying_block")
                    ):
                        # Busy-shaped on purpose: the cycle ends on its own and
                        # the job goes out, so there is nothing to alert about.
                        await hold_for_printer(
                            item,
                            item.printer_id,
                            "drying, and drying is set to block the queue",
                            f"Busy: {printer_label(item.printer_id)} (drying)",
                        )
                        continue

                    # Resolve the AMS mapping when it's missing OR unresolved
                    # (all -1). A stored all-[-1] mapping is a bug artifact — a
                    # frontend status-load race can persist [-1] (#2589) — and
                    # must be recomputed from live trays rather than trusted.
                    if await _edited_since_loaded(db, item):
                        continue

                    unmappable = await self._ensure_ams_mapping(db, item.printer_id, item)
                    if isinstance(unmappable, FilamentScopeHold):
                        # Its creator may not print it as it stands (#3522).
                        # Held, not failed, as for a printer they lost above:
                        # it starts once the group's rules or the loaded
                        # spools allow it.
                        if item.waiting_reason != unmappable.reason:
                            logger.info(
                                "Queue item %s held on printer %s by %s — %s",
                                item.id,
                                item.printer_id,
                                unmappable.held_by,
                                unmappable.reason,
                            )
                        await hold_item(item, unmappable.reason, notify=False)
                        skip_reasons["filament_out_of_scope"] = skip_reasons.get("filament_out_of_scope", 0) + 1
                        continue
                    if unmappable:
                        await self._fail_unmappable_item(db, item, item.printer_id, unmappable)
                        continue

                    if filament_first:
                        # Loaded filament first (#3587): the same two findings
                        # as the gates below, but the job is skipped instead
                        # of staged, so it starts by itself once the spool is
                        # loaded and the printer stays free for jobs behind it.
                        wanted, wanted_filaments = await self._filament_wait_wanted(db, item)
                        if wanted:
                            suffix, has_priority = filament_wait_suffix(item)
                            reason = f"{_FILAMENT_WAIT_PREFIX}{wanted}{suffix}"
                            previous_reason = item.waiting_reason
                            await hold_item(item, reason, notify=False)
                            if has_priority:
                                reserve_for_filament_wait(item.printer_id)
                            await self._notify_filament_wait_once(
                                db,
                                item,
                                previous_reason,
                                reason,
                                item.printer_id,
                                pinned_printers.get(item.printer_id, ("", ""))[1],
                                filaments=wanted_filaments,
                            )
                            skip_reasons["filament_wait"] = skip_reasons.get("filament_wait", 0) + 1
                            continue
                    # Filament-deficit pre-dispatch check (#1496). If the
                    # assigned spool can't satisfy any required slot grams,
                    # promote the item to manual_start so the user must
                    # acknowledge via the ▶ button (which re-checks live).
                    elif await self._block_on_filament_deficit(db, item):
                        # Now staged for the user to start by hand, and the row
                        # shows the filament-short badge instead. Cleared because
                        # a staged item never reaches this branch again.
                        await hold_item(item, None)
                        continue

                    # Unmatched-filament pre-dispatch check (#2799). Hold rather
                    # than let the printer pick a substitute for a slot the
                    # matcher could not resolve on this printer.
                    if not filament_first and await self._block_on_unmatched_filament(db, item):
                        continue

                    # A P3C prints only filament already in a hotend, which the
                    # user loads on its screen after the spool is read (#4051).
                    # The job keeps its place and starts once it is loaded. The
                    # reason names this job's slots, so the jobs behind it read
                    # "Busy" instead, as behind a job waiting for filament.
                    status = printer_manager.get_status(item.printer_id)
                    unloaded = _unloaded_rack_slots(status, item)
                    if unloaded:
                        name = pinned_printers.get(item.printer_id, ("", ""))[0]
                        mark_busy(item.printer_id, "waiting for filament to be loaded")
                        item_hold_reasons.setdefault(
                            item.printer_id,
                            f"Busy: {printer_label(item.printer_id)} (kept for a job waiting for its filament to be loaded)",
                        )
                        await hold_item(
                            item,
                            _not_loaded_reason(status, unloaded, name),
                            filaments=self._tray_filaments(item.printer_id, unloaded),
                        )
                        skip_reasons["filament_not_loaded"] = skip_reasons.get("filament_not_loaded", 0) + 1
                        continue

                    # Hold this item back for the next pass rather than racing
                    # another dispatch over the same transient library row. The
                    # printer is still marked busy so a later item does not jump
                    # its place in this printer's queue.
                    if _library_row_conflict(item):
                        skip_reasons["library_row_in_use"] = skip_reasons.get("library_row_in_use", 0) + 1
                        await hold_for_printer(
                            item,
                            item.printer_id,
                            "holding its place while another item releases a library row",
                            f"Busy: {printer_label(item.printer_id)}",
                        )
                        continue

                    # Print takes priority: stop a cycle Bambuddy armed, now
                    # that this item is definitely going out.
                    #
                    # Placement is the whole point (#2801). This used to sit up
                    # with the availability checks, inside the not-idle branch
                    # -- so it fired only on the passes where the print was NOT
                    # going to start, and never on the ones where it was.
                    # Drying is not one of the things `_is_printer_idle` looks
                    # at, so a stop could never have unblocked that printer
                    # anyway; the cycle was spent for nothing, auto-drying
                    # re-armed on the next tick, and a plate left
                    # unacknowledged turned that into a loop on the scheduler
                    # interval. Every skip between there and here -- a failed
                    # previous print, an unmappable item, a filament deficit, a
                    # contested library row -- is another way to lose a cycle
                    # for a print that never happens, which is why this waits
                    # until the decision is actually made.
                    if self._drying_in_progress.get(
                        item.printer_id
                    ) and not await self._drying_may_continue_through_print(db, item.printer_id):
                        await self._stop_drying(item.printer_id)

                    # Queue the dispatch instead of running it here — see
                    # _dispatch_selected(). busy_printers still gets the printer
                    # immediately, so nothing else in this pass can target it.
                    #
                    # The reason goes first: this item is not waiting for anything
                    # any more, and the model-based branch clears its own at the
                    # equivalent moment (#3074).
                    await hold_item(item, None)
                    _claim_library_row(item)
                    dispatch_ids.append(item.id)
                    claim_printer(item.printer_id)

                    # SJF starvation guard: mark items that were jumped
                    if sjf_enabled and (item_time := _sjf_print_time(item)) is not None:
                        pinned_model = pinned_printers.get(item.printer_id, ("", ""))[1]
                        for other in items:
                            if (
                                other.id != item.id
                                and other.id not in dispatch_ids
                                and other.status == "pending"
                                and _could_take_printer(other, item.printer_id, pinned_model)
                                and not other.been_jumped
                                and other.position < item.position
                                and ((other_time := _sjf_print_time(other)) is None or other_time > item_time)
                            ):
                                other.been_jumped = True
                        await db.commit()

                elif item.target_model or item.variants:
                    # Model-based assignment - find any idle printer of matching model.
                    # A plain model-based item has exactly one candidate, built from
                    # its own columns. A cross-model item (#671) has one per sliced
                    # variant and takes the first that matches, walking them in the
                    # user's priority order so the pick is reproducible when more
                    # than one printer is free in the same pass.
                    candidates = _candidates_for(item)
                    # What the queue ordered it by, for the starvation guard
                    # below: assigning a printer turns the key into the taken
                    # version's time.
                    ordered_by = _sjf_print_time(item)
                    item_scope = await _creator_scope(item.created_by_id)
                    printer_id = None
                    chosen: _ModelCandidate | None = None
                    per_model_reasons: list[tuple[str | None, str]] = []
                    # What the matcher found missing, as data for the notification,
                    # by printer (#3641).
                    missing_for_notice: dict[int, list[NotificationFilament]] = {}
                    # Forced filaments the inventory has none left of (#3590).
                    out_of_stock: list[str] = []
                    # Candidates that cleared the cross-model gate below. The
                    # smart-plug wake step may only consider these — waking a
                    # printer for a file that can never legally run on it is
                    # worse than not waking at all (#2786).
                    wakeable_candidates: list[_ModelCandidate] = []
                    # Printers of the candidates whose last print failed, for a
                    # job that needs it passed (#3965): the matcher names them,
                    # the wake step leaves them off.
                    failed_printers: set[int] = set()
                    # The models those printers are of, for the Resume banner.
                    failed_models: list[str] = []
                    # What each printer lacks for this job, from the matcher's
                    # filament waits: printer id -> (model, filaments) (#3615).
                    model_holds: dict[int, tuple[str | None, list[TodoFilament]]] = {}

                    if not candidates:
                        # Every candidate file has been deleted or trashed out from
                        # under this item. Hold it with something the user can act
                        # on rather than letting it look dispatchable forever.
                        per_model_reasons.append(
                            (
                                item.target_model,
                                "Every file for this job has been deleted — add a file back or remove the item",
                            )
                        )

                    for candidate in candidates:
                        effective_types, filament_overrides = _filament_constraints(candidate)

                        # Cross-model safety gate (#2578): never hand a 3MF sliced
                        # for an incompatible model to a printer, no matter how the
                        # row got into the DB (old rows, direct API writes). Held
                        # as pending with an actionable waiting_reason — the user
                        # fixes it by editing the item's target model.
                        if not is_gcode_compatible(candidate.sliced_for, candidate.target_model):
                            per_model_reasons.append(
                                (
                                    candidate.target_model,
                                    f"File was sliced for {candidate.sliced_for}, which is not compatible with "
                                    f"{candidate.target_model} — edit the item and fix its target model",
                                )
                            )
                            skip_reasons["sliced_model_mismatch"] = skip_reasons.get("sliced_model_mismatch", 0) + 1
                            continue

                        # A file its creator may not print (#3522) waits here,
                        # unassigned, with the filament named: no printer of
                        # the model could take it, and assigning one only to
                        # give it back would do so on every pass. It starts
                        # once the group's rules allow it. The check reads the
                        # candidate's file off the item; resolving is safe to
                        # repeat (see is_short below), and skipped when the
                        # creator is unrestricted, so their items are untouched.
                        if not (await self._creator_filament_scope(db, item.created_by_id)).is_unrestricted:
                            self._resolve_variant(item, candidate)
                            if scope_reason := await self._filament_scope_violation(db, item):
                                per_model_reasons.append((candidate.target_model, scope_reason))
                                skip_reasons["filament_out_of_scope"] = skip_reasons.get("filament_out_of_scope", 0) + 1
                                continue

                        wakeable_candidates.append(candidate)

                        async def is_short(
                            pid: int, item: PrintQueueItem = item, candidate: _ModelCandidate = candidate
                        ) -> bool:
                            # The check reads the file and plate off the item,
                            # so it must hold this candidate's. Resolving is
                            # safe to repeat, and the winner is resolved again
                            # below.
                            self._resolve_variant(item, candidate)
                            return await self._filament_short_on(db, item, pid)

                        async def unmatched_on(
                            pid: int, item: PrintQueueItem = item, candidate: _ModelCandidate = candidate
                        ) -> list[str]:
                            self._resolve_variant(item, candidate)
                            return await self._unmatched_on(db, item, pid)

                        async def short_filaments(
                            pid: int, item: PrintQueueItem = item, candidate: _ModelCandidate = candidate
                        ) -> list[TodoFilament]:
                            self._resolve_variant(item, candidate)
                            return await self._short_filaments_on(db, item, pid)

                        async def short_text(
                            pid: int, item: PrintQueueItem = item, candidate: _ModelCandidate = candidate
                        ) -> str:
                            self._resolve_variant(item, candidate)
                            return await self._short_text_on(db, item, pid)

                        # "Only if the previous print succeeded" is about the
                        # printer the job lands on: one whose last print failed
                        # is passed over for another of the model (#3965).
                        # Set on every candidate that reaches here: a version's
                        # model is NOT NULL, and a job with neither a model nor
                        # versions never enters this branch.
                        model = candidate.target_model or ""
                        candidate_failed = (
                            await self._failed_printers_for_model(db, item, model, item.target_location, item_scope)
                            if item.require_previous_success and model
                            else set()
                        )
                        failed_printers |= candidate_failed
                        if candidate_failed and model not in failed_models:
                            failed_models.append(model)

                        call_holds: dict[int, list[TodoFilament]] = {}
                        call_notice: dict[int, list[NotificationFilament]] = {}
                        match_id, match_reason = await self._find_idle_printer_for_model(
                            db,
                            model,
                            # Sensor-held printers are unavailable to the
                            # matcher but stay out of busy_printers itself
                            # (#1148) — see where `interlocked` is built.
                            busy_printers | interlocked.keys() | drying_held,
                            effective_types,
                            item.target_location,
                            filament_overrides=filament_overrides,
                            require_plate_clear=require_plate_clear,
                            wakeable_ids=wakeable_printer_ids,
                            printer_scope=item_scope,
                            is_short=is_short,
                            drying_ids=drying_held,
                            unmatched_on=unmatched_on,
                            refused_uploads={pid: self._upload_refusal_kind.get(pid) for pid in backoff_printers},
                            sliced_nozzle=candidate.sliced_nozzle,
                            extruder_nozzles=candidate.extruder_nozzles,
                            external_only=candidate.external_spool_only,
                            extruder_flows=candidate.extruder_flows,
                            holds_out=call_holds,
                            unmatched_todo=lambda pid, item=item: self._unmatched_todo_memo.get(
                                self._unmatched_key(item, pid), []
                            ),
                            unmatched_requirements=lambda pid, item=item: self._unmatched_req_memo.get(
                                self._unmatched_key(item, pid), []
                            ),
                            short_is_missing=filament_first,
                            missing_filaments=call_notice,
                            short_filaments=short_filaments,
                            short_text=short_text,
                            out_of_stock=out_of_stock,
                            failed_ids=candidate_failed,
                            printing_ids=printing_now,
                            not_loaded_on=lambda pid, item=item, candidate=candidate: self._not_loaded_on(
                                db, item, candidate, pid
                            ),
                        )
                        if match_id:
                            printer_id = match_id
                            chosen = candidate
                            break
                        per_model_reasons.append((candidate.target_model, match_reason or ""))
                        for held_pid, held_fils in call_holds.items():
                            known = model_holds.setdefault(held_pid, (candidate.target_model, []))[1]
                            known.extend(f for f in held_fils if f not in known)
                        for notice_pid, notice_fils in call_notice.items():
                            noted = missing_for_notice.setdefault(notice_pid, [])
                            noted.extend(f for f in notice_fils if f not in noted)

                    # The models whose failed printers hold it, for the Resume banner (#3965).
                    if printer_id is None and failed_models and self._pass_gate_models is not None:
                        self._pass_gate_models[item.id] = failed_models

                    # Nothing is available and nothing has been woken this pass:
                    # switch one matching printer on. Assignment is left to the
                    # next pass, which sees the booted printer's live state
                    # instead of guessing at it seconds after connect (#2786).
                    if printer_id is None and not power_on_attempted and wakeable_candidates:
                        woken_id, attempted_id = await self._wake_printer_for_model(
                            db,
                            wakeable_candidates,
                            item.target_location,
                            # A printer whose last print failed is not switched
                            # on only for the gate to refuse it (#3965).
                            busy_printers | interlocked.keys() | failed_printers,
                            wakeable_printer_ids,
                            require_plate_clear,
                            printer_scope=item_scope,
                        )
                        # An attempt spends the pass's one wake whether or not
                        # it worked: it has already blocked the queue loop for
                        # the boot wait. A failed printer is held out of later
                        # passes by its own cool-off, deliberately NOT by
                        # busy_printers — it is off, not busy, and labelling it
                        # busy would both misdescribe it in every later item's
                        # waiting reason and suppress the notification, since
                        # an all-busy reason is treated as needing no action.
                        power_on_attempted = attempted_id is not None
                        if woken_id is not None:
                            # Hold this item back rather than dispatching onto a
                            # printer whose AMS has not reported yet. Its
                            # filament waits on the other printers still stand,
                            # so they are recorded as on any other pass (#3615).
                            self._record_model_holds(item.id, model_holds)
                            skip_reasons["powered_on_printer"] = skip_reasons.get("powered_on_printer", 0) + 1
                            continue

                    waiting_reason = None if printer_id else _collapse_waiting_reasons(per_model_reasons)

                    # Fold the winning variant's file and settings onto the item
                    # before anything else looks at them — the guards below and
                    # every step of the dispatch read the item's own columns.
                    if chosen is not None:
                        self._resolve_variant(item, chosen)

                    # Sent without the AMS, the job may print from the chosen
                    # printer's external spool, so its creator must be allowed
                    # that filament (#3522). Judged on the mapping dispatch
                    # will compute once it is assigned: a real tray in it
                    # turns the AMS back on (#2595), and the spool isn't fed.
                    # Checked before assigning: a printer assigned only to be
                    # given back would be on every pass. It waits with the
                    # filament named instead.
                    scope_held = False
                    if (
                        printer_id
                        and item.use_ams is False
                        and not (await self._creator_filament_scope(db, item.created_by_id)).is_unrestricted
                    ):
                        planned = await self._compute_ams_mapping_for_printer(db, printer_id, item)
                        if spool_reason := await self._blocked_external_spools(db, printer_id, item, planned):
                            printer_id = None
                            waiting_reason = spool_reason
                            scope_held = True
                            skip_reasons["filament_out_of_scope"] = skip_reasons.get("filament_out_of_scope", 0) + 1

                    # Loaded filament first (#3587): a job waiting on filament says
                    # when it gets priority, and past that keeps one printer free.
                    # Also what the item said before this pass touched it (#3590).
                    reason_before = item.waiting_reason
                    filament_wait = (
                        filament_first
                        and printer_id is None
                        and waiting_reason is not None
                        and _is_filament_wait(waiting_reason)
                    )
                    has_priority = False
                    if filament_wait and waiting_reason is not None:
                        suffix, has_priority = filament_wait_suffix(item)
                        waiting_reason += suffix

                    # Record the filament waits next to the reason they back (#3615).
                    if printer_id is None and not scope_held:
                        self._record_model_holds(item.id, model_holds)

                    # Update waiting_reason if changed and send notification when first waiting
                    if item.waiting_reason != waiting_reason:
                        was_waiting = item.waiting_reason is not None
                        previous_reason = item.waiting_reason
                        item.waiting_reason = waiting_reason
                        await db.commit()

                        # Send waiting notification only when transitioning to waiting state
                        # and the reason requires user action (not just "all printers busy")
                        # Also when a job that only waited for a busy printer
                        # now waits on something the user has to do.
                        if filament_wait and waiting_reason is not None:
                            # Once, and at the moment that matters, not on every
                            # change of the countdown.
                            await self._notify_filament_wait_once(
                                db,
                                item,
                                previous_reason,
                                waiting_reason,
                                None,
                                _candidate_model_label(candidates) or item.target_model or "",
                                filaments=_notice_filaments(missing_for_notice),
                            )
                        elif (
                            waiting_reason
                            and (not was_waiting or self._is_busy_only(previous_reason or ""))
                            and not _asks_nothing_new(waiting_reason)
                        ):
                            await self._tell_waiting(
                                db,
                                item,
                                waiting_reason,
                                target_model=_candidate_model_label(candidates) or item.target_model or "",
                                filaments=(
                                    _notice_filaments(missing_for_notice) if _is_filament_wait(waiting_reason) else ()
                                ),
                            )
                        # When the reason first names a filament the inventory
                        # has none left of (#3590), unless already told (#3967).
                        if (
                            waiting_reason
                            and out_of_stock
                            and _NO_STOCK_SUFFIX in waiting_reason
                            and _NO_STOCK_SUFFIX not in (previous_reason or "")
                        ):
                            await self._tell_out_of_stock(
                                db,
                                item,
                                waiting_reason,
                                filament=", ".join(out_of_stock),
                                target_model=_candidate_model_label(candidates) or item.target_model or "",
                            )

                    if filament_wait and has_priority:
                        reserved = await self._reservable_printer_for_model(
                            db,
                            wakeable_candidates,
                            busy_printers | interlocked.keys() | drying_held,
                            item,
                            item_scope,
                            require_plate_clear,
                        )
                        if reserved is not None:
                            pinned_printers.setdefault(reserved.id, (reserved.name or "", reserved.model or ""))
                            reserve_for_filament_wait(reserved.id)

                    if printer_id:
                        # Before claiming the printer: hold back rather than race
                        # another dispatch over the same transient library row.
                        # Checked here so a held item does not get a printer
                        # assigned and then sit on it. See _library_row_conflict().
                        #
                        # No busy_printers.add() here, unlike the fixed-printer
                        # branch above: that one protects its printer's own queue
                        # ordering, but this item was never assigned to `printer_id`
                        # — the matcher merely offered it. Marking it busy would
                        # strand an idle printer for the rest of the pass.
                        if _library_row_conflict(item):
                            skip_reasons["library_row_in_use"] = skip_reasons.get("library_row_in_use", 0) + 1
                            continue

                        if await _edited_since_loaded(db, item):
                            continue

                        # Assign printer and start - clear waiting reason
                        item.printer_id = printer_id
                        item.waiting_reason = None
                        self._take_variant_time(item, chosen)
                        logger.info("Model-based assignment: queue item %s assigned to printer %s", item.id, printer_id)

                        printer = await self._get_printer(db, printer_id)

                        # A mapping on this item was not made for the printer just
                        # picked: it came with a job moved here from a fixed
                        # printer, or from a variant. Its tray IDs can name a
                        # tray of the right type in another colour here, which
                        # the fit check lets through (#3239). Match afresh, by
                        # type and colour.
                        if item.ams_mapping:
                            logger.info(
                                "Queue item %s: dropping stored ams_mapping %s, not made for printer %s",
                                item.id,
                                item.ams_mapping,
                                printer_id,
                            )
                            item.ams_mapping = None
                        # On a nozzle-rack printer its own nozzle mapping likewise
                        # (set through the API or an order's plate spec): it names
                        # rack positions, and the dispatch sends a stored one as-is
                        # instead of resolving this printer's rack. Elsewhere it
                        # holds extruder indices, the same on every printer of the
                        # model (an H2D VP keeps the slicer's for that reason), and
                        # one that came with the chosen variant belongs to that
                        # variant's file: both stay.
                        if (
                            (chosen is None or chosen.variant is None)
                            and printer is not None
                            and is_nozzle_rack_model(printer.model)
                        ):
                            item.nozzle_mapping = None

                        # Resolve the AMS mapping for the assigned printer. It is
                        # always missing here, so this computes it, and it also
                        # self-heals a bogus stored [-1] (#2589).
                        unmappable = await self._ensure_ams_mapping(db, printer_id, item)
                        if isinstance(unmappable, FilamentScopeHold):
                            # Its creator may not print it on this printer as
                            # it stands (#3522). The checks before choosing it
                            # catch nearly all of this; what is left changed in
                            # between. Held, not failed, and given back to the
                            # pool with its mapping, as the unmatched hold
                            # does: "any X1C" means any.
                            logger.info(
                                "Queue item %s held, released from printer %s by %s — %s",
                                item.id,
                                printer_id,
                                unmappable.held_by,
                                unmappable.reason,
                            )
                            item.printer_id = None
                            drop_printer_resolved(item)
                            item.waiting_reason = unmappable.reason
                            await db.commit()
                            skip_reasons["filament_out_of_scope"] = skip_reasons.get("filament_out_of_scope", 0) + 1
                            continue
                        if unmappable:
                            await self._fail_unmappable_item(db, item, printer_id, unmappable)
                            continue

                        if filament_first:
                            # Race fallback of the matcher's own filament check
                            # (#3587): release the printer and wait, as above.
                            wanted, wanted_filaments = await self._filament_wait_wanted(
                                db, item, printer_name=(printer.name or "") if printer is not None else ""
                            )
                            if wanted:
                                suffix, has_priority = filament_wait_suffix(item)
                                waiting_reason = f"{_FILAMENT_WAIT_PREFIX}{wanted}{suffix}"
                                item.printer_id = None
                                drop_printer_resolved(item)
                                item.waiting_reason = waiting_reason
                                await db.commit()
                                if has_priority:
                                    if printer is not None:
                                        pinned_printers.setdefault(
                                            printer_id, (printer.name or "", printer.model or "")
                                        )
                                    reserve_for_filament_wait(printer_id)
                                await self._notify_filament_wait_once(
                                    db,
                                    item,
                                    reason_before,
                                    waiting_reason,
                                    None,
                                    _candidate_model_label(candidates) or item.target_model or "",
                                    filaments=wanted_filaments,
                                )
                                skip_reasons["filament_wait"] = skip_reasons.get("filament_wait", 0) + 1
                                continue

                        # Filament in the AMS 3P but not yet in a hotend (#4051):
                        # given back to the pool, as the filament wait above,
                        # and taken again once it is loaded.
                        status = printer_manager.get_status(printer_id)
                        unloaded = _unloaded_rack_slots(status, item)
                        if unloaded:
                            waiting_reason = _not_loaded_reason(status, unloaded, printer.name if printer else "")
                            item.printer_id = None
                            drop_printer_resolved(item)
                            item.waiting_reason = waiting_reason
                            await db.commit()
                            if reason_before != waiting_reason:
                                try:
                                    await notification_service.on_queue_job_waiting(
                                        job_name=await self._get_job_name(db, item),
                                        target_model=item.target_model or "",
                                        waiting_reason=waiting_reason,
                                        db=db,
                                        printer_id=None,
                                        filaments=self._tray_filaments(printer_id, unloaded),
                                    )
                                except Exception as e:
                                    logger.debug("Waiting notification failed for item %s: %s", item.id, e)
                            skip_reasons["filament_not_loaded"] = skip_reasons.get("filament_not_loaded", 0) + 1
                            continue

                        # Announced only once the mapping and the creator's
                        # filament rules let it stay, and with loaded filament
                        # first (#3587) its filament: a job given back above
                        # would be assigned, and announced, again on every
                        # pass, and the notification has no de-duplication.
                        await notification_service.on_queue_job_assigned(
                            job_name=await self._get_job_name(db, item),
                            printer_id=printer_id,
                            printer_name=printer.name if printer else "Unknown",
                            target_model=item.target_model,
                            db=db,
                        )

                        # Filament-deficit pre-dispatch check (#1496).
                        if not filament_first and await self._block_on_filament_deficit(db, item):
                            continue

                        # Unmatched-filament pre-dispatch check (#2799). Model-based
                        # selection already filters on filament type, so this is a
                        # backstop for an AMS that changed between assignment and
                        # dispatch, and for a type loaded on the wrong nozzle.
                        # The assignment made above is released with the hold —
                        # this item asked for a model, not this printer.
                        if not filament_first and await self._block_on_unmatched_filament(
                            db, item, release_assignment=True, previous_reason=reason_before
                        ):
                            continue

                        # As for a pinned job: drying stops once the print is
                        # decided, unless it may run through it.
                        if self._drying_in_progress.get(
                            printer_id
                        ) and not await self._drying_may_continue_through_print(db, printer_id):
                            await self._stop_drying(printer_id)

                        _claim_library_row(item)
                        dispatch_ids.append(item.id)
                        claim_printer(printer_id)

                        # SJF starvation guard: mark items that were jumped
                        if sjf_enabled and (item_time := ordered_by) is not None:
                            for other in items:
                                if (
                                    other.id != item.id
                                    and other.id not in dispatch_ids
                                    and other.status == "pending"
                                    and _could_take_printer(other, printer_id, item.target_model)
                                    and not other.been_jumped
                                    and other.position < item.position
                                    and ((other_time := _sjf_print_time(other)) is None or other_time > item_time)
                                ):
                                    other.been_jumped = True
                            await db.commit()

            await self._settle_wait_notices(db, items, set(dispatch_ids), reasons_before)
            # Committed with the selections below.
            wait_notices_written = await self._save_wait_notices(db)

            # Log the decisions BEFORE dispatching. The dispatch below blocks for
            # as long as the slowest upload takes (minutes on a big 3MF), and a
            # skip summary that only lands after the transfers have finished is
            # useless for working out why an item did not go out.
            if skip_reasons:
                logger.info("Queue skip summary: %s", skip_reasons)
            for pid in sorted(busy_printers):
                reason = busy_reasons.get(pid, "no reason recorded")
                if pid in claimed_printers:
                    logger.info("Queue: printer %d reserved — %s", pid, reason)
                    continue
                # The three live fields stay, because they are what someone
                # reading a bundle wants next -- but they are labelled as read
                # now, not as the state the decision was made on, which is what
                # made the old line contradict itself.
                state = printer_manager.get_status(pid)
                logger.info(
                    "Queue: printer %d unavailable — %s (now: connected=%s, state=%s, awaiting_plate_clear=%s)",
                    pid,
                    reason,
                    printer_manager.is_connected(pid),
                    state.state if state else "NO_STATUS",
                    printer_manager.is_awaiting_plate_clear(pid),
                )

            # Keep-warm is a comfort feature; dispatch is not. It sits between
            # selection and `_launch_uploads`, so anything raising here would
            # discard this tick's selections — computed AMS mappings and all —
            # and, on a persistent fault, stop the queue dispatching entirely.
            # Same reasoning as the deficit check's guard below: never let an
            # auxiliary check wedge the queue. The bed simply stays wherever it
            # was, and the next tick tries again.
            try:
                await self._apply_keep_warm(
                    db, items, dispatch_ids, busy_printers - backoff_printers - reserved_printers, require_plate_clear
                )
            except Exception as e:
                logger.warning("Keep-warm pass failed, continuing with dispatch: %s", e, exc_info=True)

            # Read the concurrency limit BEFORE the commit below, not inside
            # _dispatch_selected(). A SELECT on this session after the commit
            # implicitly opens a fresh transaction that nothing then closes, and
            # it would stay open for the whole dispatch — minutes of "idle in
            # transaction" on Postgres (pinned MVCC snapshot, vacuum blocked),
            # and on SQLite a pinned WAL read snapshot that stops the WAL being
            # checkpointed while every dispatch is writing to it.
            upload_limit = max(1, await self._get_int_setting(db, "queue_max_concurrent_uploads", default=4))

            # Selection is done; every decision above is recorded on `db`
            # (model-based printer assignment, computed ams_mapping). Flush it
            # before the dispatch tasks open their own sessions, or they will
            # read a row that still says printer_id=None. This also releases the
            # connection back to the pool for the duration of the dispatch.
            await db.commit()
            if wait_notices_written is not None:
                self._wait_notices.saved = wait_notices_written

            if dispatch_ids:
                item_printers = {it.id: it.printer_id for it in items}
                self._launch_uploads(dispatch_ids, item_printers, upload_limit)

            # Auto-drying: start drying on idle printers that have no pending queue items
            await self._check_auto_drying(db, items, dispatching_printers)

            # Low filament: alert on assigned spools that have crossed their
            # low-stock threshold (#2913). Runs on both paths out of this method
            # for the same reason auto-drying does — an empty queue does not mean
            # the spools in the printers stopped mattering.
            await self._check_filament_low(db)

            # Stock forecast: alert when a filament SKU reaches its reorder point or
            # is about to run out before a replenishment could arrive (#2955).
            await self._check_stock_forecast(db)

            # Keep the loop on the fast interval while any upload is in flight so
            # a slot freed mid-tick refills within seconds rather than after the
            # 30 s idle sleep (#2602). Selecting anything this pass (launched or
            # deferred because the pool was full) also counts as productive.
            return bool(dispatch_ids) or bool(self._inflight)

    def _launch_uploads(self, item_ids: list[int], item_printers: dict[int, int | None], limit: int) -> None:
        """Launch selected uploads as a refillable pool, capped at ``limit`` (#2602).

        Dispatch used to happen inline in the selection loop: ``await
        _start_print(db, item)`` per item in turn. Since ``_start_print``
        performs the FTP upload, that serialized every printer behind every
        other printer's transfer even though the printers are independent
        machines; #2555 moved it to a parallel ``asyncio.gather()``. But that
        gather was awaited before ``check_queue`` returned, so the run loop
        stayed blocked until the *slowest* upload in the batch finished — a
        513 s upload left 15 of 16 configured slots idle for 8.5 minutes on a
        93-printer farm even as other printers came free (#2602).

        Each upload now runs as an independent background task tracked in
        ``self._inflight``. check_queue excludes in-flight item_ids (still
        `pending` until their upload completes) and their printers from the
        next pass's selection, and this method launches at most
        ``limit - len(self._inflight)`` new uploads, so a freed slot refills on
        the next fast tick instead of waiting out the whole batch. The bound
        exists because the printers are independent but the host is not: each
        in-flight upload holds a thread in the FTP pool, a TLS session and a
        file handle.

        The no-overlapping-dispatch invariant the batch-await used to provide
        is now carried by the in-flight exclusion in check_queue. Everything
        else — the pending->printing CAS, the busy-printer guard (#2598), the
        per-printer hold, and each item's independent failure handling — still
        lives in ``_start_print`` and runs per task exactly as before.

        Synchronous on purpose: it registers every launched task into
        ``self._inflight`` before returning, so the next (sequential) tick sees
        an accurate in-flight count with no interleaving await.
        """
        free = limit - len(self._inflight)
        if free <= 0:
            logger.info(
                "Upload pool full (%d/%d in flight) — deferring %d item(s) to a later tick: %s",
                len(self._inflight),
                limit,
                len(item_ids),
                item_ids,
            )
            return

        to_launch = item_ids[:free]
        deferred = item_ids[free:]
        logger.info(
            "Launching %d upload(s) (pool %d/%d in flight)%s",
            len(to_launch),
            len(self._inflight),
            limit,
            f" — deferring {deferred} to a later tick" if deferred else "",
        )

        for item_id in to_launch:
            task = spawn_background_task(
                self._dispatch_one(item_id, item_printers.get(item_id)),
                name=f"queue-upload-{item_id}",
            )
            self._inflight[item_id] = (task, item_printers.get(item_id))
            # Prune on completion so the freed slot is refillable next tick.
            # spawn_background_task already logs any uncaught exception; this
            # only reclaims the pool slot (fires on success, failure, or cancel).
            task.add_done_callback(lambda _t, iid=item_id: self._inflight.pop(iid, None))

    async def _start_rfid_reads(
        self, db: AsyncSession, items: list[PrintQueueItem], busy: set[int], require_plate_clear: bool
    ) -> None:
        """Read the AMS spools loaded during a print, before a job is matched (#3131).

        With ``queue_reread_unidentified_spools`` on: on every idle, connected
        printer a waiting job could take (pinned to it, or "Any <model>" of its
        model), the slots the AMS reports as holding a spool it has not read are
        read in the background. The printer is busy while that runs, and the
        jobs are matched against the read slots afterwards. With filament
        loaded the AMS can't read: nothing is tried and the queue goes on.
        """
        if not await self._get_bool_setting(db, "queue_reread_unidentified_spools"):
            self._rfid_tried.clear()
            return
        now = datetime.now(timezone.utc)
        waiting = [it for it in items if not it.manual_start and not _scheduled_later(it, now)]
        rows = (await db.execute(select(Printer.id, Printer.model).where(Printer.is_active.is_(True)))).all()
        for printer_id, model in rows:
            client = printer_manager.get_client(printer_id)
            if client is None or not client.state.connected:
                continue
            state = client.state
            tried = self._rfid_tried.setdefault(printer_id, set())
            if state.state in _ACTIVE_PRINT_STATES:
                tried.clear()
                continue
            unread = unread_slots(state)
            # Forget the slots that have read or emptied since they were tried.
            tried &= set(unread)
            slots = [slot for slot in unread if slot not in tried]
            if (
                not slots
                or printer_id in busy
                or printer_id in self._rfid_reads
                # A drying AMS is left alone; it is read once the cycle ends.
                or (self._drying_in_progress.get(printer_id) and not self._drying_is_only_parked(printer_id))
                or not any(_could_take_printer(it, printer_id, model) for it in waiting)
                or not self._is_printer_idle(printer_id, require_plate_clear)
            ):
                continue
            logger.info(
                "AMS check on printer %s before the queue uses it: exist=%s read_done=%s reading=%s "
                "tray_now=%s, unread slots %s",
                printer_id,
                _hex(state.tray_exist_bits),
                _hex(state.tray_read_done_bits),
                _hex(state.tray_reading_bits),
                state.tray_now,
                slots,
            )
            if state.tray_now != 255:
                logger.info("Printer %s has filament loaded, the AMS can't read now; not reading", printer_id)
                continue
            if len(slots) > _RFID_MAX_SLOTS:
                logger.info(
                    "Printer %s: reading the first %d of %d unread slots, not %s",
                    printer_id,
                    _RFID_MAX_SLOTS,
                    len(slots),
                    slots[_RFID_MAX_SLOTS:],
                )
                slots = slots[:_RFID_MAX_SLOTS]
            # Tried from now on: a slot that does not read is not read again
            # before every pass. The read gives back the ones it never got to.
            tried.update(slots)
            task = spawn_background_task(
                self._run_rfid_reread(printer_id, slots),
                name=f"queue-rfid-read-{printer_id}",
            )
            self._rfid_reads[printer_id] = task
            task.add_done_callback(lambda _t, pid=printer_id: self._end_rfid_read(pid))

    async def _sleep_or_wake(self, seconds: float) -> None:
        """Sleep ``seconds``, or less if ``self._wake`` is set meanwhile (a read ended, #3131)."""
        if not self._wake.is_set():
            waiter = asyncio.ensure_future(self._wake.wait())
            sleeper = asyncio.ensure_future(asyncio.sleep(seconds))
            try:
                await asyncio.wait({waiter, sleeper}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiter.cancel()
                sleeper.cancel()
        self._wake.clear()

    def wake(self) -> None:
        """Run the next pass now instead of after the interval (#3968).

        For a change the user just made that lets a job start: a plate marked
        clear, a plate changer refilled. Otherwise the To do list says there is
        nothing left to do while the job waits up to a full interval.
        """
        self._wake.set()

    def _end_rfid_read(self, printer_id: int) -> None:
        self._rfid_reads.pop(printer_id, None)
        self._wake.set()

    async def _run_rfid_reread(self, printer_id: int, slots: list[tuple[int, int]]) -> None:
        """Read ``slots`` on ``printer_id``, then re-apply each read slot's K-profile
        and the spool's own preset over the tag's (#3514), as Re-read RFID does."""
        client = printer_manager.get_client(printer_id)
        if client is None:
            return
        from backend.app.api.routes.printers import _after_refresh

        read: list[tuple[int, int]] = []
        result = await reread_slots(
            client,
            slots,
            is_printing=lambda: client.state.state in _ACTIVE_PRINT_STATES,
            on_read=lambda ams_id, slot: read.append((ams_id, slot)),
        )
        # Awaited, not spawned as Re-read RFID does: the printer stays held
        # until each read slot has its K-profile and preset, so the job
        # cannot start before they are applied.
        # A slot the printer was never asked to read (refused, stopped, out of
        # time) is tried again on a later pass.
        tried = self._rfid_tried.get(printer_id)
        if tried is not None:
            tried.difference_update(set(slots) - set(result.sent))
        if read:
            await asyncio.gather(*(_after_refresh(printer_id, a, s, None) for a, s in read))
        logger.info(
            "AMS read on printer %s done: %d read, %d timed out%s%s",
            printer_id,
            result.read,
            result.timed_out,
            f", refused: {result.refused}" if result.refused else "",
            f", stopped: {result.stopped}" if result.stopped else "",
        )

    async def _dispatch_one(self, item_id: int, selected_printer_id: int | None = None) -> None:
        """Upload + start one queue item in its own session (pool worker, #2602).

        Its own session: pool workers run concurrently and an AsyncSession is
        not safe to share across tasks; it also keeps a slow upload from pinning
        the scheduler's session (and, on SQLite, its transaction) open for the
        transfer's duration.

        ``selected_printer_id`` is the printer this item was selected for, taken
        from the same snapshot the caller used. It exists so the preheat pin can
        be unwound on the paths that never reach the ``finally`` below — see the
        claim failure a few lines down. Optional so the direct-call tests keep
        working; when it is absent those paths simply behave as they did before.
        """
        async with async_session() as item_db:
            # Claim the row for dispatch BEFORE reading the printer snapshot or
            # touching any slow I/O (#2615). The claim is an atomic CAS on
            # (status='pending', dispatching_at IS NULL); while it's held the edit
            # routes reject reassignment (409), so printer_id can't change out from
            # under the in-flight upload and split the queue row from the
            # archive/expected-print/physical command.
            if not await self._claim_for_dispatch(item_db, item_id, selected_printer_id):
                logger.info(
                    "Queue item %s not claimable for dispatch (cancelled, removed, or already claimed) — skipping",
                    item_id,
                )
                # This return is outside the try/finally below, so the rollback
                # has to happen here. Selecting this item already handed any
                # keep-warm hold on its printer over to the preheat pin
                # (`_sweep_keep_warm`), on the promise that this dispatch would
                # unwind it. Bailing without doing so leaves the bed hot with
                # nothing tracking it: the keep-warm entry is gone, so the
                # max-duration cap no longer applies, and if this was the
                # printer's last pending item nothing else will ever turn it
                # off. Reachable whenever a cancel or delete lands between
                # selection and the claim.
                if selected_printer_id is not None:
                    self._rollback_preheat_pin(item_id, selected_printer_id)
                return
            # Seeded from the caller's snapshot so the `item vanished` return
            # below still unwinds the pin; overwritten with the row's own
            # printer_id as soon as we have it.
            item_printer_id: int | None = selected_printer_id
            try:
                item = await item_db.get(PrintQueueItem, item_id)
                if not item:
                    logger.info("Queue item %s vanished after claim — skipping", item_id)
                    return
                item_printer_id = item.printer_id
                # The pass judged the job as it loaded it, and the creator
                # could edit the feed (use_ams, the mapping, "Print anyway")
                # until the claim above, after which edits are refused (409).
                # Judged again as claimed, so such an edit can't carry the
                # job onto a filament its creator may not use (#3522). Cheap:
                # the scope and requirement memos are warm, and an
                # unrestricted creator stops at the first lookup. The claim is
                # cleared below, and the next pass holds the job.
                if scope_reason := await self._claimed_scope_violation(item_db, item):
                    logger.info(
                        "Queue item %s changed before dispatch and may not print as it now stands — %s",
                        item_id,
                        scope_reason,
                    )
                    return
                await self._start_print(item_db, item)
            finally:
                # Undo an expected-print registration whose print command never
                # went out. One choke point covers every way `_start_print` can
                # end without sending: a raised exception (a DB failure mid-
                # dispatch is the reported case), an early return, a cancel
                # winning the #1853 CAS, or `start_print()` returning False.
                # A confirmed send removes the entry itself, so this is a no-op
                # on the happy path.
                self._rollback_unconfirmed_expected_print(item_id)
                # Likewise the print user it set: the printer's next print is
                # not this item's.
                self._rollback_unconfirmed_print_user(item_id)
                # Its archive is no longer held for it (archive_work).
                self._release_held_archive(item_id)
                # Mirror the pre-#1625 background-dispatch lifecycle: a
                # reservation survives only after start_print() accepted the
                # command. Failure, cancellation, deferral, and exceptions all
                # release it here.
                await asyncio.shield(self._release_unconfirmed_budget_reservation(item_id))
                # The archive it created for a print that was never sent.
                await asyncio.shield(self._discard_unsent_new_archive(item_id))
                # Unwind preheat state (bed/chamber/airduct) if the
                # dispatch aborted before the print's own gcode took over.
                # `_start_print` clears the pin on successful `start_print()`;
                # anything still present here is by definition an aborted
                # dispatch and gets rolled back so the printer isn't left
                # heating for a job that isn't happening.
                if item_printer_id is not None:
                    self._rollback_preheat_pin(item_id, item_printer_id)
                # The cancellation flag only has meaning while this dispatch is
                # running; drop it so the set cannot grow without bound and a
                # re-queued item never inherits a stale cancellation.
                self._cancelled_dispatches.discard(item_id)
                self._preheat_notes.pop(item_id, None)
                # Release the claim on every exit. Once dispatch has finished the
                # row's status carries the lock (printing/failed/cancelled are all
                # != pending), so the token is only needed for the duration of the
                # upload. A row left pending (e.g. busy-printer deferral) becomes
                # dispatchable again on the next tick.
                await self._clear_dispatch_claim(item_db, item_id)

    @staticmethod
    async def _release_model_assignment(db: AsyncSession, item: PrintQueueItem, printer_id: int) -> bool:
        """Hand a model-matched item back to the pool so a sibling printer can take it.

        Only while it is still pending on this printer: a cancel, or a move the
        user made during the upload, stands. Returns whether the row was released.
        """
        result = cast(
            CursorResult,
            await db.execute(
                update(PrintQueueItem)
                .where(PrintQueueItem.id == item.id)
                .where(PrintQueueItem.status == "pending")
                .where(PrintQueueItem.printer_id == printer_id)
                .values(printer_id=None, error_message=None)
                .execution_options(synchronize_session=False)
            ),
        )
        await db.commit()
        return result.rowcount > 0

    async def _requeue_after_upload_refused(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        printer: Printer,
        error_msg: str,
        toast_uid: int | None,
        kind: FtpFailureKind,
    ) -> None:
        """Put an item back in the queue after its file never reached the printer (#3210).

        The printer goes into `_upload_backoff`, which keeps every item away
        from it until the window ends. The window grows with each refusal in a
        row; see ``_upload_backoff_seconds``.

        An item pinned to this printer keeps it, waits there, and is the one
        that knocks again. An item for "Any <model>" goes back to the pool
        instead, so another printer of the model can take it (#3409). Only the
        assignment goes: the next model assignment drops whatever on the row
        was worked out for one printer, as it does for every model job.

        The first refusal in a run sends the one "Job waiting" notification,
        and a later one only if it asks for something else (a card after a
        dropped connection). It cannot wait for the hold the way it used to: a
        released item is not held on this printer, so nothing would say why
        it stopped. A job cancelled or moved during the upload sends none.

        `dispatch_attempts` is not charged: that budget bounds a printer that
        takes the file and then never starts, which this is not.
        """
        refusals = self._upload_refusals.get(printer.id, 0) + 1
        self._upload_refusals[printer.id] = refusals
        self._upload_refusal_kind[printer.id] = kind
        backoff = _upload_backoff_seconds(refusals)
        self._upload_backoff[printer.id] = time.monotonic() + backoff
        released = False
        if item.target_model:
            released = await self._release_model_assignment(db, item, printer.id)
        elif item.error_message:
            # The row is still `pending` -- it only moves to `printing` after a
            # successful upload -- so there is no status to write back. Writing
            # one anyway would undo a cancel that landed during the upload.
            item.error_message = None
            await db.commit()
        logger.warning(
            "Queue item %s: upload to printer %s (%s) never reached it — %s Kept in the queue%s; "
            "refusal %d in a row, so the printer is out of dispatch for %ds.",
            item.id,
            printer.id,
            printer.name,
            error_msg,
            " and returned to the pool" if released else "",
            refusals,
            backoff,
        )
        reason = _refused_upload_hold_reason(printer.name or f"printer {printer.id}", kind)
        if self._upload_refusal_notified.get(printer.id) != reason and await self._still_waiting_on(
            db, item.id, None if released else printer.id
        ):
            self._upload_refusal_notified[printer.id] = reason
            try:
                await notification_service.on_queue_job_waiting(
                    job_name=await self._get_job_name(db, item),
                    target_model=item.target_model or printer.model or "",
                    waiting_reason=reason,
                    db=db,
                    printer_id=printer.id,
                )
            except Exception as e:
                # The job is safe in the queue either way.
                logger.debug("Waiting notification failed for item %s: %s", item.id, e)
        try:
            # Closes the dispatch toast for this attempt. Without it the toast
            # keeps spinning on an upload that has ended.
            await ws_manager.send_queue_item_failed(
                user_id=toast_uid,
                queue_item_id=item.id,
                printer_id=printer.id,
                reason="upload_failed",
            )
        except Exception:
            pass  # toast is best-effort

    @staticmethod
    async def _still_waiting_on(db: AsyncSession, item_id: int, printer_id: int | None) -> bool:
        """Whether the item is still pending, on *printer_id* (None: unassigned)."""
        row = (
            await db.execute(
                select(PrintQueueItem.status, PrintQueueItem.printer_id).where(PrintQueueItem.id == item_id)
            )
        ).one_or_none()
        return row is not None and row.status == "pending" and row.printer_id == printer_id

    def _rollback_unconfirmed_print_user(self, item_id: int) -> None:
        printer_id = self._unconfirmed_print_user.pop(item_id, None)
        if printer_id is not None:
            printer_manager.clear_current_print_user_for_item(printer_id, item_id)

    def _forget_unstarted_print(
        self, item_id: int, *, unless_printing: bool, keep_expected: bool = False, keep_print_user: bool = False
    ) -> None:
        """Withdraw the expected print and print user of a sent print that never started.

        Both tell the rest of Bambuddy that the printer's next print is this
        item's: left behind, a print started by hand later is taken for it.
        With ``unless_printing``, a printer that is printing after all keeps
        them, as that print is most likely this one starting late.

        ``keep_expected`` withdraws only the print user, which vouches for any
        print on the printer. The expected print names this item's file, so a
        late start of it is still matched to its archive.

        ``keep_print_user`` withdraws only the expected print, for a failure
        that print completion closes: it reads the print user for the print
        log, then clears it itself.
        """
        sent = self._sent_unstarted_print.get(item_id)
        if sent is None:
            return
        printer_id, remote_filename, archive_id = sent
        if unless_printing:
            status = printer_manager.get_status(printer_id)
            if status is not None and status.state in _ACTIVE_PRINT_STATES:
                return
        if not keep_print_user:
            printer_manager.clear_current_print_user_for_item(printer_id, item_id)
        if keep_expected:
            return
        del self._sent_unstarted_print[item_id]
        if remote_filename is not None and archive_id is not None:
            try:
                from backend.app.main import unregister_expected_print

                unregister_expected_print(printer_id, remote_filename, archive_id)
            except Exception:
                logger.warning("Queue item %s: failed to unregister expected print", item_id)

    def _rollback_unconfirmed_expected_print(self, item_id: int) -> None:
        """Drop an expectation for a print command that was never sent.

        Best-effort and never raises: this runs in the ``finally`` of dispatch,
        where the interesting exception is usually the one already propagating.
        """
        pending = self._unconfirmed_expected_print.pop(item_id, None)
        if pending is None:
            return
        printer_id, remote_filename, archive_id = pending
        try:
            from backend.app.main import unregister_expected_print

            unregister_expected_print(printer_id, remote_filename, archive_id)
        except Exception:
            logger.warning(
                "Queue item %s: failed to unregister expected print (printer=%s, file=%s, archive=%s)",
                item_id,
                printer_id,
                remote_filename,
                archive_id,
                exc_info=True,
            )

    async def _release_unconfirmed_budget_reservation(self, item_id: int) -> None:
        """Release a queue reservation without touching the dispatch session."""
        if item_id not in self._unconfirmed_budget_reservations:
            return

        for attempt in range(1, 4):
            async with async_session() as cleanup_db:
                try:
                    await release_budget_reservation(
                        cleanup_db,
                        source_type="print_queue",
                        source_id=item_id,
                        status="released",
                    )
                    await cleanup_db.commit()
                    self._unconfirmed_budget_reservations.discard(item_id)
                    return
                except Exception as exc:
                    try:
                        await cleanup_db.rollback()
                    except Exception:
                        pass
                    if attempt == 3:
                        logger.error(
                            "Queue item %s: failed to release budget reservation after %d attempts: %s",
                            item_id,
                            attempt,
                            exc,
                        )
                        return
                    await asyncio.sleep(0.5 * attempt)

    @staticmethod
    def _reported_bed_target(printer_id: int) -> int | None:
        """The bed target firmware currently reports, or None if it can't be read.

        None means "no evidence", not "zero" — callers must not treat it as a
        temperature. Deliberately total: this feeds cleanup paths that run in a
        ``finally``, where a malformed status must not become the exception the
        caller sees.
        """
        try:
            state = printer_manager.get_status(printer_id)
            if state is None:
                return None
            temps = state.temperatures
            if not isinstance(temps, dict):
                return None
            return int(float(temps.get("bed_target", 0) or 0))
        except (TypeError, ValueError, AttributeError):
            return None

    def _rollback_preheat_pin(self, item_id: int, printer_id: int) -> None:
        """Unwind everything preheat set when dispatch did NOT hand off to a running print.

        Turns the bed heater off, the chamber heater off, and opens the
        airduct flap back to cooling — for whichever of those preheat
        actually applied. `_start_print` clears the pin on successful
        `start_print()`; anything still present when `_dispatch_one` exits
        is by definition an aborted dispatch and gets rolled back here.

        The bed is the one action that can be declined: if firmware has since
        been given a target other than the one we pinned, it belongs to someone
        else and is left alone. See the comment at that branch.

        Also called directly from `_dispatch_one`'s claim-failure return, which
        never reaches the ``finally``.

        Best-effort and never raises — this runs in the ``finally`` of dispatch.
        """
        pin = self._preheat_pin.pop(printer_id, set())
        pinned_bed = self._preheat_pin_bed.pop(printer_id, None)
        if not pin:
            return
        client = printer_manager.get_client(printer_id)
        if client is None:
            logger.info(
                "Dispatch item %s (printer %d): preheat rollback skipped — no client",
                item_id,
                printer_id,
            )
            return
        if "bed" in pin:
            # Only undo our own target. If firmware reports something else, the
            # user or another writer owns the bed now and zeroing it would
            # clobber their choice -- the same guard `_release_keep_warm`
            # applies to a keep-warm hold.
            #
            # Every uncertain case switches the bed off rather than leaving it:
            # no recorded target (a pin written before this bookkeeping, or a
            # setter that raised after pinning) and an unreadable status both
            # fall through. A bed left hot with no owner is the worse failure,
            # and this runs in a `finally` where raising would mask the real
            # exception.
            cur_bed_target = self._reported_bed_target(printer_id) if pinned_bed is not None else None
            if cur_bed_target is not None and cur_bed_target != pinned_bed:
                logger.info(
                    "Dispatch item %s (printer %d): rollback skipped bed → 0 (firmware target %d != pinned %d)",
                    item_id,
                    printer_id,
                    cur_bed_target,
                    pinned_bed,
                )
            else:
                try:
                    client.set_bed_temperature(0)
                except Exception as exc:
                    logger.warning("Dispatch item %s: rollback bed → 0 failed: %s", item_id, exc)
        if "chamber" in pin:
            try:
                client.set_chamber_temperature(0)
            except Exception as exc:
                logger.warning("Dispatch item %s: rollback chamber → 0 failed: %s", item_id, exc)
        if "airduct" in pin:
            try:
                client.set_airduct_mode("cooling")
            except Exception as exc:
                logger.warning("Dispatch item %s: rollback airduct → cooling failed: %s", item_id, exc)
        logger.info(
            "Dispatch item %s (printer %d): preheat rollback → %s",
            item_id,
            printer_id,
            sorted(pin),
        )

    async def _claim_for_dispatch(self, db: AsyncSession, item_id: int, printer_id: int | None = None) -> bool:
        """Atomically stamp ``dispatching_at`` on a still-pending, unclaimed row.

        Returns True if this call won the claim, False if the row was already
        claimed, no longer pending (cancelled mid-tick), or removed. The CAS is
        the load-bearing guard against reassign-during-dispatch (#2615).
        ``printer_id`` is the printer the item was selected for: a row moved to
        another printer since is not claimed, and the next pass selects it for
        that one."""
        query = (
            update(PrintQueueItem)
            .where(PrintQueueItem.id == item_id)
            .where(PrintQueueItem.status == "pending")
            .where(PrintQueueItem.dispatching_at.is_(None))
        )
        if printer_id is not None:
            query = query.where(PrintQueueItem.printer_id == printer_id)
        res = await db.execute(query.values(dispatching_at=datetime.now(timezone.utc)))
        await db.commit()
        return res.rowcount > 0

    async def _clear_dispatch_claim(self, db: AsyncSession, item_id: int) -> None:
        """Clear the dispatch claim (#2615). Best-effort: a failure here must not
        mask the dispatch outcome.

        Retried, because the failure mode in practice is transient and narrow: a
        database that is momentarily unreachable — PostgreSQL out of connection
        slots is the observed case — refuses this write for a second or two while
        the dispatch that just ended is still holding the row out of the selection
        query. One attempt was enough to wedge the item; a couple of spaced
        attempts clear it. Each attempt rolls back first, since a failed write
        leaves the session needing it before it can be reused.

        If every attempt fails, ``_clear_stale_dispatch_claims`` picks the row up
        on the next quiet tick.
        """
        for attempt in range(1, 4):
            try:
                await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(dispatching_at=None))
                await db.commit()
                return
            except Exception as exc:
                try:
                    await db.rollback()
                except Exception:
                    pass
                if attempt == 3:
                    logger.warning(
                        "Queue item %s: failed to clear dispatch claim after %d attempts: %s "
                        "— a later quiet tick will release it",
                        item_id,
                        attempt,
                        exc,
                    )
                    return
                await asyncio.sleep(0.5 * attempt)

    async def _printers_for_model(
        self,
        db: AsyncSession,
        model: str,
        target_location: str | None = None,
        printer_scope: PrinterScope = ALL_PRINTERS,
    ) -> list[Printer]:
        """Active printers of *model*, optionally narrowed to one location.

        Shared by the matcher and by the smart-plug wake step (#2786) so both
        answer "which printers can this job run on" from one query — a job can
        only be woken onto a printer the matcher would also have considered.
        ``printer_scope`` is the job creator's (#1727).

        In the order of Settings > Queue > printer order (#2915), fewest print
        hours first by default (#3480): both take the first printer that
        fits, so an "Any" job goes to the least worn machine and a farm's jobs
        spread by wear instead of all landing on the lowest id. The hours are
        the maintenance counter's (runtime plus the baseline offset), which
        counts every print, wherever it was started. Ties (printers still at
        zero) go by id, so the order is stable.
        """
        normalized_model = normalize_printer_model(model) or model
        query = (
            select(Printer)
            .where(func.lower(Printer.model) == normalized_model.lower())
            .where(Printer.is_active == True)  # noqa: E712
        )
        if target_location:
            query = query.where(Printer.location == target_location)
        if (clause := printer_scope.where_strict(Printer.id)) is not None:
            query = query.where(clause)
        result = await db.execute(query)
        printers = list(result.scalars().all())
        order = await self._get_model_dispatch_order(db)
        last_finished: dict[int, datetime] | None = None
        if order == "least_recently_used" and printers:
            last_finished = await self._last_finished_by_printer(db, [p.id for p in printers])
        return _order_printers(printers, order, last_finished)

    async def _get_model_dispatch_order(self, db: AsyncSession) -> str:
        """The order setting (#2915); anything unknown reads as the default."""
        result = await db.execute(select(Settings).where(Settings.key == "model_dispatch_order"))
        setting = result.scalar_one_or_none()
        value = (setting.value if setting else "") or ""
        return value if value in ("most_hours", "least_recently_used", "priority") else "fewest_hours"

    async def _last_finished_by_printer(self, db: AsyncSession, printer_ids: list[int]) -> dict[int, datetime]:
        """When each printer last finished a print, from the Print Log; none for one that never has."""
        from backend.app.models.print_log import PrintLogEntry

        result = await db.execute(
            select(PrintLogEntry.printer_id, func.max(PrintLogEntry.completed_at))
            .where(PrintLogEntry.printer_id.in_(printer_ids), PrintLogEntry.completed_at.is_not(None))
            .group_by(PrintLogEntry.printer_id)
        )
        return {
            printer_id: finished
            for printer_id, finished in result.all()
            if printer_id is not None and finished is not None
        }

    async def _wakeable_printer_ids(self, db: AsyncSession) -> set[int]:
        """Printer IDs that at least one enabled ``auto_on`` plug can power on.

        Read once per queue check rather than per printer: it decides both
        whether the wake step has anything to do and how an offline printer is
        worded in the waiting reason — "Offline" and "offline with no Auto On
        plug" are different problems, and the second is the one the user has to
        fix themselves (#2786).
        """
        result = await db.execute(
            select(SmartPlug.printer_id)
            .where(SmartPlug.printer_id.is_not(None))
            .where(SmartPlug.enabled == True)  # noqa: E712
            .where(SmartPlug.auto_on == True)  # noqa: E712
            # Same rule as _auto_on_plugs: an MQTT plug cannot power a printer on (#3583).
            .where(SmartPlug.plug_type != "mqtt")
        )
        return {pid for (pid,) in result.all() if pid is not None}

    def _wake_recently_failed(self, printer_id: int) -> bool:
        """True while this printer's failed power-on is still cooling off (#2786)."""
        deadline = self._wake_failures.get(printer_id)
        if deadline is None:
            return False
        if time.monotonic() >= deadline:
            del self._wake_failures[printer_id]
            return False
        return True

    async def _wake_printer_for_model(
        self,
        db: AsyncSession,
        candidates: list[_ModelCandidate],
        target_location: str | None,
        exclude_ids: set[int],
        wakeable_ids: set[int],
        require_plate_clear: bool,
        printer_scope: PrinterScope = ALL_PRINTERS,
    ) -> tuple[int | None, int | None]:
        """Power on one offline printer a model-based item could run on (#2786).

        The fixed-printer branch has powered a printer on since smart plugs
        existed. The model-based branch never could: its matcher drops an
        offline printer into the "Offline:" waiting reason and nothing looks at
        its plugs, so a class-targeted job with every matching printer switched
        off sat pending forever. The reporter's log is the controlled
        experiment — the same item, same plug, same Auto On setting, dispatched
        the moment they edited it onto a specific printer.

        Returns ``(woken_id, attempted_id)``. ``attempted_id`` is set whenever a
        power-on was actually tried, so the caller can tell "nothing here was
        wakeable" (both None — cheap, other items may still find something)
        from "we tried and it did not come up" (only ``attempted_id`` — the
        boot timeout has already been spent).

        A printer whose last known trays cannot satisfy the job is passed over
        rather than woken (#2876): the colours are readable while it is off, so
        switching a farm on one machine at a time to discover them wakes
        printers that could never have taken the job.
        A printer whose last known nozzle cannot print the file is passed over
        the same way (#3536).

        Deliberately does NOT go on to match the job once a printer is up: AMS
        trays arrive with the first status push after connect, so a filament
        check against a printer that booted seconds ago can reject the printer
        we just woke. The next queue pass matches it with live state.

        At most one printer per pass. Each wake blocks the queue loop for the
        boot wait, and a queue of ten class-targeted jobs must not switch on
        ten printers inside one check.
        """
        for candidate in candidates:
            if not candidate.target_model:
                continue
            required_types, filament_overrides = _filament_constraints(candidate)
            printers = await self._printers_for_model(db, candidate.target_model, target_location, printer_scope)
            # Fewest print hours first, as the matcher picks (#3480).
            for printer in printers:
                if printer.id in exclude_ids or printer.id not in wakeable_ids:
                    continue
                if printer_manager.is_connected(printer.id):
                    continue
                if printer.id in self._plate_changer_empty:
                    # Waking it buys nothing: its plate changer has no plate left (#3575).
                    logger.info(
                        "Not powering on printer %s for a %s job: its plate changer is empty",
                        printer.id,
                        candidate.target_model,
                    )
                    continue
                if self._wake_recently_failed(printer.id):
                    # Its plug did not bring it back a moment ago. Move on to a
                    # sibling instead of spending this pass — and every pass —
                    # on the same printer.
                    continue
                if _plate_clear_holds(printer.id, require_plate_clear):
                    # Waking this one buys nothing: it would boot into IDLE and
                    # then be held by the plate-clear gate, which is exactly
                    # what the reporter's log shows happening for 80 minutes
                    # after a fixed-printer wake. The flag is Bambuddy-side and
                    # persisted, so it is readable while the printer is off.
                    logger.info(
                        "Not powering on printer %s for a %s job: it is awaiting plate-clear acknowledgment",
                        printer.id,
                        candidate.target_model,
                    )
                    continue

                # #3536: the matcher rejects a printer whose nozzle cannot print
                # the file, so waking one only spends this pass's single wake and
                # the boot wait. A powered-off printer keeps its last status, so
                # the nozzle is readable here. Fail-safe: no status or no reported
                # nozzle means "fits" (None) and the printer is woken as before.
                label = _wrong_nozzle_label(
                    printer.name,
                    printer_manager.get_status(printer.id),
                    candidate.sliced_nozzle,
                    candidate.extruder_nozzles,
                    candidate.extruder_flows,
                )
                if label:
                    logger.info(
                        "Not powering on printer %s for a %s job: its nozzle cannot print the file (%s)",
                        printer.id,
                        candidate.target_model,
                        label,
                    )
                    continue

                shortfall = self._cached_filament_shortfall(
                    printer.id, required_types, filament_overrides, external_only=candidate.external_spool_only
                )
                if shortfall:
                    logger.info(
                        "Not powering on printer %s for a %s job: last known filament cannot satisfy it (needs %s)",
                        printer.id,
                        candidate.target_model,
                        ", ".join(shortfall),
                    )
                    continue

                plugs = await self._get_smart_plugs(db, printer.id)
                auto_on_plugs = self._auto_on_plugs(plugs)
                if not auto_on_plugs:
                    # wakeable_ids said otherwise — the plug changed under us
                    # mid-pass. Nothing to do but move on.
                    continue

                logger.info(
                    "No %s printer available for a queued job; powering on offline printer %s via smart plug(s)",
                    candidate.target_model,
                    printer.id,
                )
                primary_plug = self._pick_power_plug(auto_on_plugs)
                if not await self._power_on_and_wait(primary_plug, printer.id, db):
                    logger.warning(
                        "Could not power on printer %s via smart plug; not trying it again for %ss",
                        printer.id,
                        self._wake_failure_cooloff,
                    )
                    self._wake_failures[printer.id] = time.monotonic() + self._wake_failure_cooloff
                    return None, printer.id

                for extra_plug in [p for p in auto_on_plugs if p.id != primary_plug.id]:
                    try:
                        service = await smart_plug_manager.get_service_for_plug(extra_plug, db)
                        if await service.turn_on(extra_plug):
                            await publish_plug_state(
                                extra_plug.id,
                                extra_plug.name,
                                extra_plug.printer_id,
                                on=True,
                                ha_entity_id=extra_plug.ha_entity_id,
                            )
                        logger.info("Also powered on plug '%s' for printer %s", extra_plug.name, printer.id)
                    except Exception as e:
                        logger.warning("Failed to power on extra plug '%s': %s", extra_plug.name, e)
                return printer.id, printer.id
        return None, None

    async def _find_idle_printer_for_model(
        self,
        db: AsyncSession,
        model: str,
        exclude_ids: set[int],
        required_filament_types: list[str] | None = None,
        target_location: str | None = None,
        filament_overrides: list[dict] | None = None,
        require_plate_clear: bool = True,
        wakeable_ids: set[int] | None = None,
        printer_scope: PrinterScope = ALL_PRINTERS,
        is_short: Callable[[int], Awaitable[bool]] | None = None,
        drying_ids: set[int] | None = None,
        unmatched_on: Callable[[int], Awaitable[list[str]]] | None = None,
        refused_uploads: Mapping[int, FtpFailureKind | None] | None = None,
        sliced_nozzle: float | None = None,
        extruder_nozzles: dict[int, float] | None = None,
        external_only: bool = False,
        extruder_flows: dict[int, str] | None = None,
        holds_out: dict[int, list[TodoFilament]] | None = None,
        unmatched_todo: Callable[[int], list[TodoFilament]] | None = None,
        unmatched_requirements: Callable[[int], list[dict]] | None = None,
        short_is_missing: bool = False,
        missing_filaments: dict[int, list[NotificationFilament]] | None = None,
        short_filaments: Callable[[int], Awaitable[list[TodoFilament]]] | None = None,
        short_text: Callable[[int], Awaitable[str]] | None = None,
        out_of_stock: list[str] | None = None,
        failed_ids: set[int] | None = None,
        printing_ids: set[int] | None = None,
        not_loaded_on: Callable[[int], Awaitable[bool]] | None = None,
    ) -> tuple[int | None, str | None]:
        """Find an idle, connected printer matching the model with compatible filaments.

        Args:
            db: Database session
            model: Printer model to match (e.g., "X1C", "P1S")
            exclude_ids: Printer IDs to exclude (already busy)
            required_filament_types: Optional list of filament types needed (e.g., ["PLA", "PETG"])
                                     If provided, only printers with all required types loaded will match.
            target_location: Optional location filter. If provided, only printers in this location are considered.
            filament_overrides: Optional list of override dicts. Each entry may include
                                 ``force_color_match: true`` to require an exact type+color match
                                 on the printer for that slot. Without the flag the existing
                                 colour-preference logic applies.
            wakeable_ids: Printers a smart plug can power on (#2786). Only changes how an
                          offline printer is worded: one Bambuddy will switch on reads
                          differently from one the user has to go and switch on themselves.
            is_short: Says whether a printer's spools are too light for the job (#3137).
                      A printer it flags is passed over while another eligible one
                      is not. When every eligible printer is short, the first is
                      returned all the same, so the deficit gate holds the job there
                      and "Print Anyway" still has a printer to print on.
            drying_ids: Excluded printers held by a drying cycle; named "(drying)"
                        in the reason, as a pinned job's wait is.
            unmatched_on: Names the filaments the slot matcher would leave without a
                          tray on a printer (#3280). A printer it names any for is
                          passed over like one missing a filament type: the checks
                          above only ask whether each type and forced colour is
                          loaded somewhere, not on the right nozzle or once per slot.
            refused_uploads: Excluded printers out of dispatch after a refused upload,
                             with why (#3409). Each is named with the reason its own
                             queue rows show, not as "Busy".
            sliced_nozzle: Nozzle diameter the file was sliced for (#3536). A printer
                           without that nozzle is passed over; None (unknown) passes
                           every printer, as before.
            extruder_nozzles: The size per MQTT extruder the plate prints with (#3814).
                              A printer whose nozzle on such a side is another size
                              is passed over too; None passes every printer.
            external_only: Only the printer's external spools count (#4128): one that has
                           the filament in its AMS alone is passed over like one
                           without it.
            extruder_flows: The flow per MQTT extruder the plate prints with (#4152),
                            checked the same way.
            holds_out: Filled with the filaments each printer lacks, by printer id, when
                       the answer is a filament wait (#3615). Nothing else changes.
            unmatched_todo: The structured form of what ``unmatched_on`` names (#3615).
            unmatched_requirements: The requirement dicts behind what ``unmatched_on``
                                    names, for ``missing_filaments`` (#3641).
            short_is_missing: "Loaded filament first" (#3587). A printer ``is_short`` flags
                              is treated like one missing the filament: named in the
                              reason and never returned as the fallback, so the job
                              waits for a refill instead of being staged there.
            missing_filaments: A dict the caller owns. What each printer the reason names
                               for filament lacks, by printer id, as notification
                               filaments (#3641). Filled where ``holds_out`` is: a
                               printer passed over for filament that the reason
                               leaves out (a colour mismatch behind a "Busy") is not
                               in it.
            short_filaments: The structured form of what ``is_short`` finds short on a
                             printer, read only for a printer that is (#3587, #3615).
            short_text: The same spools as the reason names them behind the printer
                        (#4033), "PLA Red in A1 (40 g left, needs 120 g)".
            out_of_stock: Out parameter (#3590). Receives the bare text of each forced
                          filament the reason marks with ``_NO_STOCK_SUFFIX``.
            failed_ids: Printers whose last print failed, for a job set to "Only if the
                        previous print succeeded" (#3965). One that is not printing
                        is named "Last print failed" and never returned, held for
                        filament or woken, whatever else keeps it from the job: a
                        plate to confirm, a sensor, drying (#4021). One that is
                        printing stays "Busy", as the print it runs becomes its
                        last. When nothing else is in the way the reason is
                        ``MODEL_GATE_WAIT_REASON``.
            printing_ids: Printers a print runs or is being started on (#4021): a
                          queue job printing, claimed this pass, an upload in
                          flight. A printer that reports a print running counts too.

        Returns:
            Tuple of (printer_id, waiting_reason):
            - (printer_id, None) if a matching printer was found
            - (None, reason) if no printer is available, with explanation
        """
        normalized_model = normalize_printer_model(model) or model
        printers = await self._printers_for_model(db, model, target_location, printer_scope)

        location_suffix = f" in {target_location}" if target_location else ""
        if not printers:
            return None, f"No active {normalized_model} printers{location_suffix} configured"

        # Separate force-matched overrides from preference-only overrides
        force_overrides = [o for o in (filament_overrides or []) if o.get("force_color_match")]
        pref_overrides = [o for o in (filament_overrides or []) if not o.get("force_color_match")]

        where = ON_EXTERNAL_SPOOL if external_only else ""

        # Track reasons for skipping printers
        printers_busy = []
        # Printers out of dispatch after a refused upload, worded as the
        # printer's own queue rows word it: "Busy" would read as printing (#3409).
        printers_refused: list[str] = []
        printers_offline = []
        printers_offline_no_plug = []
        # (printer id, name, what it lacks). A printer in short_ids lacks nothing:
        # its entry names its short spools instead.
        printers_missing_filament: list[tuple[int, str, list[str]]] = []
        # The same entries as filaments, by printer id (#3615).
        missing_todo: dict[int, list[TodoFilament]] = {}

        printers_wrong_nozzle: list[str] = []
        # Whether a printer was held back for its nozzle's flow alone (#4152):
        # the wait reason then names the flow.
        wrong_flow = False
        # Plate changers with no plate left (#3575): out of dispatch until refilled.
        printers_plate_empty: list[str] = []
        # Printers that say their card slot is empty (#3993): no upload can reach them.
        printers_no_card: list[str] = []
        # Idle or switched off with a failed last print, for a job that needs it passed (#3965).
        printers_failed: list[str] = []
        candidates: list[tuple[int, int]] = []  # (printer_id, color_match_count)
        names_by_id = {p.id: p.name for p in printers}
        # The first eligible printer that is short on filament, kept in case
        # every eligible printer is (#3137).
        short_fallback: int | None = None
        # A P3C whose filament is still to be loaded into a hotend (#4051):
        # taken only when no other printer can print the job now.
        not_loaded_fallback: int | None = None
        # Printers that are only short on filament (#3587): in the list as well (#3615).
        short_ids: set[int] = set()

        # What each printer passed over for filament lacks, as notification
        # filaments; handed out only for the printers the reason names (#3641).
        missing_notice: dict[int, list[NotificationFilament]] = {}

        def publish_notice(printer_ids: Iterable[int]) -> None:
            if missing_filaments is not None:
                missing_filaments.update({pid: missing_notice[pid] for pid in printer_ids if pid in missing_notice})

        # Forced override(s) behind each missing-colour text, so the no-stock
        # suffix lands on the exact entry of the exact override (#3590).
        entry_overrides: dict[str, list[dict]] = {}

        def note_entry(text: str, override: dict) -> None:
            known = entry_overrides.setdefault(text, [])
            if not any(o is override for o in known):
                known.append(override)

        def note_missing(printer_id: int, filaments: list[NotificationFilament]) -> None:
            missing_notice[printer_id] = filaments

        def force_misses(printer_id: int) -> tuple[list[str], list[TodoFilament]]:
            pairs = self._missing_force_color_pairs(printer_id, force_overrides, external_only=external_only)
            for text, override in pairs:
                note_entry(text, override)
            if pairs:
                note_missing(printer_id, _override_filaments([override for _, override in pairs]))
            # The structured form comes from the overrides behind the texts, not from parsing them (#3615).
            return [text for text, _ in pairs], [todo_filament_from_requirement(o) for _, o in pairs]

        def flag_no_stock(names: set[str], marked: set[TodoFilament]) -> None:
            # The filaments of the entries the text marks "none left", on the printers it lists them for (#3615).
            if not marked:
                return
            for pid, pname in names_by_id.items():
                if pname in names and pid in missing_todo:
                    missing_todo[pid] = [replace(f, no_stock=True) if f in marked else f for f in missing_todo[pid]]

        async def note_short(printer_id: int, printer_name: str) -> None:
            """Name a printer whose spools are too short in the reason, and record them for the list."""
            spools = await short_text(printer_id) if short_text else ""
            printers_missing_filament.append((printer_id, printer_name, [spools] if spools else []))
            short_ids.add(printer_id)
            missing_todo[printer_id] = await short_filaments(printer_id) if short_filaments else []
            note_missing(printer_id, self._short_notice_filaments(printer_id, missing_todo[printer_id]))

        async def short_while_taken(printer_id: int, printer_name: str) -> bool:
            """Name a busy or claimed printer whose spools are too short, next to its "Busy" (#3964).

            "Busy" alone says the job starts once the printer is free, which a
            short spool would then hold again. Only with Loaded filament first
            on, as for an idle printer, and only where the job's types are
            loaded: a printer that lacks one may be given it before it is free.
            """
            if not short_is_missing or is_short is None:
                return False
            if required_filament_types and self._get_missing_filament_types(
                printer_id, required_filament_types, external_only=external_only
            ):
                return False
            if not await is_short(printer_id):
                return False
            await note_short(printer_id, printer_name)
            return True

        for printer in printers:
            # #3536: the pick ignored the nozzle, so a job sliced for 0.6 mm went to a
            # 0.4 mm printer and the #1899 guard then failed it in _start_print instead
            # of trying another printer. Fail-safe: no diameter or no reported nozzle
            # fits (_wrong_nozzle_label returns None). Checked first on purpose: a
            # wrong-nozzle printer that is busy, excluded or offline must not read as
            # "Busy"/"Offline", which would hold the job silently forever.
            nozzle_status = printer_manager.get_status(printer.id)
            wrong_nozzle = _wrong_nozzle_label(
                printer.name, nozzle_status, sliced_nozzle, extruder_nozzles, extruder_flows
            )
            if wrong_nozzle:
                printers_wrong_nozzle.append(wrong_nozzle)
                if _wrong_nozzle_label(printer.name, nozzle_status, sliced_nozzle, extruder_nozzles) is None:
                    wrong_flow = True
                continue
            if failed_ids and printer.id in failed_ids and not _print_running(printer.id, printing_ids):
                # Its failed last print holds it, whatever is loaded and whatever
                # else keeps it from the job (#3965, #4021): a filament wait would
                # be asked for and then refused by the gate, and switching it on
                # would only wake it to be refused.
                printers_failed.append(printer.name)
                continue
            # Out of plates or without a card, a printer with a short spool is
            # named for it too, as a busy one is (#4020): refilled, it would
            # only hold the job again.
            if printer.id in self._plate_changer_empty:
                await short_while_taken(printer.id, printer.name)
                printers_plate_empty.append(printer.name)
                continue
            if printer.id in self._no_sd_card:
                await short_while_taken(printer.id, printer.name)
                printers_no_card.append(printer.name)
                continue
            if printer.id in exclude_ids and refused_uploads and printer.id in refused_uploads:
                printers_refused.append(_refused_upload_hold_reason(printer.name, refused_uploads[printer.id]))
                continue
            if printer.id in exclude_ids:
                # Printer is already claimed by another job in this scheduling run.
                # For force-color jobs, still check if the color would match — if not,
                # report it as a color mismatch rather than plain "Busy" so the user
                # knows the job needs a filament change, not just to wait for availability.
                if force_overrides and not pref_overrides:
                    missing_colors, missing_colors_todo = force_misses(printer.id)
                    if missing_colors:
                        printers_missing_filament.append((printer.id, printer.name, missing_colors))
                        missing_todo[printer.id] = missing_colors_todo
                        continue
                await short_while_taken(printer.id, printer.name)
                printers_busy.append(f"{printer.name} (drying)" if printer.id in (drying_ids or ()) else printer.name)
                continue

            is_connected = printer_manager.is_connected(printer.id)
            is_idle = self._is_printer_idle(printer.id, require_plate_clear) if is_connected else False

            if not is_connected:
                # An offline printer whose last known filament cannot run this
                # job is reported as needing filament rather than as offline
                # (#2876). It is also the printer the smart-plug step will now
                # decline to switch on, and "Offline:" on its own would leave
                # that decision looking like nothing happening at all.
                shortfall_overrides: list[dict] = []
                shortfall_entries = self._cached_filament_shortfall_entries(
                    printer.id,
                    required_filament_types,
                    filament_overrides,
                    note_entry,
                    shortfall_overrides,
                    external_only=external_only,
                )
                shortfall = [text for text, _ in shortfall_entries]
                if shortfall:
                    printers_missing_filament.append((printer.id, printer.name, shortfall))
                    missing_todo[printer.id] = [f for _, f in shortfall_entries]
                    note_missing(printer.id, _override_filaments(shortfall_overrides))
                elif wakeable_ids is not None and printer.id not in wakeable_ids:
                    printers_offline_no_plug.append(printer.name)
                else:
                    printers_offline.append(printer.name)
                continue

            if not is_idle:
                # Printer is currently printing.  For force-color jobs, check whether the
                # loaded color would satisfy the requirement — if not, surface it as a
                # color-mismatch reason rather than plain "Busy" so the user understands
                # that the job is waiting for a filament change, not just printer availability.
                if force_overrides and not pref_overrides:
                    missing_colors, missing_colors_todo = force_misses(printer.id)
                    if missing_colors:
                        printers_missing_filament.append((printer.id, printer.name, missing_colors))
                        missing_todo[printer.id] = missing_colors_todo
                        logger.debug(
                            "Printer %s (%s) is busy but also has wrong force-color: %s",
                            printer.id,
                            printer.name,
                            missing_colors,
                        )
                        continue
                await short_while_taken(printer.id, printer.name)
                printers_busy.append(printer.name)
                continue

            # Validate filament compatibility if required types are specified
            if required_filament_types:
                missing = self._get_missing_filament_types(
                    printer.id, required_filament_types, external_only=external_only
                )
                if missing:
                    by_type = {(o.get("type") or "").upper(): o for o in force_overrides}
                    note_missing(
                        printer.id, _override_filaments([by_type.get(t.upper(), {"type": t}) for t in missing])
                    )
                    # When force_overrides are present, enrich missing entries with color info
                    # so the "Waiting on" message includes "TYPE (color)" instead of just "TYPE"
                    if force_overrides:
                        force_color_map = {(o.get("type") or "").upper(): o for o in force_overrides}
                        missing_enriched = []
                        for t in missing:
                            forced = force_color_map.get(t.upper())
                            if forced is None:
                                missing_enriched.append(f"{t}{where}")
                                continue
                            text = f"{t} ({accepted_label(forced) or '?'}){where}"
                            note_entry(text, forced)
                            missing_enriched.append(text)
                        printers_missing_filament.append((printer.id, printer.name, missing_enriched))
                    else:
                        printers_missing_filament.append((printer.id, printer.name, [f"{t}{where}" for t in missing]))
                    missing_todo[printer.id] = _todo_for_types(missing, force_overrides, external_only)
                    logger.debug("Skipping printer %s (%s) - missing filaments: %s", printer.id, printer.name, missing)
                    continue

            # Force color match: ALL flagged slots must have an exact type+color match
            if force_overrides:
                missing_colors, missing_colors_todo = force_misses(printer.id)
                if missing_colors:
                    printers_missing_filament.append((printer.id, printer.name, missing_colors))
                    missing_todo[printer.id] = missing_colors_todo
                    logger.debug(
                        "Skipping printer %s (%s) - missing force-matched colors: %s",
                        printer.id,
                        printer.name,
                        missing_colors,
                    )
                    continue

            # The matcher has the last word: a printer it cannot map would be
            # held and given back, then chosen again on the next pass (#3280).
            if unmatched_on is not None:
                unmatched = await unmatched_on(printer.id)
                if unmatched:
                    printers_missing_filament.append((printer.id, printer.name, unmatched))
                    missing_todo[printer.id] = unmatched_todo(printer.id) if unmatched_todo is not None else []
                    if unmatched_requirements is not None:
                        note_missing(printer.id, _override_filaments(unmatched_requirements(printer.id)))
                    logger.debug(
                        "Skipping printer %s (%s) - the matcher leaves unmapped: %s",
                        printer.id,
                        printer.name,
                        unmatched,
                    )
                    continue

            if not_loaded_on is not None and await not_loaded_on(printer.id):
                if not_loaded_fallback is None:
                    not_loaded_fallback = printer.id
                logger.debug(
                    "Passing over printer %s (%s) for now - filament not yet in a hotend", printer.id, printer.name
                )
                continue

            # If preference-only overrides exist, rank by color matches (existing behaviour)
            if pref_overrides:
                color_matches = self._count_override_color_matches(
                    printer.id, pref_overrides, external_only=external_only
                )
                if color_matches > 0:
                    candidates.append((printer.id, color_matches))
                else:
                    override_colors = [f"{o.get('type', '?')} ({o.get('color', '?')}){where}" for o in pref_overrides]
                    printers_missing_filament.append((printer.id, printer.name, override_colors))
                    note_missing(printer.id, _override_filaments(pref_overrides))
                    missing_todo[printer.id] = [todo_filament_from_requirement(o) for o in pref_overrides]
                    logger.debug("Skipping printer %s (%s) - no matching override colors", printer.id, printer.name)
                    continue
            else:
                # The first eligible printer wins, which is the one with the
                # fewest print hours (#3480, see _printers_for_model), unless
                # its spools are too light for the job (#3137).
                if is_short is not None and await is_short(printer.id):
                    if short_is_missing:
                        await note_short(printer.id, printer.name)
                    elif short_fallback is None:
                        short_fallback = printer.id
                    logger.info(
                        "Model-based assignment: passing over printer %s (%s), not enough filament",
                        printer.id,
                        printer.name,
                    )
                    continue
                return printer.id, None

        # If we have candidates from preference override matching, pick the one with most color matches.
        # The sort is stable: among equal matches the fewest print hours still go first (#3480).
        if candidates:
            candidates.sort(key=lambda c: c[1], reverse=True)
            if is_short is not None:
                for candidate_id, _ in candidates:
                    if not await is_short(candidate_id):
                        return candidate_id, None
                    if short_is_missing:
                        await note_short(candidate_id, names_by_id[candidate_id])
                    logger.info(
                        "Model-based assignment: passing over printer %s, not enough filament",
                        candidate_id,
                    )
            if not (short_is_missing and is_short is not None):
                return candidates[0][0], None

        if short_fallback is not None:
            return short_fallback, None

        if not_loaded_fallback is not None:
            return not_loaded_fallback, None

        # #3536: nothing else is in the way, so the nozzle is the whole reason. Named
        # per printer; when something else also waits, the wrong ones stay out so
        # that reason (e.g. "Busy") is not drowned by a printer that cannot help.
        if printers_wrong_nozzle and not (
            printers_busy
            or printers_refused
            or printers_failed
            or printers_plate_empty
            or printers_offline
            or printers_offline_no_plug
            or printers_missing_filament
        ):
            if wrong_flow and extruder_flows:
                # A printer of the right size was held back for its nozzle's
                # flow (#4152), so the text names size and flow, per side on
                # a file that prints from given sides (#3814).
                wanted = describe_extruder_flows(extruder_flows, extruder_nozzles or {}, sliced_nozzle)
                return None, (
                    f"No {normalized_model}{location_suffix} has the nozzle the file is sliced for "
                    f"({wanted}): {', '.join(printers_wrong_nozzle)}"
                )
            if extruder_nozzles:
                # The file prints from given sides (#3814); naming one size would
                # read as wrong for a printer that has it on the other side.
                return None, (
                    f"No {normalized_model}{location_suffix} has the nozzles the file prints with "
                    f"({describe_extruder_nozzles(extruder_nozzles)}): {', '.join(printers_wrong_nozzle)}"
                )
            return None, (
                f"No {normalized_model}{location_suffix} has a {sliced_nozzle:g}mm nozzle: "
                f"{', '.join(printers_wrong_nozzle)}"
            )

        # Build waiting reason from what we found
        reasons = []
        if printers_missing_filament:
            # A printer that is only short (#3587) is not a colour mismatch: it
            # belongs in the "Waiting for filament" clause, not in the list of
            # colours to load.
            short_only = [entry for entry in printers_missing_filament if entry[0] in short_ids]
            colour_missing = [entry for entry in printers_missing_filament if entry[0] not in short_ids]

            def _waiting_clause(entries: list[tuple[int, str, list[str]]]) -> str:
                named = [
                    ": ".join([name, *missing]) if pid in short_ids else f"{name} (needs {', '.join(missing)})"
                    for pid, name, missing in entries
                ]
                return f"{_FILAMENT_WAIT_PREFIX}{'; '.join(named)}"

            # Filament/color mismatch is most actionable - show first
            if force_overrides and not pref_overrides:
                # All mismatches are force-color failures — use descriptive message only;
                # but only if there are no busy printers that DO have the matching color.
                # If a printer has the right color but is busy, surface "Busy" instead so
                # the user knows the job will start automatically once that printer is free.
                # Same for a printer that is merely offline: Bambuddy switches that one on
                # by itself, so the job is not actually waiting on anybody to change a
                # spool (#2876 — offline printers reach this list now that a switched-off
                # printer's own filament is read). A printer that only waits for its
                # SD card has the colour too (#4039).
                if (
                    not printers_busy
                    and not printers_offline
                    and not printers_refused
                    and not printers_plate_empty
                    and not printers_no_card
                ):
                    if colour_missing:
                        all_missing = sorted({c for _, _, cols in colour_missing for c in cols})
                        marked_todo: set[TodoFilament] = set()
                        all_missing = await self._mark_out_of_stock(
                            db, all_missing, entry_overrides, out_of_stock, marked_todo
                        )
                        flag_no_stock({n for _, n, _ in colour_missing}, marked_todo)
                        if holds_out is not None:
                            holds_out.update(missing_todo)
                        publish_notice(missing_todo)
                        no_match = f"No matching material/color. Waiting on {', '.join(all_missing)}"
                        if short_only:
                            no_match += f" | {_waiting_clause(short_only)}"
                        if printers_failed:
                            no_match += f" | {_last_print_failed_clause(printers_failed)}"
                        return None, no_match
                    reasons.append(_waiting_clause(short_only))
                elif short_only:
                    reasons.append(_waiting_clause(short_only))
                # else: fall through — the self-resolving entries are appended below
            else:
                if force_overrides:
                    marked_list: list[tuple[int, str, list[str]]] = []
                    for pid, name, missing in printers_missing_filament:
                        if pid in short_ids:
                            marked_list.append((pid, name, missing))
                            continue
                        marked_todo = set()
                        marked_list.append(
                            (
                                pid,
                                name,
                                await self._mark_out_of_stock(db, missing, entry_overrides, out_of_stock, marked_todo),
                            )
                        )
                        flag_no_stock({name}, marked_todo)
                    printers_missing_filament = marked_list
                reasons.append(_waiting_clause(printers_missing_filament))
                if holds_out is not None:
                    holds_out.update(missing_todo)
                publish_notice(missing_todo)
        if holds_out is not None and short_ids:
            # A printer that is only short is a filament wait too, whichever
            # clause words it above (#3587, #3615).
            holds_out.update({pid: todo for pid, todo in missing_todo.items() if pid in short_ids})
        publish_notice(short_ids)
        reasons.extend(printers_refused)
        if printers_plate_empty:
            # Needs a person to refill the plate changer, so it never reads as "Busy".
            reasons.append(f"Plate changer empty: {', '.join(printers_plate_empty)}")
        if printers_no_card:
            # Needs someone at the printer, so it never reads as "Busy" either.
            reasons.append(f"No SD card or USB drive: {', '.join(printers_no_card)}")
        if printers_failed:
            if not reasons and not (printers_busy or printers_offline or printers_offline_no_plug):
                # Only failed printers are free: the wording the Resume banner was built on.
                return None, MODEL_GATE_WAIT_REASON
            reasons.append(_last_print_failed_clause(printers_failed))
        if printers_busy:
            reasons.append(f"Busy: {', '.join(printers_busy)}")
        if printers_offline:
            reasons.append(f"Offline: {', '.join(printers_offline)}")
        if printers_offline_no_plug:
            # Named separately because it is the one entry on this list the
            # user has to act on: no enabled Auto On plug means Bambuddy will
            # never power this printer on for the queue (#2786).
            reasons.append(f"Offline, no Auto On smart plug: {', '.join(printers_offline_no_plug)}")

        return None, " | ".join(reasons) if reasons else f"No available {model} printers{location_suffix}"

    async def _mark_out_of_stock(
        self,
        db: AsyncSession,
        entries: list[str],
        entry_overrides: Mapping[str, list[dict]],
        out_of_stock: list[str] | None = None,
        marked_out: set[TodoFilament] | None = None,
    ) -> list[str]:
        """Add ``_NO_STOCK_SUFFIX`` to the entries naming a forced filament the inventory has none of (#3590).

        ``entry_overrides`` maps an entry's text to the forced override(s) that
        wrote it, so the suffix goes to the exact entry and the matcher is not
        repeated. An entry several overrides share (same label) is marked only
        when none of them has stock. ``marked_out`` receives the filaments of the
        entries it marked, for the "To do" list (#3615). Entries without an
        override, unknown stock (Spoolman unreachable, never stocked, an error) and any
        stock left stay as they were.
        """
        if not self._inventory_hints or not entries or not entry_overrides:
            return entries
        folded = {text.casefold(): overrides for text, overrides in entry_overrides.items()}
        marked: list[str] = []
        for entry in entries:
            overrides = entry_overrides.get(entry) or folded.get(entry.casefold())
            if overrides and all([await self._none_accepted_in_stock(db, o) for o in overrides]):
                if out_of_stock is not None and entry not in out_of_stock:
                    out_of_stock.append(entry)
                if marked_out is not None:
                    marked_out.update(todo_filament_from_requirement(o) for o in overrides)
                marked.append(f"{entry}{_NO_STOCK_SUFFIX}")
                continue
            marked.append(entry)
        return marked

    async def _stock_entries(self, db: AsyncSession) -> list[StockEntry] | None:
        """The inventory's stock, read at most once per pass and only when a forced colour is missing (#3590).

        None = unknown (Spoolman unreachable, or the read failed). The read runs in a
        savepoint so a failure cannot poison the pass's session.
        """
        if self._stock_memo is None:
            entries: list[StockEntry] | None = None
            try:
                async with db.begin_nested():
                    entries = await inventory_stock(
                        db, include_archived=True, collapse_idx=False
                    )  # per-variant (#3590)
            except Exception as e:
                logger.warning("Inventory stock lookup failed: %s", e)
            self._stock_memo = (entries,)
        return self._stock_memo[0]

    async def _forced_and_out_of_stock(self, db: AsyncSession, requirement: Mapping) -> bool:
        """Whether ``requirement`` forces its colour and the inventory has none of it left (#3590)."""
        return bool(requirement.get("force_color_match")) and await self._none_accepted_in_stock(db, requirement)

    async def _none_accepted_in_stock(self, db: AsyncSession, entry: Mapping) -> bool:
        """True when the inventory has none left of any colour ``entry`` accepts (#3721).

        One colour in stock, or one the inventory knows nothing about, is enough
        for False: the job can still start with that one.
        """
        for c in accepted_colors(entry):
            if not await self._no_stock_left(db, entry.get("type") or "", c["color"], c["tray_info_idx"]):
                return False
        return True

    async def _no_stock_left(self, db: AsyncSession, o_type: str, color: str, tray_info_idx: str) -> bool:
        """True when the inventory knew this filament and has no spool of it left (#3590).

        Unknown is not zero: an unreachable Spoolman, a failed read, and a filament the
        inventory never held all read as "don't know".
        """
        # Gate lives here and in `_mark_out_of_stock` only (#3590): the scheduler
        # is the single caller, so the notification service is not gated again.
        if not self._inventory_hints:
            return False
        entries = await self._stock_entries(db)
        if entries is None:
            return False
        stock = stock_in(entries, o_type, color, tray_info_idx)
        return stock is not None and stock[0] == 0

    async def _has_stock(self, db: AsyncSession, o_type: str, color: str, tray_info_idx: str) -> bool:
        """True when the inventory has a spool of this filament. Unknown is not "yes" either (#3967)."""
        if not self._inventory_hints or (entries := await self._stock_entries(db)) is None:
            return False
        stock = stock_in(entries, o_type, color, tray_info_idx)
        return stock is not None and stock[0] > 0

    @staticmethod
    def _is_busy_only(waiting_reason: str) -> bool:
        """Check if the waiting reason only contains 'Busy' entries.

        When all matching printers are simply busy printing, the queued job
        will start automatically once a printer finishes — no user action
        is required, so we skip the notification.
        """
        parts = [p.strip() for p in waiting_reason.split(" | ")]
        return all(p.startswith("Busy:") for p in parts)

    def _get_missing_force_color_slots(
        self, printer_id: int, force_overrides: list[dict], raw_data: dict | None = None
    ) -> list[str]:
        """The texts of ``_missing_force_color_pairs`` (see there)."""
        return [text for text, _ in self._missing_force_color_pairs(printer_id, force_overrides, raw_data)]

    def _missing_force_color_pairs(
        self,
        printer_id: int,
        force_overrides: list[dict],
        raw_data: dict | None = None,
        external_only: bool = False,
    ) -> list[tuple[str, dict]]:
        """Return (text, override) for force_color_match slots not satisfied by the printer.

        Each entry in ``force_overrides`` must have ``type`` and ``color`` fields and is expected
        to carry ``force_color_match: True``.  The printer must have **every** such slot loaded
        with the same type and colour; colours no eye tells apart count as the same
        (``forced_colors_match``, #3763).

        When both the override and a candidate tray carry a ``tray_info_idx``, they must also
        match on it: Bambu reports every PLA variant as ``tray_type == "PLA"``, so the
        Basic/Matte/Silk distinction lives only in ``tray_info_idx`` (GFA00/GFA01/GFA06/...).
        Without this, a job sliced for PLA Matte matched every white PLA regardless of variant
        (#2650). If either side lacks an idx (custom/third-party spools report a blank one, and
        older 3MFs carry none) we fall back to the historical type+colour behaviour so those
        setups are unaffected.

        An override listing further approved colours (``alt_colors``, #3721) is satisfied by a
        spool in any one of them. With ``external_only`` a spool in the AMS does not count (#4128).

        Returns:
            List of ``("TYPE (color)", override)`` pairs for unmatched slots (empty list means all match);
            the override is the exact one that wrote the text (#3590, #3615).
        """
        where = ON_EXTERNAL_SPOOL if external_only else ""
        if raw_data is None:
            status = printer_manager.get_status(printer_id)
            if not status:
                return [(f"{o.get('type', '?')} ({accepted_label(o) or '?'}){where}", o) for o in force_overrides]
            raw_data = status.raw_data
        raw_data = matchable_trays(raw_data, external_only)

        # The loaded trays of the AMS and the external spool, numbered in that order.
        loaded: list[dict] = []
        for tray in [
            *(t for ams_unit in raw_data.get("ams", []) for t in ams_unit.get("tray", [])),
            *(raw_data.get("vt_tray") or []),
        ]:
            if tray.get("tray_type"):
                loaded.append(
                    {
                        "index": len(loaded),
                        "type": tray["tray_type"],
                        "color": self._normalize_color(tray.get("tray_color")),
                        "tray_info_idx": tray.get("tray_info_idx", "") or "",
                    }
                )

        # One spool per slot, the way the matcher assigns them: two slots asking
        # for the same filament need two spools of it (#3280). Slots naming a
        # variant go first and take that variant before a spool naming none, so
        # a slot open to any variant cannot use up the one a later slot needs.
        missing: list[tuple[str, dict]] = []
        picks = _ForcedPicks()
        may_move = _has_alternatives(force_overrides)
        # With several approved colours the slots accepting fewer go before that, so
        # the one left over is the one with a choice, and the text names every
        # colour that would start the job (#3721).
        ordered = sorted(
            force_overrides,
            key=lambda o: (len(accepted_colors(o)) if may_move else 0, not forced_variant(o.get("tray_info_idx"))),
        )
        for number, o in enumerate(ordered):
            fits = forced_trays(o, loaded)
            if not may_move:
                # This check does not know the nozzles, so the very same hex is no
                # reason to skip a tray: it can be the one another slot needs.
                idx = forced_variant(o.get("tray_info_idx"))
                fits.sort(key=lambda t: (not (idx and t["tray_info_idx"] == idx), t["index"]))
            if not picks.take(number, [t["index"] for t in fits], may_move=may_move):
                missing.append(
                    (f"{canonical_filament_type(o.get('type') or '')} ({accepted_label(o) or '?'}){where}", o)
                )
        return missing

    def _get_missing_filament_types(
        self,
        printer_id: int,
        required_types: list[str],
        raw_data: dict | None = None,
        external_only: bool = False,
    ) -> list[str]:
        """Get the list of required filament types that are not loaded on the printer.

        Args:
            printer_id: The printer ID
            required_types: List of filament types needed (e.g., ["PLA", "PETG"])
            external_only: Count only the external spools (#4128)

        Returns:
            List of missing filament types (empty if all are loaded)
        """
        if raw_data is None:
            status = printer_manager.get_status(printer_id)
            if not status:
                return required_types  # Can't determine, assume all missing
            raw_data = status.raw_data
        raw_data = matchable_trays(raw_data, external_only)

        # Collect all filament types loaded on this printer (AMS units + external spool)
        # Use canonical types so equivalence groups (e.g. PA-CF/PA12-CF/PAHT-CF) match.
        loaded_types: set[str] = set()

        # Check AMS units (stored in raw_data["ams"])
        ams_data = raw_data.get("ams", [])
        if ams_data:
            for ams_unit in ams_data:
                for tray in ams_unit.get("tray", []):
                    tray_type = tray.get("tray_type")
                    if tray_type:
                        loaded_types.add(canonical_filament_type(tray_type))

        # Check external spool(s) (virtual tray, stored in raw_data["vt_tray"] as list)
        for vt in raw_data.get("vt_tray") or []:
            vt_type = vt.get("tray_type")
            if vt_type:
                loaded_types.add(canonical_filament_type(vt_type))

        # Find which required types are missing (using canonical type for equivalence)
        missing = []
        for req_type in required_types:
            if canonical_filament_type(req_type) not in loaded_types:
                missing.append(req_type)

        return missing

    def _count_override_color_matches(
        self,
        printer_id: int,
        overrides: list[dict],
        raw_data: dict | None = None,
        external_only: bool = False,
    ) -> int:
        """Count how many filament overrides have an exact color match on the printer.

        Used to prefer printers that already have the desired override colors loaded.
        """
        if raw_data is None:
            status = printer_manager.get_status(printer_id)
            if not status:
                return 0
            raw_data = status.raw_data
        raw_data = matchable_trays(raw_data, external_only)

        # Collect loaded filaments' type+color pairs
        loaded: set[tuple[str, str]] = set()
        for ams_unit in raw_data.get("ams", []):
            for tray in ams_unit.get("tray", []):
                tray_type = tray.get("tray_type")
                # `or ""`, not a dict default: a slot can carry the key with a
                # null value, and this now runs against switched-off printers
                # too, where nobody is watching for the AttributeError.
                tray_color = tray.get("tray_color") or ""
                if tray_type:
                    color_norm = tray_color.replace("#", "").lower()[:6]
                    loaded.add((canonical_filament_type(tray_type), color_norm))
        for vt in raw_data.get("vt_tray") or []:
            vt_type = vt.get("tray_type")
            if vt_type:
                color_norm = (vt.get("tray_color", "") or "").replace("#", "").lower()[:6]
                loaded.add((canonical_filament_type(vt_type), color_norm))

        # Types compared as the type check compares them: a PA12-CF override
        # is met by PA-CF in its colour.
        matches = 0
        for o in overrides:
            o_type = canonical_filament_type(o.get("type") or "")
            if any((o_type, color6_key(c["color"])) in loaded for c in accepted_colors(o)):
                matches += 1
        return matches

    @staticmethod
    def _tray_reading(printer_id: int) -> dict:
        """The best tray reading available for a printer that is not printing.

        Live status first: a printer keeps its last status after the power
        goes, because ``mark_power_off`` blanks ``connected`` and ``state`` and
        leaves ``raw_data`` alone. The manager's own record is the fallback,
        for when the client itself has been dropped and taken its status with
        it — which is what every power-on attempt does.

        An empty result means "we have never heard", not "nothing is loaded":
        the two are indistinguishable from here, and only the second would be
        safe to act on.
        """
        status = printer_manager.get_status(printer_id)
        raw = (status.raw_data if status else None) or {}
        for ams_unit in raw.get("ams") or []:
            if any(tray.get("tray_type") for tray in ams_unit.get("tray", [])):
                return raw
        if any(vt.get("tray_type") for vt in raw.get("vt_tray") or []):
            return raw
        return printer_manager.last_known_trays(printer_id)

    def _cached_filament_shortfall(
        self,
        printer_id: int,
        required_types: list[str] | None,
        filament_overrides: list[dict] | None,
        note_entry: Callable[[str, dict], None] | None = None,
        external_only: bool = False,
    ) -> list[str]:
        """The texts of ``_cached_filament_shortfall_entries``."""
        return [
            text
            for text, _ in self._cached_filament_shortfall_entries(
                printer_id, required_types, filament_overrides, note_entry, external_only=external_only
            )
        ]

    def _cached_filament_shortfall_entries(
        self,
        printer_id: int,
        required_types: list[str] | None,
        filament_overrides: list[dict] | None,
        note_entry: Callable[[str, dict], None] | None = None,
        overrides_out: list[dict] | None = None,
        external_only: bool = False,
    ) -> list[tuple[str, TodoFilament]]:
        """What a switched-off printer's last known filament cannot provide (#2876).

        The smart-plug wake step used to consider only the model, so a job for a
        colour loaded on the last printer in ID order switched on every earlier
        one in turn, evaluated it, rejected it on colour and left it running.
        Bambuddy knew those colours the whole time. This asks the same three
        questions the matcher asks a live printer — required types, forced
        colours, preferred colours — of the trays it last reported, and returns
        the answers in the same shape the "Waiting for filament" reason uses.

        Empty means the printer may still be able to take the job.

        Fails open, and deliberately: with no tray reading (never connected
        since Bambuddy started, or the cache dropped by a reconnect) this
        returns nothing to report and the printer is treated as it was before.
        A farm restarted while its printers were off must not conclude that
        none of them can print.

        ``note_entry`` registers each forced-colour text with its override, so
        an off printer gets the same no-stock suffix as a live one (#3590).
        ``overrides_out`` receives the requirement behind each entry, in order:
        a bare type as ``{"type": ...}`` (#3641).
        """
        if not required_types and not filament_overrides:
            return []

        raw_data = self._tray_reading(printer_id)
        if not raw_data:
            return []

        where = ON_EXTERNAL_SPOOL if external_only else ""
        force_overrides = [o for o in (filament_overrides or []) if o.get("force_color_match")]
        pref_overrides = [o for o in (filament_overrides or []) if not o.get("force_color_match")]

        if required_types:
            missing = self._get_missing_filament_types(printer_id, required_types, raw_data, external_only)
            if missing:
                # Same enrichment the live path applies: a bare "PLA" is not
                # much help when what is missing is a particular PLA.
                force_map = {(o.get("type") or "").upper(): o for o in force_overrides}
                texts: list[str] = []
                for t in missing:
                    forced = force_map.get(t.upper())
                    if forced is None:
                        texts.append(f"{t}{where}")
                        continue
                    text = f"{t} ({accepted_label(forced) or '?'}){where}"
                    if note_entry:
                        note_entry(text, forced)
                    texts.append(text)
                if overrides_out is not None:
                    overrides_out.extend(force_map.get(t.upper()) or {"type": t} for t in missing)
                return list(zip(texts, _todo_for_types(missing, force_overrides, external_only), strict=True))

        if force_overrides:
            pairs = self._missing_force_color_pairs(printer_id, force_overrides, raw_data, external_only)
            if pairs:
                if note_entry:
                    for text, override in pairs:
                        note_entry(text, override)
                if overrides_out is not None:
                    overrides_out.extend(o for _, o in pairs)
                return [(text, todo_filament_from_requirement(o)) for text, o in pairs]

        # Preference overrides read as a preference but the matcher treats zero
        # matches as a skip, so a printer with none of the wanted colours is
        # rejected there too. Waking it would only produce that same rejection.
        if (
            pref_overrides
            and self._count_override_color_matches(printer_id, pref_overrides, raw_data, external_only) == 0
        ):
            if overrides_out is not None:
                overrides_out.extend(pref_overrides)
            return [
                (
                    f"{o.get('type', '?')} ({accepted_label(o) or '?'}){where}",
                    todo_filament_from_requirement(o),
                )
                for o in pref_overrides
            ]

        return []

    def _resolve_variant(self, item: PrintQueueItem, candidate: _ModelCandidate) -> None:
        """Fold the winning candidate's file and settings onto the queue row (#671).

        This is the whole trick that keeps cross-model items cheap: the many-to-many
        never escapes the selection loop. By the time the pass commits, the row
        looks exactly like an ordinary single-file model-based item, so the upload,
        archive creation, expected-print registration, print history and reprint
        paths need no knowledge that variants exist.

        No-ops for a non-variant candidate, which is already the item's own columns.

        Safe to run and re-run: the item's file columns are only ever *read* when it
        has no variants, so an item that gets resolved and then skipped (library-row
        conflict, previous-print gate) is simply resolved again on the next pass.

        It also runs for every candidate *checked* against a printer (filament
        checks read the file off the row), and a job that does not start keeps
        the file of the version checked last: a file on a job with versions is
        no pick until it has a printer. The row's estimate is left alone, as a
        checked version is not what runs; Shortest Job First orders a waiting
        job by its versions (``_sjf_print_time``), and ``_take_variant_time``
        writes the time of the version a printer takes.
        """
        variant = candidate.variant
        if variant is None:
            return

        item.library_file_id = variant.library_file_id
        item.library_file = variant.library_file
        # The dispatcher checks archive_id first and would print that instead of
        # the file we just picked. Creation refuses to combine the two, so this
        # only ever fires on a hand-written row — clear it rather than silently
        # dispatch something the matcher never considered.
        item.archive_id = None
        item.archive = None

        item.target_model = variant.target_model
        item.plate_id = variant.plate_id
        item.ams_mapping = variant.ams_mapping
        item.nozzle_mapping = variant.nozzle_mapping
        item.nozzle_rack_choice = variant.nozzle_rack_choice
        item.filament_overrides = variant.filament_overrides
        item.required_filament_types = variant.required_filament_types
        # The chosen printer's slice decides whether its plate clears itself (#3576).
        item.clears_plate = variant.clears_plate
        item.external_spool_only = variant.external_spool_only  # likewise (#4128)

    @staticmethod
    def _take_variant_time(item: PrintQueueItem, candidate: _ModelCandidate | None) -> None:
        """Record the estimate of the version a printer has just taken (#671).

        Until then Shortest Job First orders the job by its shortest version
        (``_sjf_print_time``); now that one is taken, record what is actually
        going to run so history and the ETA agree with reality. A version
        without an estimate leaves none, rather than another version's: the
        ETA then falls back to the archive's, as for any job without one. A
        job its printer gives back orders by its shortest version again
        whatever the row holds.
        """
        if candidate is not None and candidate.variant is not None:
            seconds = candidate.variant.print_time_seconds
            item.print_time_seconds = seconds if seconds is not None and seconds > 0 else None

    async def _creator_filament_scope(self, db: AsyncSession, user_id: int | None) -> FilamentScope:
        """The filament scope of a job's creator (#3522), resolved once per creator per pass.

        Resolving costs a settings read and a user load, and model-based
        printer choice asks once per idle candidate printer, so the answer is
        memoised like the creator's printer scope (#1727). A job with no
        creator needs no lookup at all.
        """
        if user_id is None:
            return ALL_FILAMENTS
        if user_id not in self._filament_scope_memo:
            self._filament_scope_memo[user_id] = await resolve_user_id_filament_scope(db, user_id)
        return self._filament_scope_memo[user_id]

    async def _filament_scope_violation(self, db: AsyncSession, item: PrintQueueItem) -> str | None:
        """Why the job's creator may not print this file (#3522), or None.

        The file prints a filament the creator's groups don't allow. Checked
        first in ``_ensure_ams_mapping``, so "Print anyway"
        (``skip_filament_check``) can't override it: it's a permission, not a
        mismatch the user may accept.
        """
        scope = await self._creator_filament_scope(db, item.created_by_id)
        if scope.is_unrestricted:
            return None
        # A 3MF without slice info is mapped from its force-colour overrides
        # (#3280), so judge those instead.
        required = await self._get_filament_requirements(db, item) or _forced_override_requirements(item)
        if not required:
            return None
        # With the overrides applied as the queue route and the dialog apply
        # them (`judged_requirements`). A slot they leave naming no filament
        # id is the matcher's to fill, and it never picks a tray the creator
        # may not use; one left unmapped waits for its filament, and "Print
        # anyway" can't hand it to a blocked tray either
        # (`_dispatch_scope_violation`).
        blocked = scope.blocked_requirements(judged_requirements(required, _filament_overrides_of(item)))
        if not blocked:
            return None
        return file_hold_message(blocked)

    async def _mapping_uses_blocked_tray(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem, stored_mapping: list
    ) -> bool:
        """Whether ``stored_mapping`` sends a slot to a tray the creator may not use (#3522).

        The print dialog picks trays itself, without knowing the creator's
        filament scope, so a stored mapping can name a blocked tray that an
        allowed one could replace. The caller drops such a mapping and lets the
        matcher, which skips blocked trays, choose again.
        """
        scope = await self._creator_filament_scope(db, item.created_by_id)
        if scope.is_unrestricted:
            return False
        status = printer_manager.get_status(printer_id)
        if not status:
            return False
        blocked = scope.blocked_tray_ids(self._build_loaded_filaments(status))
        return any(_is_tray_id(tray) and tray in blocked for tray in stored_mapping)

    async def _sent_feeds(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem, status, mapping: list | None
    ) -> tuple[bool, bool]:
        """Whether the printer would feed (its external spools, the trays ``mapping`` names) (#3522).

        Worked out as the job is sent, not from ``use_ams`` alone. On a
        single-nozzle printer the dispatch turns the AMS off for a plate that
        prints only from the spool holder (#3087), the command builder turns it
        back on for a real tray in the mapping (``reconcile_use_ams``, #2595),
        and a printer that reported no AMS feeds the spool holder (#3356). A
        mapping that couldn't be sent at all is judged both ways.

        On a dual-nozzle printer ``use_ams`` picks the extruder instead, and the
        builder leaves it alone: with it off an external spool may feed, and
        which one is not ours to guess, so the mapping counts as well.
        """
        # On by default: a row not yet flushed reads None.
        use_ams = item.use_ams is not False
        printer = await self._get_printer(db, printer_id)
        # Not quite the builder's test. `start_print` calls a printer
        # dual-nozzle by its model or a reported second extruder
        # (`_is_dual_nozzle`); `_might_be_dual_nozzle` also says yes for a
        # populated `ams_extruder_map` or more than one external feed. Where
        # only this one says yes, the mapping is judged instead of the
        # external spool alone, and a mapping onto a blocked external spool
        # is still caught by its tray id.
        if _might_be_dual_nozzle(printer.model if printer else None, status):
            return not use_ams, True
        if isinstance(mapping, list) and mapping:
            # Each layout as its own step reads it: the dispatch from the live
            # state, the builder also from the model (`tray_layout`).
            rack = TrayLayout.from_state(status).rack
            try:
                only_external = any(_is_external_tray(t, rack) for t in mapping) and _plate_uses_only_external(
                    mapping, await self._get_filament_requirements(db, item), rack
                )
                use_ams = reconcile_use_ams(
                    mapping,
                    use_ams and not only_external,
                    TrayLayout.from_state(status, model_rack_ams(printer.model if printer else None)),
                    plate_uses_only_external=only_external,
                )
            except (TypeError, ValueError):
                return True, True
        if use_ams and reports_no_ams(status.raw_data):
            use_ams = False
        return not use_ams, use_ams

    @staticmethod
    def _blocked_external(scope: FilamentScope, loaded: list[dict], status, mapping: list | None) -> list[dict]:
        """The external spools a job sent with ``mapping`` could feed that ``scope`` doesn't allow (#3522).

        A spool with no filament set can't be judged and is allowed. Every
        external spool counts: which one a dual-nozzle printer feeds is not
        ours to guess. A rack printer (H3C) has one external input per hotend
        and feeds the ones the mapping names, so there only those count; a
        mapping that names none says nothing, and all of them count.
        """
        named: set[int] = set()
        if TrayLayout.from_state(status).rack:
            named = {t for t in mapping or () if _is_tray_id(t) and _is_external_tray(t, True)}
        return [
            spool
            for spool in loaded
            if spool.get("is_external")
            and (not named or spool.get("global_tray_id") in named)
            and not scope.allows(spool.get("type"), spool.get("tray_info_idx"))
        ]

    async def _blocked_external_spools(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem, mapping: list | None
    ) -> str | None:
        """Why a job sent with ``mapping`` would print from an external spool its creator may not use (#3522), or None.

        The spool is judged like any tray, but only where the printer would
        actually feed it (``_sent_feeds``): a blocked spool on the holder must
        not hold a job whose mapping turns the AMS on. Which external spools
        count is ``_blocked_external``'s to say.
        """
        scope = await self._creator_filament_scope(db, item.created_by_id)
        if scope.is_unrestricted:
            return None
        status = printer_manager.get_status(printer_id)
        if not status:
            return None
        feeds_external, _ = await self._sent_feeds(db, printer_id, item, status, mapping)
        if not feeds_external:
            return None
        blocked = self._blocked_external(scope, self._build_loaded_filaments(status), status, mapping)
        return spool_hold_message(blocked) if blocked else None

    async def _dispatch_scope_violation(self, db: AsyncSession, printer_id: int, item: PrintQueueItem) -> str | None:
        """Why the mapping about to be sent would print a filament its creator may not use (#3522), or None.

        The file check (``_filament_scope_violation``) judges what the file
        asks for; this judges what the printer would feed, as it is sent
        (``_sent_feeds``). That differs where the printer, not Bambuddy, picks
        the spool:

        * The external spool, where the printer would feed it.
        * A mapping that names a blocked tray, where the printer would feed the
          mapping. The matcher never picks one, so this is a backstop for a
          mapping that reached dispatch some other way.
        * A file that lists no filaments, which nothing can map: the printer
          picks from its spools, so a blocked one it could pick holds the job.
        * "Print anyway" with a printed slot left without a tray, while a
          blocked tray is loaded. Without the flag
          ``_block_on_unmatched_filament`` holds that job; with it, the printer
          would choose a feed for the slot, possibly the blocked tray. For a
          restricted creator the flag accepts a mismatch, not that. With
          nothing blocked loaded, every feed it could choose is allowed. A
          tray the printer doesn't report loaded counts as such a slot.
        """
        scope = await self._creator_filament_scope(db, item.created_by_id)
        if scope.is_unrestricted:
            return None
        status = printer_manager.get_status(printer_id)
        if not status:
            return None
        mapping: list | None = None
        if item.ams_mapping:
            try:
                mapping = json.loads(item.ams_mapping)
            except (json.JSONDecodeError, TypeError):
                mapping = None
            if not isinstance(mapping, list):
                mapping = None
        feeds_external, feeds_mapping = await self._sent_feeds(db, printer_id, item, status, mapping)
        loaded = self._build_loaded_filaments(status)
        if feeds_external and (external := self._blocked_external(scope, loaded, status, mapping)):
            return spool_hold_message(external)
        if not feeds_mapping:
            return None
        blocked_ids = scope.blocked_tray_ids(loaded)
        used = {t for t in mapping or [] if _is_tray_id(t) and t in blocked_ids}
        if used:
            return spool_hold_message(tray for tray in loaded if tray["global_tray_id"] in used)
        if _external_only(item):
            # It leaves no slot to the printer (#4128): `_external_spool_violation`
            # holds it for one without a spool, and names a blocked external
            # spool of that nozzle, not a tray the job never uses.
            return None
        # What is left is a slot the printer fills by itself, so only a
        # blocked spool it could pick matters: an AMS tray, and an external
        # spool where it feeds those. With the AMS on, a single-nozzle
        # printer never sends such a slot to the spool holder. On a printer
        # that might be dual-nozzle `use_ams` picks the extruder rather than
        # the AMS, so either external spool may feed whatever it says, as it
        # is all an H2D without an AMS has.
        printer = await self._get_printer(db, printer_id)
        externals = feeds_external or _might_be_dual_nozzle(printer.model if printer else None, status)
        pickable = [
            tray
            for tray in loaded
            if tray["global_tray_id"] in blocked_ids and (externals or not tray.get("is_external"))
        ]
        if not pickable:
            return None
        if (
            not (await self._get_filament_requirements(db, item) or _forced_override_requirements(item))
            and (source := await self._source_file_path(db, item)) is not None
            and source.exists()
        ):
            # A file that lists no filaments (no readable slice info) can't be
            # judged from the file, and the matcher has nothing to map: the
            # printer picks its feed. So the spools it could pick from are
            # judged instead. A file that is gone is left to the dispatch,
            # which fails it as missing.
            return unlisted_file_hold_message(pickable)
        if item.skip_filament_check:
            # A tray the printer doesn't report loaded settles nothing: only a
            # hand-written mapping names one, and "Print anyway" keeps it past
            # the fit check (`_stored_mapping_conflict`). The printer would
            # fill that slot itself, so it counts as unresolved.
            known = {tray["global_tray_id"] for tray in loaded}
            if mapping is not None:
                mapping = [t if _is_tray_id(t) and t in known else -1 for t in mapping]
            unresolved = await self._unmatched_requirements(db, item, printer_id, mapping)
            if unresolved:
                return print_anyway_hold_message(unresolved, pickable)
        return None

    async def _claimed_scope_violation(self, db: AsyncSession, item: PrintQueueItem) -> str | None:
        """``_ensure_ams_mapping``'s filament-scope checks, on the row as claimed for dispatch (#3522).

        The creator's rules are read afresh: the pass may have waited minutes
        (a smart plug powering a printer on) since it memoised them, and a rule
        tightened meanwhile must apply to what it dispatches now.
        """
        if item.printer_id is None:
            return None
        if item.created_by_id is not None:
            self._filament_scope_memo.pop(item.created_by_id, None)
        return (
            await self._filament_scope_violation(db, item)
            or await self._dispatch_scope_violation(db, item.printer_id, item)
            or await self._external_spool_violation(db, item.printer_id, item, claimed=True)
        )

    async def _external_spool_violation(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem, *, claimed: bool = False
    ) -> str | None:
        """Why an "External spool only" job would not print from an external spool as it stands (#4128), or None.

        The last check before it is sent, whatever settled its mapping: a slot
        without a tray leaves the choice to the printer, which takes the AMS.
        A filament that is only missing is left to the unmatched-filament hold,
        which names it and asks; once ``claimed`` that hold is behind us.
        """
        if not _external_only(item):
            return None
        required = await self._get_filament_requirements(db, item) or _forced_override_requirements(item)
        if not any(r.get("slot_id") for r in required):
            source = await self._source_file_path(db, item)
            if source is None or not source.exists():
                return None  # The dispatch fails a job whose file is gone.
            return "External spool only: the file does not say which filaments it needs"
        try:
            mapping = json.loads(item.ams_mapping) if item.ams_mapping else None
        except (json.JSONDecodeError, TypeError):
            mapping = None
        if not isinstance(mapping, list):
            mapping = None
        if _names_ams_tray(mapping):
            return "External spool only: the job is mapped to an AMS slot"
        unresolved = _unresolved_required(required, mapping or [])
        if not unresolved:
            return None
        if not claimed and not item.skip_filament_check:
            if await self._unmatched_requirements(db, item, printer_id, mapping):
                return None
        if item.skip_filament_check and (
            blocked := await self._blocked_for_print_anyway(db, printer_id, item, unresolved)
        ):
            return spool_hold_message(blocked)
        return "External spool only: waiting for the printer to report its external spool"

    async def _blocked_for_print_anyway(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem, unresolved: list[dict]
    ) -> list[dict]:
        """The external spools "Print anyway" left out for ``unresolved``: the job's creator may not use them (#4128)."""
        scope = await self._creator_filament_scope(db, item.created_by_id)
        status = printer_manager.get_status(printer_id)
        if scope.is_unrestricted or not status:
            return []
        nozzles = {req.get("nozzle_id") for req in unresolved}
        return [
            spool
            for spool in self._blocked_external(
                scope, self._build_loaded_filaments(status, external_only=True), status, None
            )
            # On a two-nozzle printer only the spool of a nozzle that is short of one.
            if None in nozzles or spool.get("extruder_id") is None or spool["extruder_id"] in nozzles
        ]

    async def _ensure_ams_mapping(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem
    ) -> str | FilamentScopeHold | None:
        """Settle the item's AMS mapping for ``printer_id``, then hold it to its creator's filament scope.

        Returns ``_settle_ams_mapping``'s message when the item can't print on
        this printer at all (the caller fails it), or a ``FilamentScopeHold``
        when its creator may not print it as it stands (#3522; the caller
        holds it), or None.

        The file is judged first, so the "Print anyway" short-circuit inside
        can't skip the check. What the printer would feed is judged after the
        mapping is settled, whichever way it was: kept, filled, recomputed or
        left unresolved.
        """
        if violation := await self._filament_scope_violation(db, item):
            return FilamentScopeHold(violation)
        unmappable = await self._settle_ams_mapping(db, printer_id, item)
        if unmappable:
            return unmappable
        if violation := await self._dispatch_scope_violation(db, printer_id, item):
            return FilamentScopeHold(violation)
        if violation := await self._external_spool_violation(db, printer_id, item):
            return FilamentScopeHold(violation, held_by='"External spool only"')
        return None

    async def _settle_ams_mapping(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem
    ) -> str | FilamentScopeHold | None:
        """Ensure the queue item carries a usable AMS mapping before dispatch.

        Recomputes from live printer status when the stored mapping is missing OR
        unresolved (all -1). A stored all-[-1] mapping is a bug artifact — a
        frontend status-load race can serialize [-1] before the printer's AMS
        trays are known (#2589) — and must not be trusted: downstream it would be
        silently downgraded to external-spool mode and print against an empty
        feed. A resolved mapping is re-checked against the target printer's
        live trays before it is trusted (#2799) and recomputed when it does not
        fit. When it does fit, its resolved slots are kept as they are and only
        the slots the plate prints that are still unresolved are matched again;
        all of it is left alone when the user has acknowledged it with "Print
        Anyway", except that an "External spool only" job still gets its
        unresolved slots filled (#4128).

        When recompute cannot resolve it either (no compatible tray loaded), the
        bogus [-1] is cleared to None so it is not later mistaken for an explicit
        external selection. On a printer that reported loaded trays,
        ``_block_on_unmatched_filament`` holds the item rather than let it go out
        mapping-less; where it cannot judge, the print command keeps use_ams=True
        and the firmware surfaces a clear AMS-mapping error instead of silently
        printing to the empty external feed.

        Returns an actionable message when that firmware error is the only
        possible outcome — the matcher ran, matched nothing, and the printer has
        no AMS to load a different spool into (#2771). The caller fails the item
        on it instead of spending an upload on a print that cannot start.
        Returns None everywhere else, including every case where we simply lack
        the data to judge, so dispatch is only ever blocked on a positive
        finding. A stored mapping that uses a tray the job's creator may not
        use is recomputed (#3522), and a job only a spool its creator may not
        use would match, on a printer with no AMS, is held instead of failed
        (``_only_blocked_spools_match``); ``_ensure_ams_mapping`` judges the
        rest of the creator's filament scope around this.
        """
        stored_mapping: list | None = None
        if item.ams_mapping:
            try:
                stored_mapping = json.loads(item.ams_mapping)
            except (json.JSONDecodeError, TypeError):
                stored_mapping = None

        # A mapping that sends a slot to a tray the creator may not use is
        # dropped and recomputed on allowed trays (#3522) -- before the "Print
        # anyway" short-circuit below, which would otherwise keep it.
        if (
            isinstance(stored_mapping, list)
            and not _mapping_is_all_unresolved(stored_mapping)
            and await self._mapping_uses_blocked_tray(db, printer_id, item, stored_mapping)
        ):
            logger.info(
                "Queue item %s: stored ams_mapping %s uses a tray its creator may not use on printer %s; recomputing",
                item.id,
                stored_mapping,
                printer_id,
            )
            item.ams_mapping = None
            stored_mapping = None
            await db.commit()

        # Likewise a mapping onto an AMS slot for a job that must print from an
        # external spool (#4128): made before the flag was set, or by a slicer.
        if _external_only(item) and isinstance(stored_mapping, list) and _names_ams_tray(stored_mapping):
            logger.info(
                "Queue item %s: stored ams_mapping %s uses an AMS slot but the job is for the external spool only; "
                "recomputing",
                item.id,
                stored_mapping,
            )
            item.ams_mapping = None
            stored_mapping = None
            await db.commit()

        # Present and resolved. Global tray IDs only mean something relative to
        # the printer they were resolved against, so "resolved" is not the same
        # as "resolved *here*" — check the mapping still fits the printer that
        # is about to run this item before trusting it (#2799). "Print anyway"
        # is the user overriding exactly this judgement, so it short-circuits.
        if item.ams_mapping and not _mapping_is_all_unresolved(stored_mapping):
            conflict = None
            if not item.skip_filament_check:
                conflict = await self._stored_mapping_conflict(db, printer_id, item, stored_mapping)
            elif not _external_only(item):
                # The dialog leaves a slot with several approved colours open when
                # none of them is loaded, where a slot with one colour gets a spool
                # of its type. "Print anyway" prints with what is loaded (#3721).
                filled = None
                if '"alt_colors"' in (item.filament_overrides or ""):
                    filled = await self._fill_unresolved_slots(
                        db, printer_id, item, stored_mapping, only_with_alternatives=True
                    )
                if filled is not None:
                    item.ams_mapping = json.dumps(filled)
                    logger.info(
                        "Queue item %s: Print anyway filled slots without an approved color of %s on printer %s: %s",
                        item.id,
                        stored_mapping,
                        printer_id,
                        filled,
                    )
                    await db.commit()
                return None
            if conflict is None:
                # It fits, but a slot the plate prints may still be empty: the
                # spool was missing when it was mapped, and has perhaps been
                # loaded since. Nothing else would ever look at that slot again,
                # so a job held for it would be held again on every Start. Also
                # for "Print anyway" on an external spool (#4128), which leaves
                # no slot to the printer and waits until each has a spool.
                filled = await self._fill_unresolved_slots(db, printer_id, item, stored_mapping)
                if filled is not None:
                    item.ams_mapping = json.dumps(filled)
                    logger.info(
                        "Queue item %s: filled unresolved slots of %s on printer %s: %s",
                        item.id,
                        stored_mapping,
                        printer_id,
                        filled,
                    )
                    await db.commit()
                return None
            logger.warning(
                "Queue item %s: stored ams_mapping %s does not fit printer %s (%s) — recomputing",
                item.id,
                stored_mapping,
                printer_id,
                conflict,
            )
            # Drop it before recomputing so a failed recompute cannot fall back
            # to the mapping we just rejected.
            item.ams_mapping = None
            stored_mapping = None
            await db.commit()

        computed_mapping = await self._compute_ams_mapping_for_printer(db, printer_id, item)
        if computed_mapping and not _mapping_is_all_unresolved(computed_mapping):
            item.ams_mapping = json.dumps(computed_mapping)
            logger.info(
                "Queue item %s: Computed AMS mapping for printer %s: %s",
                item.id,
                printer_id,
                computed_mapping,
            )
            await db.commit()
            return None

        external_only = await self._external_spool_only_mapping(db, printer_id, item)
        if external_only is not None:
            item.ams_mapping = json.dumps(external_only)
            logger.info(
                "Queue item %s: printer %s has no AMS and its external spool has no filament set; "
                "mapping every filament to it: %s",
                item.id,
                printer_id,
                external_only,
            )
            await db.commit()
            return None

        if _mapping_is_all_unresolved(stored_mapping):
            logger.warning(
                "Queue item %s: stored ams_mapping %s is unresolved and could not be recomputed "
                "from live status on printer %s; clearing it so dispatch does not treat it as external",
                item.id,
                stored_mapping,
                printer_id,
            )
            item.ams_mapping = None
            await db.commit()

        if hold := await self._only_blocked_spools_match(db, printer_id, item):
            return hold
        return await self._unmappable_without_ams_message(db, printer_id, item, computed_mapping)

    async def _only_blocked_spools_match(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem
    ) -> FilamentScopeHold | None:
        """A hold when, on a printer with no AMS, the job matches only spools its creator may not use (#3522).

        The matcher leaves those spools out, so it resolves nothing, and the
        job would be failed as if nothing matched
        (``_unmappable_without_ams_message``), or held as unmatched. A
        dual-nozzle printer (H2D/H2C) with only external spools reaches here,
        since the single-feed fallback isn't its. Matched again with every
        spool in, a printed slot that lands on a blocked one is a permission
        finding: the job is held, and starts once the group's rules or the
        spools allow it.
        """
        scope = await self._creator_filament_scope(db, item.created_by_id)
        if scope.is_unrestricted:
            return None
        status = printer_manager.get_status(printer_id)
        if status is None or not reports_no_ams(status.raw_data):
            return None
        loaded = self._build_loaded_filaments(status)
        blocked_ids = scope.blocked_tray_ids(loaded)
        if not blocked_ids:
            return None
        required = await self._get_filament_requirements(db, item)
        if required:
            self._apply_filament_overrides(item, required)
        else:
            required = _forced_override_requirements(item)
        if not required:
            return None
        fts_installed = bool(getattr(getattr(status, "fila_switch", None), "installed", False))
        mapping = self._match_filaments_to_slots(required, loaded, fts_installed=fts_installed) or []
        used = {t for t in mapping if _is_tray_id(t) and t in blocked_ids}
        if not used:
            return None
        return FilamentScopeHold(spool_hold_message(tray for tray in loaded if tray["global_tray_id"] in used))

    async def _external_spool_only_mapping(
        self, db: AsyncSession, printer_id: int, item: PrintQueueItem
    ) -> list[int] | None:
        """Every filament on the external spool, for a printer that has nothing else (#3239).

        A printer without an AMS prints from its external spool, and an external
        spool whose filament was never set reports no type, so the matcher has
        nothing to match. Sent without a mapping, the print goes out with the AMS
        on and the firmware rejects it with 0700_8012. A stored ``[254]`` used
        to carry such a job through; a job placed by model or location no longer
        keeps one, and one queued that way never had one.

        Only on a positive report: the printer has said it has no AMS, it has a
        single external feed (a dual-nozzle printer's feeds steer nozzles, which
        is not ours to pick), and no feed has a filament set — with one set, the
        matcher has already given its answer. Not for a job that asked for its
        colours to be matched strictly: a spool without a filament set has no
        colour to check. Returns None otherwise.
        """
        if item.filament_overrides:
            try:
                overrides = json.loads(item.filament_overrides)
            except (json.JSONDecodeError, TypeError):
                return None
            if not isinstance(overrides, list) or any(
                isinstance(o, dict) and o.get("force_color_match") for o in overrides
            ):
                return None
        status = printer_manager.get_status(printer_id)
        if status is None or not isinstance(status.raw_data, dict):
            return None
        ams_units = status.raw_data.get("ams")
        if not isinstance(ams_units, list) or ams_units:
            return None
        vt_trays = status.raw_data.get("vt_tray")
        if not isinstance(vt_trays, list) or len(vt_trays) != 1 or not isinstance(vt_trays[0], dict):
            return None
        if self._build_loaded_filaments(status):
            return None
        printer = await self._get_printer(db, printer_id)
        if _might_be_dual_nozzle(printer.model if printer else None, status):
            return None
        external = _int_or(vt_trays[0].get("id"), _EXTERNAL_TRAY_ID_MIN)
        if external < _EXTERNAL_TRAY_ID_MIN:
            return None

        required = await self._get_filament_requirements(db, item)
        slot_ids = [r.get("slot_id") for r in required or []]
        slot_ids = [s for s in slot_ids if isinstance(s, int) and s > 0]
        if not slot_ids:
            return None
        mapping = [-1] * max(slot_ids)
        for slot_id in slot_ids:
            mapping[slot_id - 1] = external
        return mapping

    async def _fill_unresolved_slots(
        self,
        db: AsyncSession,
        printer_id: int,
        item: PrintQueueItem,
        stored_mapping: list | None,
        *,
        only_with_alternatives: bool = False,
    ) -> list | None:
        """``stored_mapping`` with its unresolved required slots matched on live trays (#2799).

        Every resolved entry is kept, so a tray the user picked by hand stays
        picked. Only the plate's unresolved slots are matched, and only against
        trays the mapping does not already use: the matcher never gives two
        slots one tray, and filling a gap with a tray the user assigned to
        another slot would print that slot's filament twice.

        One exception (#3721): a slot with several approved colours may hold the
        only tray a stricter slot accepts. When that slot stays empty, the slots
        with a choice are matched again together with the gaps. Only those in the
        way move, and only if that fills every slot: the job would be held
        otherwise, with everything it needs loaded. ``only_with_alternatives``
        fills only such slots.

        Returns None when there is nothing to fill or nothing could be filled.
        """
        if not isinstance(stored_mapping, list) or not stored_mapping:
            return None
        required = await self._get_filament_requirements(db, item)
        if not required:
            return None
        self._apply_filament_overrides(item, required)
        with_choice = {r["slot_id"] for r in required if _has_alternatives([r])}
        gaps = {req["slot_id"] for req in _unresolved_required(required, stored_mapping)}
        if only_with_alternatives:
            gaps &= with_choice
        if not gaps:
            return None

        reserved = {t for t in stored_mapping if _is_tray_id(t) and t >= 0}
        computed = await self._compute_ams_mapping_for_printer(
            db, printer_id, item, only_slots=gaps, reserved_trays=reserved
        )
        movable = with_choice - gaps
        if movable and not item.skip_filament_check:
            still_open = _unresolved_required([r for r in required if r["slot_id"] in gaps], computed or [])
            if any(r.get("force_color_match") for r in still_open):
                trays = {i: t for i, t in enumerate(stored_mapping, 1) if _is_tray_id(t) and t >= 0}
                moved = await self._compute_ams_mapping_for_printer(
                    db,
                    printer_id,
                    item,
                    only_slots=gaps | movable,
                    reserved_trays={t for i, t in trays.items() if i not in movable},
                    current_trays={i: t for i, t in trays.items() if i in movable},
                )
                # Without their old trays: one that found no other would share it.
                staying = [-1 if i in movable else t for i, t in enumerate(stored_mapping, 1)]
                merged = _with_slots_from(staying, moved, gaps | movable)
                if merged is not None and not _unresolved_required(required, merged):
                    return merged
        return _with_slots_from(stored_mapping, computed, gaps)

    def start_mapping_unjudged(self, item: PrintQueueItem) -> bool:
        """Whether Start cannot see the trays a pinned item would print from (#4022).

        True for an item on a printer, not yet released with "Print Anyway",
        whose printer reports no status or no trays: switched off, or not heard
        from since a restart. ``mapping_for_start`` then has nothing to judge,
        and a "Print Anyway" given now would keep a stored mapping nobody could
        check, which dispatch trusts unchecked. Start releases such an item
        without asking; dispatch checks its mapping once the trays are known
        and holds it again if anything is short or missing.
        """
        if item.skip_filament_check or not item.printer_id:
            return False
        status = printer_manager.get_status(item.printer_id)
        return status is None or not self._trays_judgeable(status, item)

    def _trays_judgeable(self, status, item: PrintQueueItem) -> bool:
        """Whether the printer reported enough to say what ``item`` lacks.

        Loaded trays, whichever they are. An "External spool only" job (#4128)
        is also judged on external spools reported without a filament, except
        the single one of a printer without an AMS: that has nothing else to
        print from, and is taken as it is (``_external_spool_only_mapping``)
        unless a colour is forced.
        """
        if self._build_loaded_filaments(status):
            return True
        if not _external_only(item) or not isinstance(status.raw_data, dict):
            return False
        vt_trays = status.raw_data.get("vt_tray")
        if not isinstance(vt_trays, list) or not vt_trays:
            return False
        return bool(status.raw_data.get("ams")) or len(vt_trays) > 1 or bool(_forced_override_requirements(item))

    async def mapping_for_start(self, db: AsyncSession, item: PrintQueueItem) -> list | None:
        """The mapping a pinned item would print with if it were started now (#2799, #3966).

        The one dispatch reaches without "Print Anyway": a stored mapping that
        fits the printer's trays is kept and only its gaps are matched again,
        and one that does not fit (or is missing) is replaced by a fresh match.
        Start asks its filament questions about this mapping and stores it, so
        "Print Anyway", which keeps a stored mapping unchecked, prints with the
        mapping the question named and not one the spools have since moved
        away from.

        None when there is nothing to judge: "Print Anyway" already given (a
        mapping the user chose on purpose stays theirs), no printer yet (a
        model-based item picks one at dispatch), no status or no trays
        reported. Changes nothing.
        """
        if item.skip_filament_check or not item.printer_id:
            return None
        status = printer_manager.get_status(item.printer_id)
        if status is None or not self._trays_judgeable(status, item):
            return None

        # Called from a request, not from a pass: drop whatever the last pass
        # memoised so this reads the file as it is now. A pass running at the
        # same time only loses its cache.
        self._filament_req_memo.clear()
        self._filament_scope_memo.clear()
        return await self._mapping_on_own_printer(db, item.printer_id, item) or []

    async def _mapping_on_own_printer(self, db: AsyncSession, printer_id: int, item: PrintQueueItem) -> list | None:
        """Read-only: the mapping a pinned ``item`` would print with on its printer ``printer_id``.

        A stored mapping that fits the printer's trays is kept, with only its
        gaps matched again: trays picked by hand stay picked, also where the
        matcher would choose otherwise (two slots on one tray). One that does
        not fit, or is missing, is replaced by a fresh match; None when that
        resolves nothing.
        """
        mapping: list | None = None
        if item.ams_mapping:
            try:
                mapping = json.loads(item.ams_mapping)
            except (json.JSONDecodeError, TypeError):
                mapping = None
        if (
            isinstance(mapping, list)
            and not _mapping_is_all_unresolved(mapping)
            and await self._stored_mapping_conflict(db, printer_id, item, mapping) is None
        ):
            return await self._fill_unresolved_slots(db, printer_id, item, mapping) or mapping
        return await self._compute_ams_mapping_for_printer(db, printer_id, item)

    async def missing_filament_for_start(self, db: AsyncSession, item: PrintQueueItem) -> list[str] | None:
        """What a staged item would be held for if it were started now (#2799).

        The Start button asks this before releasing an item, so that a job whose
        filament is still not loaded offers "Print Anyway" instead of being
        released, held again by the scheduler and leaving no way past the hold.
        It reaches the same answer the dispatch path would: a stored mapping
        that fits is kept and only its gaps are matched again, and one that
        does not fit (or is missing) is replaced by a fresh match.

        Returns the missing filaments, described the way the queue row
        describes them, or None when nothing is missing or there is not enough
        evidence to say: no printer yet (a model-based item picks one at
        dispatch), no status, no trays reported, or no readable 3MF.
        """
        mapping = await self.mapping_for_start(db, item)
        if mapping is None:
            return None

        required = await self._get_filament_requirements(db, item)
        if required:
            self._apply_filament_overrides(item, required)
        else:
            # The same fallback the hold uses, or Start would release a job the
            # next pass holds again (#3280).
            required = _forced_override_requirements(item)
            if not required:
                return None
        missing = _unresolved_required(required, mapping)
        return [_describe_filament(req, "nozzle_id") for req in missing] or None

    async def model_job_filament_deficit(self, db: AsyncSession, item: PrintQueueItem) -> list[dict]:
        """The short spools of an "any model" job waiting for filament, per printer (#3659).

        With Loaded filament first on (#3587) such a job is not staged, so Start
        never reached the deficit check, and the check itself needs a printer.
        This asks it on every printer of the model the job's creator may use
        and that has its filament types loaded, with the mapping the job would
        get there, the way the matcher does (``_filament_short_on``). Each entry
        is a ``FilamentDeficit`` dict plus ``printer_name``.

        Empty unless the job's reason says a printer is short: a job that
        lacks a filament altogether, or one waiting only for a busy printer,
        is not something "Print Anyway" should release. A job with versions
        for other models (#671) is asked per version, on its model's printers
        (#3966): each version's file has to be folded onto the row to be read
        (``_resolve_variant``), which happens on a copy in a session of its
        own that is never committed. Changes nothing.
        """
        if (
            item.skip_filament_check
            or item.printer_id is not None
            or not (item.target_model or item.variants)
            or not _SHORT_SPOOL_RE.search(item.waiting_reason or "")
        ):
            return []
        from backend.app.core.auth import is_auth_enabled

        scope = (
            await resolve_user_id_printer_scope(db, item.created_by_id)
            if item.created_by_id is not None and await is_auth_enabled(db)
            else ALL_PRINTERS
        )
        # Called from a request, as missing_filament_for_start.
        self._filament_req_memo.clear()
        self._filament_scope_memo.clear()
        if not item.variants:
            candidates = _candidates_for(item)
            if not candidates:
                return []
            return await self._model_deficit_rows(db, item, candidates[0], scope)

        async with async_session() as scratch:
            copy = (
                await scratch.execute(
                    select(PrintQueueItem)
                    .options(
                        selectinload(PrintQueueItem.archive),
                        selectinload(PrintQueueItem.library_file),
                        selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
                    )
                    .where(PrintQueueItem.id == item.id)
                )
            ).scalar_one_or_none()
            if copy is None:
                return []
            result: list[dict] = []
            for candidate in _candidates_for(copy):
                self._resolve_variant(copy, candidate)
                result.extend(await self._model_deficit_rows(scratch, copy, candidate, scope))
            # Never committed: the copy's folded file goes with the session.
            await scratch.rollback()
            return result

    async def _model_deficit_rows(
        self, db: AsyncSession, item: PrintQueueItem, candidate: _ModelCandidate, scope: PrinterScope
    ) -> list[dict]:
        """``model_job_filament_deficit`` for one candidate, whose file is on ``item``."""
        if not candidate.target_model:
            return []
        required_types, _overrides = _filament_constraints(candidate)
        result: list[dict] = []
        for printer in await self._printers_for_model(db, candidate.target_model, item.target_location, scope):
            if required_types and self._get_missing_filament_types(
                printer.id, required_types, external_only=candidate.external_spool_only
            ):
                continue
            try:
                mapping = await self._compute_ams_mapping_for_printer(db, printer.id, item)
                if not mapping:
                    continue
                deficit = await compute_deficit_for_queue_item(db, item, printer_id=printer.id, ams_mapping=mapping)
            except Exception as e:
                logger.warning("Filament deficit check failed for item %s on printer %s: %s", item.id, printer.id, e)
                continue
            result.extend({**d.to_dict(), "printer_name": printer.name} for d in deficit)
        return result

    async def _stored_mapping_conflict(
        self,
        db: AsyncSession,
        printer_id: int,
        item: PrintQueueItem,
        stored_mapping: list | None,
    ) -> str | None:
        """Describe why ``stored_mapping`` cannot be trusted on ``printer_id`` (#2799).

        A mapping is a list of global tray IDs, and those are only meaningful
        relative to the printer they were resolved against — the same rule
        ``print_queue`` documents for tray identity. Two ways a stored mapping
        arrives at a printer it was not resolved for:

        * the print dialog stamps one mapping onto every selected printer, so a
          mapping computed against the first printer is dispatched verbatim to
          the rest, whose AMS slot order differs;
        * a spool is moved between queueing and dispatch.

        Both end the same way: the slot index still resolves, so nothing looks
        wrong, and the printer obeys it — an explicit ``ams_mapping`` bypasses
        the firmware's own type check, so a PETG slot happily prints in ASA.

        Returns a short reason when the mapping names a tray this printer does
        not have loaded, points a slot at a tray holding a different filament
        type, or points it at an external spool this printer reports empty while
        its AMS holds that slot's filament (#3239). Returns None when the
        mapping fits, and — deliberately — whenever we lack the evidence to
        judge, so a recompute only ever follows a positive finding.

        An unresolved (``-1``) required slot is NOT a conflict: it says the
        matcher had nothing, not that the mapping belongs to another printer,
        and destroying a partially hand-resolved mapping over it would lose the
        slots the user did resolve. ``_fill_unresolved_slots`` matches those
        slots again on their own, and ``_block_on_unmatched_filament`` holds the
        item when that finds nothing.
        """
        if not isinstance(stored_mapping, list) or not stored_mapping:
            return None

        external_only = _external_only(item)
        if external_only and _names_ams_tray(stored_mapping):
            return "it uses an AMS slot, and the job is for the external spool only"

        status = printer_manager.get_status(printer_id)
        if status is None:
            return None

        loaded = self._build_loaded_filaments(status)
        if not loaded and not external_only:
            # Nothing reported yet (reconnect, first push pending). Saying
            # "tray not loaded" here would recompute against an AMS we cannot
            # see, which is how #2589 produced a bogus all-[-1] in the first
            # place.
            return None
        by_tray = {f["global_tray_id"]: f for f in loaded}
        layout = TrayLayout.from_state(status)

        # Cheap pass first, on live status alone: every tray the mapping names
        # has to exist here. This catches a foreign mapping without opening the
        # 3MF, which is worth doing because the parse below is neither cached
        # nor free.
        for index, tray in enumerate(stored_mapping):
            if not _is_tray_id(tray) or tray < 0:
                continue
            if tray in by_tray:
                continue
            if tray >= 254 or layout.is_external(tray):
                # An external feed we have not heard about is absence of
                # evidence about *that slot* — the rest of the mapping is still
                # worth judging, so skip it rather than abandoning the pass.
                continue
            return f"slot {index + 1} points at tray {tray}, which this printer does not have loaded"

        # Only now is the 3MF worth opening: the type check needs to know what
        # each slot actually asked for. The external spool is checked the same
        # way as an AMS tray — `_build_loaded_filaments` reports its type, and
        # two printers with different filament in the external feed is the same
        # failure this method exists to catch.
        required = await self._get_filament_requirements(db, item)
        if not required:
            return None
        self._apply_filament_overrides(item, required)

        # External feeds the printer reports and reports as empty. That is
        # evidence, unlike an external feed it says nothing about (#3239).
        empty_external: set[int] = set()
        vt_trays = status.raw_data.get("vt_tray") if isinstance(status.raw_data, dict) else None
        for vt in vt_trays if isinstance(vt_trays, list) else []:
            if isinstance(vt, dict) and not vt.get("tray_type"):
                try:
                    empty_external.add(int(vt.get("id", 254)))
                except (TypeError, ValueError):
                    continue

        for req in required:
            slot_id = req.get("slot_id") or 0
            if slot_id <= 0:
                continue
            if slot_id > len(stored_mapping):
                return f"slot {slot_id} is not covered by the mapping"

            tray = stored_mapping[slot_id - 1]
            if not _is_tray_id(tray) or tray < 0:
                continue

            loaded_tray = by_tray.get(tray)
            if loaded_tray is None:
                # A mapping made for a printer that feeds this slot from its
                # external spool, sent to one whose external spool is empty and
                # whose AMS holds the filament (#3239). Only then: an external
                # spool can be loaded without its filament set, and on a printer
                # with nothing else to offer that job printed before. The colour
                # has to match too: with only another colour in the AMS, the
                # printer asking for the spool beats printing in that colour.
                if external_only:
                    # Never moved to the AMS (#4128): matched again, it waits
                    # for the external spool to be loaded.
                    if tray in empty_external:
                        return f"slot {slot_id} points at the external spool, which is empty"
                    continue
                want = canonical_filament_type(req.get("type"))
                if (tray >= 254 or layout.is_external(tray)) and tray in empty_external and want:
                    in_ams = [f for f in loaded if not f.get("is_external")]
                    if _has_alternatives([req]):
                        in_ams = forced_trays(req, in_ams)  # any approved colour (#3721)
                    else:
                        in_ams = [
                            f
                            for f in in_ams
                            if canonical_filament_type(f.get("type")) == want
                            and self._colors_are_similar(f.get("color"), req.get("color"))
                        ]
                    ams_tray = next(iter(in_ams), None)
                    if ams_tray is not None:
                        return (
                            f"slot {slot_id} points at the external spool, which is empty, "
                            f"while tray {ams_tray['global_tray_id']} holds {ams_tray.get('type')}"
                        )
                continue

            want = canonical_filament_type(req.get("type"))
            have = canonical_filament_type(loaded_tray.get("type"))
            if want and have and want != have:
                return f"slot {slot_id} needs {req.get('type')} but tray {tray} holds {loaded_tray.get('type')}"

            # The tray's hotend is not the size and flow the file was sliced for
            # (#3883), for example swapped since the job was mapped. Only a
            # positive mismatch; "Print anyway" keeps the mapping, as for a
            # wrong type.
            if not _tray_feeds_sliced_hotend(req, loaded_tray):
                return (
                    f"slot {slot_id} was sliced for a {_describe_hotend(req)} but tray {tray} feeds "
                    f"{_describe_rack_hotend(loaded_tray.get('rack_hotend'))}"
                )

            # A forced slot fits only a tray the matcher would give it (#3280).
            # The type was judged above, where a file that names none fits any.
            if req.get("force_color_match") and not forced_trays(
                {**req, "type": loaded_tray.get("type")}, [loaded_tray]
            ):
                return (
                    f"slot {slot_id} is forced to {req.get('type')} {accepted_label(req, names=False)} "
                    f"but tray {tray} holds {loaded_tray.get('type')} {loaded_tray.get('color')}"
                )

        return None

    async def _unmappable_without_ams_message(
        self,
        db: AsyncSession,
        printer_id: int,
        item: PrintQueueItem,
        computed_mapping: list[int] | None,
    ) -> str | None:
        """Message for a mapping that resolved nothing on an AMS-less printer (#2771).

        A print dispatched with no mapping goes out as ``use_ams: true`` with no
        ``ams_mapping`` and no ``ams_mapping2``, which the firmware rejects with
        0700_8012 "Failed to get AMS mapping table" — after Bambuddy has already
        uploaded several megabytes and burned its dispatch retries. This method
        speaks only for the AMS-less case: there is nothing to resume into — the
        external spool holder is the whole inventory — so the useful answer is to
        say which filament is missing and stop. With an AMS attached it returns
        None: where live status reported loaded trays,
        ``_block_on_unmatched_filament`` holds the item instead, and where it
        reported none the print goes out and the firmware error is the answer —
        the user can load the right spool and press Resume.

        Fail-safe by construction, mirroring the nozzle-diameter guard (#1899):
        every branch that lacks the evidence to be sure returns None.
        """
        # Such a job waits for its external spool, it does not fail (#4128).
        if _external_only(item):
            return None

        # None means the matcher never ran (no requirements parsed from the 3MF,
        # or nothing loaded at all) rather than "ran and matched nothing". Those
        # dispatch as they always have.
        if not _mapping_is_all_unresolved(computed_mapping):
            return None

        status = printer_manager.get_status(printer_id)
        if status is None:
            return None

        # "No AMS" has to be a fact the printer stated, not the absence of a
        # statement. `raw_data["ams"]` is written only once an AMS push has been
        # handled and is preserved across partial pushes thereafter, so a missing
        # key means we have not heard yet — most likely a reconnect, where the
        # trays of a fully loaded AMS would be invisible for a few seconds. An
        # empty list is the positive report of a printer with no AMS.
        ams_units = status.raw_data.get("ams")
        if not isinstance(ams_units, list) or ams_units:
            return None

        required = await self._get_filament_requirements(db, item)
        loaded = self._build_loaded_filaments(status)
        # A spool its creator may not use isn't one the job could print from,
        # so the message doesn't offer it (#3522).
        scope = await self._creator_filament_scope(db, item.created_by_id)
        if not scope.is_unrestricted:
            blocked_ids = scope.blocked_tray_ids(loaded)
            loaded = [f for f in loaded if f["global_tray_id"] not in blocked_ids]
        if not required or not loaded:
            # Both were non-empty moments ago or the matcher could not have run.
            # If the picture changed under us, say nothing rather than fail an
            # item on stale evidence.
            return None
        self._apply_filament_overrides(item, required)
        if any(r.get("force_color_match") for r in required):
            # A forced colour is a spool the user can load on the external
            # holder, so the unmatched hold stages the job instead (#3280).
            return None
        return _unmatched_filament_message(required, loaded)

    async def _fail_unmappable_item(
        self, db: AsyncSession, item: PrintQueueItem, printer_id: int, message: str
    ) -> None:
        """Fail a queue item whose filament mapping cannot resolve (#2771).

        This replaces a failure, not a success: without it the item is uploaded,
        rejected by the firmware with 0700_8012, retried twice more and failed
        anyway with "never started the print after N dispatch attempts". So this
        applies on the model-based path too. There it is rarely reached: choosing
        the printer already asks the matcher (``_unmatched_on``, #3280) and passes
        over one it cannot map, so an "Any <model>" job tries its siblings and
        otherwise waits; this remains for a match that failed at selection time.

        Never for a filament the job's creator may not use: that is a
        ``FilamentScopeHold``, and the job is held instead (#3522).
        """
        item.status = "failed"
        item.error_message = message
        item.completed_at = datetime.now(timezone.utc)
        item.waiting_reason = None
        await db.commit()
        from backend.app.services.print_batch import refresh_batches_after

        await refresh_batches_after([item.id])
        logger.warning(
            "Queue item %s: no usable AMS mapping on printer %s — %s",
            item.id,
            printer_id,
            message,
        )

        job_name = await self._get_job_name(db, item)
        printer = await self._get_printer(db, printer_id)
        await notification_service.on_queue_job_failed(
            job_name=job_name,
            printer_id=printer_id,
            printer_name=printer.name if printer else "Unknown",
            reason=message,
            db=db,
        )
        try:
            await ws_manager.send_queue_item_failed(
                user_id=item.created_by_id,
                queue_item_id=item.id,
                printer_id=printer_id,
                reason="filament_unmappable",
            )
        except Exception:
            pass

    async def _compute_ams_mapping_for_printer(
        self,
        db: AsyncSession,
        printer_id: int,
        item: PrintQueueItem,
        *,
        only_slots: set[int] | None = None,
        reserved_trays: set[int] | None = None,
        current_trays: dict[int, int] | None = None,
    ) -> list[int] | None:
        """Compute AMS mapping for a printer based on filament requirements.

        Called when a queue item has no ams_mapping set — either for model-based
        items after printer assignment, or printer-specific items (e.g. from VP).

        Args:
            db: Database session
            printer_id: The assigned printer ID
            item: The queue item (contains archive_id or library_file_id)
            only_slots: Match only these filament slots; every other slot comes
                back unresolved (-1). Used to fill the gaps of a stored mapping.
            reserved_trays: Global tray IDs to leave out of the match, because
                the stored mapping already gives them to another slot.
            current_trays: Slot to tray; such a slot changes its tray only to
                make room for another one.

        Returns:
            AMS mapping array or None if no mapping needed/possible
        """
        # Get printer status
        status = printer_manager.get_status(printer_id)
        if not status:
            logger.warning("Cannot compute AMS mapping: printer %s status unavailable", printer_id)
            return None

        # Filament Track Switch (FTS): when installed it routes any AMS slot to
        # either extruder, so the per-nozzle hard filter below must NOT apply.
        # Otherwise a print on one nozzle can't use a spool physically loaded in
        # an AMS on the *other* nozzle, and the matcher falls through to a
        # same-type wrong-colour spool on the target nozzle — the H2C + FTS
        # wrong-filament bug (#2186). Mirrors the frontend skip added for #1162.
        # It routes AMS slots only: an external spool feeds its own nozzle (#4128).
        external_only = _external_only(item)
        fts_installed = not external_only and bool(getattr(getattr(status, "fila_switch", None), "installed", False))

        # Get filament requirements from source file
        filament_reqs = await self._get_filament_requirements(db, item)
        if not filament_reqs:
            # When the 3MF can't be read but force-color overrides are present, build a
            # direct mapping from the overrides so the printer uses the correct AMS slot.
            if item.filament_overrides:
                try:
                    overrides = json.loads(item.filament_overrides)
                    force_overrides = [o for o in overrides if o.get("force_color_match")]
                    if force_overrides:
                        logger.info(
                            "Queue item %s: No filament reqs from 3MF; building AMS mapping from %d "
                            "force-color override(s)",
                            item.id,
                            len(force_overrides),
                        )
                        # Same tray rule as the matcher below (#3522).
                        override_scope = await self._creator_filament_scope(db, item.created_by_id)
                        blocked_trays = (
                            None
                            if override_scope.is_unrestricted
                            else override_scope.blocked_tray_ids(self._build_loaded_filaments(status))
                        )
                        return self._build_override_direct_mapping(
                            force_overrides, status, blocked_trays=blocked_trays, external_only=external_only
                        )
                except (json.JSONDecodeError, KeyError, TypeError) as e:
                    logger.warning("Queue item %s: Force-color fallback mapping failed: %s", item.id, e)
            logger.debug("No filament requirements found for queue item %s", item.id)
            return None

        self._apply_filament_overrides(item, filament_reqs)
        if only_slots is not None:
            filament_reqs = [req for req in filament_reqs if req.get("slot_id") in only_slots]
            if not filament_reqs:
                return None

        # Build loaded filaments from printer status
        loaded_filaments = self._build_loaded_filaments(status, external_only=external_only)
        # Not for "Print anyway" either, on an external spool (#4128).
        unusable = set(reserved_trays or ())
        if reserved_trays:
            loaded_filaments = [f for f in loaded_filaments if f["global_tray_id"] not in reserved_trays]
        # Trays holding a filament the job's creator may not print with
        # (#3522) are never matched: the job takes another tray or waits.
        filament_scope = await self._creator_filament_scope(db, item.created_by_id)
        if not filament_scope.is_unrestricted:
            blocked_trays = filament_scope.blocked_tray_ids(loaded_filaments)
            if blocked_trays:
                unusable |= blocked_trays
                loaded_filaments = [f for f in loaded_filaments if f["global_tray_id"] not in blocked_trays]
        print_anyway_external = external_only and item.skip_filament_check
        if not loaded_filaments:
            if print_anyway_external:
                return self._print_anyway_external(filament_reqs, None, status, unusable)
            logger.debug("No filaments loaded on printer %s", printer_id)
            return None

        # Check if user prefers lowest remaining filament when multiple spools match
        prefer_lowest = await self._get_bool_setting(db, "prefer_lowest_filament")

        # Gate prefer_lowest on the printer's AMS Filament Backup state (#1766).
        # Without backup, the printer will not switch to a second spool when the
        # picked one runs out — so sorting toward the lowest leaves the print
        # at risk of running dry mid-job. None (unknown: no status report with
        # cfg or home_flag yet) preserves today's behaviour intentionally.
        if prefer_lowest and status.ams_filament_backup is False:
            logger.info("[prefer-lowest] skipped (AMS Backup OFF on printer %s)", printer_id)
            prefer_lowest = False

        # When the preference is on, surface Bambuddy's inventory-side
        # remaining for each slot that's bound to a tracked spool, so the
        # sort beats the MQTT-only blind spot (#1508). Skip the lookup
        # entirely when the preference is off — no behaviour change for
        # users who haven't opted in.
        inventory_remain_overrides: dict[int, float] | None = None
        if prefer_lowest:
            inventory_remain_overrides = await self._build_inventory_remain_overrides(db, printer_id, loaded_filaments)

        # Compute mapping: match required filaments to available slots
        mapping = self._match_filaments_to_slots(
            filament_reqs, loaded_filaments, prefer_lowest, inventory_remain_overrides, fts_installed, current_trays
        )
        if mapping and item.skip_filament_check:
            mapping = self._print_anyway_unforced(
                item, mapping, filament_reqs, loaded_filaments, prefer_lowest, inventory_remain_overrides, fts_installed
            )
        if print_anyway_external:
            mapping = self._print_anyway_external(filament_reqs, mapping, status, unusable)
        return mapping

    @staticmethod
    def _print_anyway_external(
        filament_reqs: list[dict], mapping: list[int] | None, status, unusable: set[int]
    ) -> list[int] | None:
        """Give the slots nothing matched the external spool they feed from, whatever is on it (#4128).

        For an "External spool only" job started with "Print anyway": that
        accepts another filament, not the AMS, which the printer would take for
        a slot sent without a tray. On a two-nozzle printer a slot goes to the
        spool of its own nozzle. One filament per spool; a slot with none left
        stays unresolved, and the job is held (``_external_spool_violation``).
        """
        raw = status.raw_data if isinstance(status.raw_data, dict) else {}
        trays = matchable_trays(raw, True).get("vt_tray") or []
        feeds = [_int_or(vt.get("id"), _EXTERNAL_TRAY_ID_MIN) for vt in trays if isinstance(vt, dict)]
        dual = reports_two_nozzles(status) or len(feeds) > 1
        filled = list(mapping or [])
        for req in _unresolved_required(filament_reqs, filled):
            nozzle = req.get("nozzle_id")
            free = [
                feed
                for feed in feeds
                if feed not in filled
                and feed not in unusable
                # 254 feeds the left nozzle (1), 255 the right (0), as in _build_loaded_filaments.
                and (not dual or nozzle is None or 255 - feed == nozzle)
            ]
            if not free:
                continue
            filled += [-1] * (req["slot_id"] - len(filled))
            filled[req["slot_id"] - 1] = free[0]
        return filled or None

    def _print_anyway_unforced(
        self,
        item: PrintQueueItem,
        mapping: list[int],
        filament_reqs: list[dict],
        loaded_filaments: list[dict],
        prefer_lowest: bool,
        inventory_remain_overrides: dict[int, float] | None,
        fts_installed: bool,
    ) -> list[int]:
        """Map the forced slots nothing matched as unforced ones, for a job started with "Print anyway" (#4036).

        "Print anyway" accepts the spool the printer has. A forced slot with no
        exact match stayed unresolved, and the job went out with no mapping,
        which a two-nozzle printer refuses ("Failed to get AMS mapping table").
        Those slots take the best tray of their type among the trays the other
        slots left free, as an unforced slot would. One with several approved
        colours takes the tray nearest to any of them (#3721).
        """
        unresolved = {
            r["slot_id"]
            for r in filament_reqs
            if r.get("force_color_match")
            and isinstance(r.get("slot_id"), int)
            and 0 < r["slot_id"] <= len(mapping)
            and mapping[r["slot_id"] - 1] == -1
        }
        if not unresolved:
            return mapping
        taken = {tray for tray in mapping if tray >= 0}
        free = [f for f in loaded_filaments if f["global_tray_id"] not in taken]
        open_slots = [r for r in filament_reqs if r.get("slot_id") in unresolved]
        retry = self._match_filaments_to_slots(
            [{**r, "force_color_match": False} for r in open_slots if not _has_alternatives([r])],
            free,
            prefer_lowest,
            inventory_remain_overrides,
            fts_installed,
        )
        filled = list(mapping)
        for slot_id, tray_id in enumerate(retry or [], 1):
            if slot_id in unresolved and tray_id >= 0:
                filled[slot_id - 1] = tray_id
        if prefer_lowest:
            free.sort(key=lambda f: self._prefer_lowest_sort_key(f, inventory_remain_overrides))
        for req in open_slots:
            if _has_alternatives([req]):
                left = [f for f in free if f["global_tray_id"] not in filled]
                nearest = self._tray_nearest_to_accepted(req, _trays_for_slot(req, left, fts_installed))
                if nearest is not None:
                    filled[req["slot_id"] - 1] = nearest["global_tray_id"]
        if filled != mapping:
            logger.info(
                "Queue item %s: Print anyway mapped forced slot(s) %s without the exact colour: %s",
                item.id,
                sorted(unresolved),
                filled,
            )
        return filled

    def _distance_to_accepted(self, tray: dict, color: dict) -> float:
        distance = self._color_distance(tray.get("color"), color["color"])
        return float("inf") if distance is None else distance

    def _tray_nearest_to_accepted(self, req: dict, trays: list[dict]) -> dict | None:
        """The tray of ``req``'s type whose colour is nearest to any approved one (#3721)."""
        want = canonical_filament_type(req.get("type"))
        return min(
            (f for f in trays if canonical_filament_type(f.get("type")) == want),
            key=lambda f: min(self._distance_to_accepted(f, color) for color in accepted_colors(req)),
            default=None,
        )

    def _apply_filament_overrides(self, item: PrintQueueItem, filament_reqs: list[dict]) -> None:
        """Rewrite ``filament_reqs`` in place with the item's per-slot overrides.

        Extracted from ``_compute_ams_mapping_for_printer`` so the unmappable
        diagnosis (#2771) describes the filament the matcher actually looked
        for, not the one the 3MF was sliced with — naming the pre-override
        filament in a user-facing error would send the user to load the wrong
        spool.
        """
        if not item.filament_overrides:
            return
        try:
            overrides = json.loads(item.filament_overrides)
            override_map = {o["slot_id"]: o for o in overrides}
            for req in filament_reqs:
                if req["slot_id"] in override_map:
                    override = override_map[req["slot_id"]]
                    req["type"] = override["type"]
                    req["color"] = override["color"]
                    # Messages name the colour as the override does (#3590).
                    req["color_name"] = override.get("color_name") or ""
                    # A manual/preference override SWAPS the slot's filament, so the
                    # 3MF's original tray_info_idx now points at the old spool and must
                    # be cleared — matching then falls back to type+colour. A
                    # force_color_match override is not a swap: it carries the 3MF's
                    # intended variant (Basic GFA00 / Matte GFA01 / Silk GFA06), so keep
                    # it here too, letting the matcher pin the correct variant slot on a
                    # printer holding two same-colour spools of different variants (#2650).
                    # A spool that names no variant still counts; one naming another
                    # variant does not, as in `_get_missing_force_color_slots` (#3280).
                    req["tray_info_idx"] = (
                        override.get("tray_info_idx", "") if override.get("force_color_match") else ""
                    )
                    # The matcher satisfies a forced slot only the way
                    # `_get_missing_force_color_slots` does, never by a similar
                    # colour or the type alone (#3280).
                    req["force_color_match"] = bool(override.get("force_color_match"))
                    # The other colours it accepts, only read on a forced slot (#3721).
                    req.update(_alt_colors_of(override))
                    logger.debug(
                        "Queue item %s: Override slot %d -> %s %s",
                        item.id,
                        req["slot_id"],
                        override["type"],
                        override["color"],
                    )
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            logger.warning("Failed to apply filament overrides for queue item %s: %s", item.id, e)

    def _build_override_direct_mapping(
        self,
        force_overrides: list[dict],
        status,
        *,
        blocked_trays: set[int] | None = None,
        external_only: bool = False,
    ) -> list[int] | None:
        """Build an AMS mapping directly from force-color overrides without a 3MF.

        Used when ``_get_filament_requirements`` returns nothing (e.g. the 3MF's
        slice_info is missing or unreadable) but ``force_color_match`` overrides
        are present. Each override's ``slot_id``, ``type``, and ``color`` are
        treated as the filament requirement for that slot and matched against the
        current AMS state of the printer.

        ``blocked_trays`` are global tray IDs holding a filament the job's
        creator may not print with (#3522); they are left out of the match.

        Returns the same format as ``_match_filaments_to_slots``, or None when
        the AMS has no loaded filaments (or only blocked ones).
        """
        loaded = self._build_loaded_filaments(status, external_only=external_only)
        if blocked_trays:
            loaded = [f for f in loaded if f["global_tray_id"] not in blocked_trays]
        if not loaded:
            return None

        reqs = [
            {
                "slot_id": o["slot_id"],
                "type": o.get("type", ""),
                "color": o.get("color", ""),
                # These are all force_color_match overrides, so the idx (when the
                # 3MF carried one) is the intended variant, not a stale swap —
                # keep it so the matcher pins the right variant slot (#2650); a
                # spool naming another variant does not satisfy it (#3280).
                "tray_info_idx": o.get("tray_info_idx", ""),
                "force_color_match": True,
                **_alt_colors_of(o),
            }
            for o in force_overrides
        ]
        return self._match_filaments_to_slots(reqs, loaded)

    async def _get_filament_requirements(self, db: AsyncSession, item: PrintQueueItem) -> list[dict] | None:
        """Resolve the queue item's source 3MF and parse the per-slot
        filament requirements out of it. Thin DB-resolver wrapper around
        ``filament_requirements.extract_filament_requirements`` so the VP
        queue-mode write path (#1188) can reuse the same parser at upload
        time.
        """
        from backend.app.services.filament_requirements import extract_filament_requirements

        # Callers rewrite these dicts in place via `_apply_filament_overrides`,
        # so every caller gets its own copy — a shared list would leak one
        # item's overrides into the next item that happens to print the same
        # plate.
        # Marked for the texts and the "To do" list: only an external spool will do (#4128).
        where = {"external_only": True} if _external_only(item) else {}
        memo_key = (item.archive_id, item.library_file_id, item.plate_id)
        if memo_key in self._filament_req_memo:
            cached = self._filament_req_memo[memo_key]
            return [{**r, **where} for r in cached] if cached else None

        file_path = await self._source_file_path(db, item)
        if not file_path or not file_path.exists():
            self._filament_req_memo[memo_key] = None
            return None

        filaments = extract_filament_requirements(file_path, plate_id=item.plate_id)
        self._filament_req_memo[memo_key] = filaments or None
        return [{**r, **where} for r in filaments] if filaments else None

    async def _source_file_path(self, db: AsyncSession, item: PrintQueueItem) -> Path | None:
        """Where the queue item's source file should be on disk, or None when its archive or library row is gone."""
        if item.archive_id:
            result = await db.execute(select(PrintArchive).where(PrintArchive.id == item.archive_id))
            archive = result.scalar_one_or_none()
            if archive:
                return settings.base_dir / archive.file_path
        elif item.library_file_id:
            result = await db.execute(LibraryFile.active().where(LibraryFile.id == item.library_file_id))
            library_file = result.scalar_one_or_none()
            if library_file:
                lib_path = Path(library_file.file_path)
                return lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path
        return None

    def _build_loaded_filaments(self, status, external_only: bool = False) -> list[dict]:
        """Build list of loaded filaments from printer status.

        Args:
            status: PrinterState from printer_manager
            external_only: Only the external spools, and none on a rack printer (#4128)

        Returns:
            List of loaded filament dicts with type, color, ams_id, tray_id, global_tray_id
        """
        filaments = []

        # Get ams_extruder_map for dual-nozzle printers (H2D, H2D Pro)
        ams_extruder_map = status.raw_data.get("ams_extruder_map", {})

        # Routes external spools to an extruder (#2771). Mirrors
        # `buildLoadedFilaments` in the frontend.
        vt_trays = status.raw_data.get("vt_tray") or []
        is_dual_nozzle = reports_two_nozzles(status)

        # Parse AMS units from raw_data
        ams_data = status.raw_data.get("ams", [])
        layout = TrayLayout.from_state(status)
        if external_only:
            ams_data = []
            vt_trays = [] if layout.rack else vt_trays
        for ams_unit in ams_data:
            ams_id = int(ams_unit.get("id", 0))
            trays = ams_unit.get("tray", [])
            is_ht = is_ams_ht_id(ams_id)  # AMS-HT unit ids; a regular AMS may list fewer trays

            for tray in trays:
                tray_type = tray.get("tray_type")
                if tray_type:
                    tray_id = int(tray.get("id", 0))
                    tray_color = tray.get("tray_color", "")
                    # tray_info_idx identifies the specific spool (e.g., "GFA00", "P4d64437")
                    tray_info_idx = tray.get("tray_info_idx", "")
                    # Normalize color: remove alpha, add hash
                    color = self._normalize_color(tray_color)
                    # Calculate global tray ID
                    # AMS-HT units have IDs starting at 128 with a single tray
                    global_tray_id = layout.global_tray_id(ams_id, tray_id)

                    filaments.append(
                        {
                            "type": tray_type,
                            "color": color,
                            # `color` reads a missing colour as #808080; this
                            # says whether the printer reported one at all.
                            "color_known": bool(tray_color),
                            "tray_info_idx": tray_info_idx,
                            "ams_id": ams_id,
                            "tray_id": tray_id,
                            "is_ht": is_ht,
                            "is_external": False,
                            "global_tray_id": global_tray_id,
                            "extruder_id": ams_extruder_map.get(str(ams_id)),
                            # The hotend this slot feeds on a rack printer (#3883).
                            "rack_hotend": rack_hotend_nozzle(status, ams_id, tray_id) if layout.rack else None,
                            "remain": tray.get("remain", -1),
                        }
                    )

        # Check external spool(s) (vt_tray is a list)
        for idx, vt in enumerate(vt_trays):
            if vt.get("tray_type"):
                color = self._normalize_color(vt.get("tray_color", ""))
                tray_id = int(vt.get("id", 254))
                filaments.append(
                    {
                        "type": vt["tray_type"],
                        "color": color,
                        "color_known": bool(vt.get("tray_color")),
                        "tray_info_idx": vt.get("tray_info_idx", ""),
                        "ams_id": -1,
                        "tray_id": idx,
                        "is_ht": False,
                        "is_external": True,
                        "global_tray_id": tray_id,
                        # 254 = VIRTUAL_TRAY_DEPUTY_ID feeds extruder 1 (left),
                        # 255 = VIRTUAL_TRAY_MAIN_ID feeds extruder 0 (right).
                        "extruder_id": (255 - tray_id) if is_dual_nozzle else None,
                        "rack_hotend": (
                            rack_hotend_nozzle(status, EXTERNAL_AMS_ID, external_slot_index(tray_id))
                            if layout.rack
                            else None
                        ),
                        "remain": vt.get("remain", -1),
                    }
                )

        return filaments

    def _normalize_color(self, color: str | None) -> str:
        """Normalize color to #RRGGBB format."""
        if not color:
            return "#808080"
        hex_color = color.replace("#", "")[:6]
        return f"#{hex_color}"

    def _normalize_color_for_compare(self, color: str | None) -> str:
        """Normalize color for comparison (lowercase, no hash)."""
        return color6_key(color)

    def _color_distance(self, color1: str | None, color2: str | None) -> float | None:
        """Perceptual (CIEDE2000) distance, or None when either colour is unusable.

        Ranks the candidates ``_colors_are_similar`` admits (#2804). Eligibility
        stays the per-channel box that shipped — this only decides which of
        several eligible spools is closest, so nothing becomes usable or
        unusable because of it.

        It ranks by how far apart the colours *look*, not how far apart their
        numbers are. RGB distance overweights blue badly enough to invert the
        answer: against a required ``#1E4821`` green, a purple ``#38202F`` is
        the nearer of two eligible spools by RGB and the further by a factor of
        four once measured perceptually.

        Alpha is ignored, deliberately: the alpha a slicer writes for a
        transparent filament is not a colour the user chose, and counting it
        would stop a transparent filament matching itself.
        """
        return perceptual_color_distance(color1, color2)

    def _colors_are_similar(self, color1: str | None, color2: str | None, threshold: int = 40) -> bool:
        """Check if two colors are visually similar within a threshold."""
        hex1 = self._normalize_color_for_compare(color1)
        hex2 = self._normalize_color_for_compare(color2)
        if not hex1 or not hex2 or len(hex1) < 6 or len(hex2) < 6:
            return False

        try:
            r1 = int(hex1[0:2], 16)
            g1 = int(hex1[2:4], 16)
            b1 = int(hex1[4:6], 16)
            r2 = int(hex2[0:2], 16)
            g2 = int(hex2[2:4], 16)
            b2 = int(hex2[4:6], 16)
            return abs(r1 - r2) <= threshold and abs(g1 - g2) <= threshold and abs(b1 - b2) <= threshold
        except ValueError:
            return False

    async def _build_inventory_remain_overrides(
        self, db: AsyncSession, printer_id: int, loaded: list[dict]
    ) -> dict[int, float]:
        """Return ``{global_tray_id: remaining_grams}`` for AMS slots the user
        has bound to an inventory spool — Bambuddy-side or Spoolman-side.

        The MQTT ``remain`` field on a tray is the printer firmware's
        RFID-decremented value, which has two limitations the "Prefer Lowest
        Remaining Filament" feature has been ignoring (#1508):

        - it's only meaningful for Bambu RFID spools; everything else reports
          ``-1`` (then clamped to a sentinel), so multiple non-RFID trays
          compare equal and the sort collapses to AMS-slot order — the user
          who's curating inventory weights gets the lower-slot pick instead
          of the lower-remaining pick;
        - even when set, it's the *printer's* counter, not Bambuddy's
          ``label_weight - weight_used`` (internal mode) or Spoolman's
          ``remaining_weight`` (Spoolman mode) — the two diverge any time the
          user re-spools, swaps cardboard, or runs a print outside Bambuddy.

        When the user has bound a spool to a slot, their own inventory
        tracking is authoritative; this helper surfaces that value so the
        sort can prefer it. Slots without a binding are absent from the
        returned map — the caller then falls back to MQTT ``remain`` for
        those, preserving the pre-#1508 behaviour for un-tracked spools.

        Returns an empty map on any failure (no inventory bindings, DB
        error, Spoolman unreachable). A best-effort lookup; "Prefer Lowest"
        is a preference, not a guarantee.
        """
        if not loaded:
            return {}
        # External / virtual-tray slots are tracked separately from AMS — skip
        # them so a VT-loaded spool doesn't accidentally inherit a tracked
        # AMS binding (the tables use ams_id 254/255 for VT, but the cross
        # match is fiddly and out of scope for this fix).
        tracked_slots = [(f["ams_id"], f["tray_id"], f["global_tray_id"]) for f in loaded if not f.get("is_external")]
        if not tracked_slots:
            return {}

        is_spoolman = await self._is_spoolman_mode(db)
        overrides: dict[int, float] = {}

        if is_spoolman:
            result = await db.execute(
                select(SpoolmanSlotAssignment).where(SpoolmanSlotAssignment.printer_id == printer_id)
            )
            assignments = list(result.scalars().all())
            by_slot = {(a.ams_id, a.tray_id): a.spoolman_spool_id for a in assignments}
            from backend.app.services.filament_deficit import _spoolman_remaining_grams

            for ams_id, tray_id, gtid in tracked_slots:
                spoolman_id = by_slot.get((ams_id, tray_id))
                if spoolman_id is None:
                    continue
                grams = await _spoolman_remaining_grams(spoolman_id)
                if grams is not None:
                    overrides[gtid] = grams
            return overrides

        # Internal inventory mode (default). selectinload matches the pattern
        # used elsewhere (inventory.py, spoolman.py routes) — a single query
        # plus an eager-loaded relationship rather than an explicit join, so
        # the row-attribute shape is exactly what those routes already rely on.
        result = await db.execute(
            select(SpoolAssignment)
            .options(selectinload(SpoolAssignment.spool))
            .where(SpoolAssignment.printer_id == printer_id)
        )
        assignments = list(result.scalars().all())
        by_slot = {(a.ams_id, a.tray_id): a.spool for a in assignments}
        for ams_id, tray_id, gtid in tracked_slots:
            spool = by_slot.get((ams_id, tray_id))
            if spool is None:
                continue
            label = float(spool.label_weight or 0)
            used = float(spool.weight_used or 0)
            overrides[gtid] = max(0.0, label - used)
        return overrides

    @staticmethod
    async def _is_spoolman_mode(db: AsyncSession) -> bool:
        """Mirror of ``filament_deficit._is_spoolman_mode`` — kept private
        here to avoid making this module import-dependent on that private
        helper's signature."""
        try:
            from backend.app.api.routes.settings import get_setting

            v = await get_setting(db, "spoolman_enabled")
            return bool(v) and v.lower() == "true"
        except Exception:
            return False

    @staticmethod
    def _slot_priority(ams_id: int | None, tray_id: int | None) -> int:
        """Deterministic slot-position tie-breaker for the prefer-lowest sort.

        Three bands, matched to the emission order in ``_build_loaded_filaments``
        so a tied sort produces the same physical-position order the pre-#1508
        stable sort did (preserves the regression-free baseline):

        - Regular AMS (``ams_id`` 0..7): ``ams_id * 4 + tray_id`` → 0..31
        - AMS-HT (``ams_id`` >= 128, single tray): ``1000 + (ams_id - 128) * 4``
        - External / VT (``ams_id`` < 0, or ``None``): ``10_000``

        Banding ensures regular AMS < AMS-HT < external on ties, regardless of
        what the raw ``ams_id`` happens to be (in particular, ``ams_id = -1``
        for VT must NOT sort to a negative number or it would beat AMS slot 0).
        """
        if ams_id is None or ams_id < 0:
            return 10_000
        if ams_id >= 128:
            return 1_000 + (ams_id - 128) * 4 + (tray_id or 0)
        return ams_id * 4 + (tray_id or 0)

    @staticmethod
    def _prefer_lowest_sort_key(f: dict, overrides: dict[int, float] | None) -> tuple[int, float, int]:
        """Sort key for the "Prefer Lowest Remaining Filament" preference.

        Two-tier ordering: inventory-tracked spools always sort BEFORE
        non-tracked spools (the user has told us they care about these
        specifically), then ascending by remaining within each tier, then
        ascending by AMS slot position as the deterministic tie-breaker.

        Tiers are flagged by the first tuple element (0 = inventory-tracked,
        1 = MQTT-only / unknown). Cross-tier value comparisons never run
        because the tier flag dominates — which is what lets us mix grams
        (inventory) and percent (MQTT) without a unit conversion.

        Within the MQTT tier ``remain = -1`` (unknown) is mapped to 101 so
        spools the printer DOES know something about sort ahead of those
        it knows nothing about — preserves pre-#1508 behaviour for the
        no-inventory-binding case.

        Slot tie-breaker via ``_slot_priority`` so regular AMS < AMS-HT <
        external on ties, matching the legacy emission-order stable sort.
        """
        gtid = f.get("global_tray_id")
        slot_order = PrintScheduler._slot_priority(f.get("ams_id"), f.get("tray_id"))
        if overrides and gtid in overrides:
            return (0, overrides[gtid], slot_order)
        remain = f.get("remain", -1)
        return (1, float(remain) if remain is not None and remain >= 0 else 101.0, slot_order)

    def _match_filaments_to_slots(
        self,
        required: list[dict],
        loaded: list[dict],
        prefer_lowest: bool = False,
        inventory_remain_overrides: dict[int, float] | None = None,
        fts_installed: bool = False,
        current_trays: dict[int, int] | None = None,
    ) -> list[int] | None:
        """Match required filaments to loaded filaments and build AMS mapping.

        Priority: tray_info_idx match of the right colour > exact color match > similar color
        match > tray_info_idx match of another colour > type-only match

        The tray_info_idx is a filament type identifier stored in the 3MF file when the user
        slices (e.g., "GFA00" for generic PLA, "P4d64437" for custom presets). It names the
        variant, not the spool, so it only wins when the colour also matches (exact or
        similar); a tray of the right variant in another colour ranks below any tray of the
        right colour (#3733). With several trays of the same tray_info_idx, colour matching
        picks among them.

        Args:
            required: List of required filaments with slot_id, type, color, tray_info_idx
            loaded: List of loaded filaments with type, color, tray_info_idx, global_tray_id
            current_trays: Slot to tray for forced slots that hold one and keep it
                unless another slot needs it (#3721)

        Returns:
            AMS mapping array (position = slot_id - 1, value = global_tray_id or -1)
        """
        if not required:
            return None
        current_trays = current_trays or {}

        # Track used trays to avoid duplicate assignment
        used_tray_ids: set[int] = set()
        comparisons = []
        by_tray_id = {f["global_tray_id"]: f for f in loaded}
        forced_picks = _ForcedPicks()
        may_move = _has_alternatives(required)

        # Forced slots first: a slot that would take any tray of its type must
        # not take the one tray a forced slot can use (#3280). The mapping is
        # built by slot_id below, so the order only decides who goes first.
        # Among forced slots, those naming a variant first, as
        # `_get_missing_force_color_slots` counts them, and with several
        # approved colours those accepting fewer before that (#3721).
        # Two passes (#3917): every slot first takes its good match (the variant
        # in the right colour, the exact colour, a similar one); a slot without
        # one is queued again at the end and then takes the nearest colour of
        # its type. A fallback picked in the first pass took the first tray of
        # the type, which could be the one a later slot matched exactly.
        queue: list[tuple[dict, bool]] = [
            (r, False)
            for r in sorted(
                required,
                key=lambda r: (
                    not r.get("force_color_match"),
                    r.get("slot_id") not in current_trays,
                    len(accepted_colors(r)) if may_move else 0,
                    bool(r.get("force_color_match")) and not r.get("tray_info_idx"),
                ),
            )
        ]
        for req, fallback_pass in queue:  # grows while it runs: the second pass
            req_type = (req.get("type") or "").upper()
            req_color = req.get("color", "")
            req_tray_info_idx = req.get("tray_info_idx", "")

            # Find best match: tray_info_idx of the right colour > exact color > similar
            # color > tray_info_idx of another colour > type-only (#3733)
            idx_match = None
            # The right variant in the wrong colour: better than any other colour of
            # the type, worse than the right colour in another variant.
            idx_other_color = None
            exact_match = None
            similar_match = None
            similar_distance = float("inf")
            type_only_match = None
            # The fallbacks take the nearest colour, not the first tray (#3917).
            idx_other_distance = float("inf")
            type_only_distance = float("inf")

            forced = bool(req.get("force_color_match"))

            # Get available trays (not already used). With several approved colours
            # a forced slot also sees the trays other forced slots took: it may take
            # one over when that slot accepts another tray too (#3721).
            available = [f for f in loaded if (forced and may_move) or f["global_tray_id"] not in used_tray_ids]
            # Those on the slot's nozzle, and on a rack its hotend.
            available = _trays_for_slot(req, available, fts_installed)

            # Sort by remaining filament (ascending) so lowest-remain spool wins .find().
            # Inventory-tracked spools sort before MQTT-only ones (#1508); see
            # _prefer_lowest_sort_key for the full rationale.
            if prefer_lowest:
                available.sort(key=lambda f: self._prefer_lowest_sort_key(f, inventory_remain_overrides))
                # INFO-level decision trace for "Prefer Lowest Filament" #1766.
                # One line per filament req so a bug report can be diagnosed
                # without enabling debug logging: shows what the matcher saw
                # (req shape + sorted candidate trays with their remain values
                # and any inventory override that was applied). Mirrored by
                # the picked-match log at the bottom of the loop.
                logger.info(
                    "[prefer-lowest] req slot=%s type=%r color=%r tii=%r nozzle=%s; available (sorted lowest-first): %s",
                    req.get("slot_id"),
                    req_type,
                    req_color,
                    req_tray_info_idx,
                    req.get("nozzle_id"),
                    [
                        {
                            "gtid": f.get("global_tray_id"),
                            "type": f.get("type"),
                            "color": f.get("color"),
                            "tii": f.get("tray_info_idx"),
                            "remain": f.get("remain"),
                            "inv_g": (
                                inventory_remain_overrides.get(f.get("global_tray_id"))
                                if inventory_remain_overrides
                                else None
                            ),
                        }
                        for f in available
                    ],
                )

            # A forced slot takes only what `_get_missing_force_color_slots`
            # accepts: same type, the same colour (``forced_colors_match``: no eye
            # tells it apart, #3763), and the same variant when both
            # sides name one -- preferring the tray that does. Nothing looser:
            # the model-based path holds a job the printer cannot satisfy this
            # way, and a printer-pinned job fell through to type_only and
            # printed in whatever colour came first (#3280). With several approved
            # colours the first one that has a tray wins (#3721).
            if forced:
                position = len(comparisons)
                ranked = [f["global_tray_id"] for f in forced_trays(req, available)]
                if (current := current_trays.get(req.get("slot_id"))) in ranked:
                    ranked.sort(key=lambda tray_id: tray_id != current)
                if forced_picks.take(position, ranked, may_move=may_move):
                    picked = forced_picks.trays()
                    exact_match = by_tray_id[picked[position]]
                    for slot, tray_id in picked.items():
                        if slot != position:
                            comparisons[slot]["global_tray_id"] = tray_id
                    used_tray_ids.update(picked.values())

            # Check if tray_info_idx is unique among available trays
            if req_tray_info_idx and not forced:
                idx_matches = [f for f in available if f.get("tray_info_idx") == req_tray_info_idx]
                if len(idx_matches) == 1:
                    # Unique tray_info_idx - only definitive when the colour matches too
                    cand = idx_matches[0]
                    cand_color = cand.get("color", "")
                    if (
                        not self._normalize_color_for_compare(req_color)
                        or self._normalize_color_for_compare(cand_color) == self._normalize_color_for_compare(req_color)
                        or self._colors_are_similar(cand_color, req_color)
                    ):
                        idx_match = cand
                    else:
                        idx_other_color = cand
                    logger.debug(
                        f"Matched filament slot {req.get('slot_id')} by unique tray_info_idx={req_tray_info_idx} "
                        f"-> tray {cand['global_tray_id']}{'' if idx_match else ' (other colour)'}"
                    )
                elif len(idx_matches) > 1:
                    # Multiple trays with same tray_info_idx - use color matching among them
                    logger.debug(
                        f"Non-unique tray_info_idx={req_tray_info_idx} found in {len(idx_matches)} trays, "
                        f"using color matching among trays: {[f['global_tray_id'] for f in idx_matches]}"
                    )
                    if prefer_lowest:
                        idx_matches.sort(key=lambda f: self._prefer_lowest_sort_key(f, inventory_remain_overrides))
                    # Use color matching within this subset
                    for f in idx_matches:
                        f_color = f.get("color", "")
                        if self._normalize_color_for_compare(f_color) == self._normalize_color_for_compare(req_color):
                            if not exact_match:
                                exact_match = f
                        elif self._colors_are_similar(f_color, req_color):
                            distance = self._color_distance(f_color, req_color)
                            if distance is not None and distance < similar_distance:
                                similar_match = f
                                similar_distance = distance
                        else:
                            distance = self._color_distance(f_color, req_color)
                            distance = float("inf") if distance is None else distance
                            if idx_other_color is None or distance < idx_other_distance:
                                idx_other_color = f
                                idx_other_distance = distance

            # If no idx match of the right colour yet, do standard type/color matching on all available trays
            if not forced and not idx_match and not exact_match and not similar_match:
                for f in available:
                    f_type = (f.get("type") or "").upper()
                    if canonical_filament_type(f_type) != canonical_filament_type(req_type):
                        continue

                    # Type matches - check color
                    f_color = f.get("color", "")
                    if self._normalize_color_for_compare(f_color) == self._normalize_color_for_compare(req_color):
                        if not exact_match:
                            exact_match = f
                    elif self._colors_are_similar(f_color, req_color):
                        # Nearest wins, not first-in-tray-order. `available` is
                        # already in the caller's order (slot order, or the
                        # prefer-lowest sort), and `<` keeps the earliest of
                        # equally close spools — so that order survives as the
                        # tie-break (#2804).
                        distance = self._color_distance(f_color, req_color)
                        if distance is not None and distance < similar_distance:
                            similar_match = f
                            similar_distance = distance
                    else:
                        distance = self._color_distance(f_color, req_color)
                        distance = float("inf") if distance is None else distance
                        if type_only_match is None or distance < type_only_distance:
                            type_only_match = f
                            type_only_distance = distance

            good = idx_match or exact_match or similar_match
            if good is None and not fallback_pass and (idx_other_color or type_only_match):
                queue.append((req, True))
                continue
            match = good or idx_other_color or type_only_match
            if match:
                used_tray_ids.add(match["global_tray_id"])
                comparisons.append({"slot_id": req.get("slot_id", 0), "global_tray_id": match["global_tray_id"]})
            else:
                comparisons.append({"slot_id": req.get("slot_id", 0), "global_tray_id": -1})
            # Which bucket won, always — not only under Prefer Lowest (#2804).
            # "Why did it pick that spool" is the question every wrong-filament
            # report starts with, and a `similar_color` win is now a ranked
            # choice among several eligible spools rather than whichever tray
            # came first, so it is worth being able to see after the fact.
            # Pairs with the "available (sorted)" log above when Prefer Lowest
            # is on (#1766).
            if match:
                bucket = (
                    "idx"
                    if idx_match is not None
                    else "exact_color"
                    if exact_match is not None
                    else "similar_color"
                    if similar_match is not None
                    else "idx_other_color"
                    if idx_other_color is not None
                    else "type_only"
                )
                logger.info(
                    "[ams-match] picked gtid=%s via %s for req slot=%s%s",
                    match["global_tray_id"],
                    bucket,
                    req.get("slot_id"),
                    f" (deltaE {similar_distance:.2f})" if bucket == "similar_color" else "",
                )
            else:
                logger.info(
                    "[ams-match] NO MATCH for req slot=%s (type=%r color=%r tii=%r%s)",
                    req.get("slot_id"),
                    req_type,
                    req_color,
                    req_tray_info_idx,
                    ", force color match" if forced else "",
                )

        # Build mapping array
        if not comparisons:
            return None

        max_slot_id = max(c["slot_id"] for c in comparisons)
        if max_slot_id <= 0:
            return None

        mapping = [-1] * max_slot_id
        for c in comparisons:
            slot_id = c["slot_id"]
            if slot_id and slot_id > 0:
                mapping[slot_id - 1] = c["global_tray_id"]

        return mapping

    def _mark_printer_dispatched(
        self,
        printer_id: int,
        pre_state: str | None,
        pre_subtask_id: str | None,
    ) -> None:
        """Record that a print command was just sent to ``printer_id``.

        Held until either the watchdog observes a state/subtask transition
        (success path) or the hard timeout expires. See ``_dispatch_holds``.
        """
        if not pre_state:
            # No pre_state means we can't detect a transition — fall back to a
            # pure time-based hold using empty string as a sentinel that won't
            # match any real printer state.
            pre_state = ""
        self._dispatch_holds[printer_id] = (time.monotonic(), pre_state, pre_subtask_id)

    def _release_dispatch_hold(self, printer_id: int) -> None:
        """Drop the dispatch hold for ``printer_id`` (called by the watchdog)."""
        self._dispatch_holds.pop(printer_id, None)

    def _printer_in_dispatch_hold(self, printer_id: int) -> bool:
        """True if ``printer_id`` is still inside its post-dispatch hold window.

        Returns False (and clears the hold) once any of these are true:
          - hard timeout (``_dispatch_max_hold``) has elapsed
          - the printer has transitioned out of pre_state and we're past the
            minimum cooldown
          - the printer's subtask_id has advanced past pre_subtask_id and we're
            past the minimum cooldown
        Otherwise the printer is held — caller should treat it as busy.
        """
        entry = self._dispatch_holds.get(printer_id)
        if not entry:
            return False
        started_at, pre_state, pre_subtask_id = entry
        elapsed = time.monotonic() - started_at

        if elapsed >= self._dispatch_max_hold:
            self._dispatch_holds.pop(printer_id, None)
            return False

        # Without a pre_state we can't detect a transition — fall back to the
        # min cooldown alone, then drop the hold.
        if not pre_state:
            if elapsed >= self._dispatch_min_cooldown:
                self._dispatch_holds.pop(printer_id, None)
                return False
            return True

        status = printer_manager.get_status(printer_id)
        current_state = getattr(status, "state", None) if status else None
        current_subtask_id = getattr(status, "subtask_id", None) if status else None
        transitioned = (current_state is not None and current_state != pre_state) or (
            pre_subtask_id is not None and current_subtask_id is not None and current_subtask_id != pre_subtask_id
        )

        if transitioned and elapsed >= self._dispatch_min_cooldown:
            self._dispatch_holds.pop(printer_id, None)
            return False

        return True

    async def _load_plate_changers(self, db: AsyncSession) -> None:
        """Read which printers count plates and which of them have none left (#3575).

        A capacity with no remaining count, or one whose count could not be
        booked, reads as empty: the safe side, since a plate changer with no
        plate left can damage the printer.
        """
        result = await db.execute(
            select(Printer.id, Printer.name, Printer.plates_remaining).where(Printer.plate_capacity.is_not(None))
        )
        rows = result.all()
        self._plate_changer_ids = {pid for pid, _name, _remaining in rows}
        self._plate_changer_empty = {
            pid: name or f"printer {pid}" for pid, name, remaining in rows if plate_changer_reads_empty(pid, remaining)
        }

    async def _load_no_sd_card(self, db: AsyncSession) -> None:
        """Read which connected printers say their card slot is empty (#3993).

        Every upload to one fails (550 on a P1S, 553 on an H2D), so a job sent
        there only spent its retries and failed; it now waits, saying why.
        """
        from backend.app.services.print_storage import reports_no_card

        rows = (await db.execute(select(Printer.id, Printer.name, Printer.model))).all()
        self._no_sd_card = {
            pid: name or f"printer {pid}"
            for pid, name, model in rows
            if printer_manager.is_connected(pid) and reports_no_card(printer_manager.get_status(pid), model)
        }

    async def _plate_changer_blocks_dispatch(self, db: AsyncSession, printer_id: int) -> bool:
        """Check, between the upload and the print command, that a plate changer can take the job (#3575).

        Reads the count fresh: the session is committed before the upload, and
        pysqlite does not open a transaction for a SELECT, so there is no stale
        snapshot to worry about. True when the
        printer counts plates and has none left (or its count could not be
        booked), or when its last print is still being closed out and the count
        may not include it yet.
        """
        row = (
            await db.execute(select(Printer.plate_capacity, Printer.plates_remaining).where(Printer.id == printer_id))
        ).first()
        if row is None or row.plate_capacity is None:
            return False
        return (
            row.plates_remaining is None
            or row.plates_remaining <= 0
            or is_count_unknown(printer_id)
            or is_count_pending(printer_id)
        )

    def _is_printer_idle(
        self, printer_id: int, require_plate_clear: bool = True, *, ignore_plate_clear: bool = False
    ) -> bool:
        """Check if a printer is connected and idle.

        ``require_plate_clear`` is the app setting, which a printer may override
        (#2860). ``ignore_plate_clear`` leaves the gate out whatever either says,
        for work that is not a print, such as drying.
        """
        if not printer_manager.is_connected(printer_id):
            logger.debug("Printer %d: not connected", printer_id)
            return False

        state = printer_manager.get_status(printer_id)
        if not state:
            logger.debug("Printer %d: no status available", printer_id)
            return False

        # Plate-clear gate: if the printer finished/failed a previous print and the user
        # hasn't acknowledged the plate was cleared, the queue must not dispatch the next
        # job — even if the printer currently reports IDLE. After Auto Off cycles the
        # printer, it boots back into IDLE with no memory of the previous finish; without
        # the persisted awaiting flag we'd bypass the confirmation prompt (#961).
        if not ignore_plate_clear and _plate_clear_holds(printer_id, require_plate_clear):
            logger.debug(
                "Printer %d: not idle — awaiting plate-clear acknowledgment (state=%s)",
                printer_id,
                state.state,
            )
            return False

        idle = state.state in ("IDLE", "FINISH", "FAILED")
        if not idle:
            logger.debug("Printer %d: not idle — state=%s", printer_id, state.state)
            return False

        # A filament load or unload is running (#4051). The print state stays IDLE
        # or FINISH through it, and on a P3C the hotend already reports the
        # filament loaded while the routine is still feeding and purging, so a
        # start sent then is refused by the printer.
        if getattr(state, "ams_status_main", 0) == AMS_MAIN_FILAMENT_CHANGE:
            logger.debug("Printer %d: not idle — filament change in progress", printer_id)
            return False

        # A print would run from the SD card the firmware is being written to.
        from backend.app.services.firmware_update import upload_in_progress

        if upload_in_progress(printer_id):
            logger.debug("Printer %d: not idle — firmware upload in progress", printer_id)
            return False
        return True

    @staticmethod
    def _pinned_hold_reason(printer_id: int, printer_name: str, require_plate_clear: bool) -> str:
        """Why a connected, non-idle printer cannot take this job, for the queue row (#3074).

        Only ever asked about a printer :meth:`_is_printer_idle` has just refused
        and that the fixed-printer branch has already found connected, so the two
        offline cases answer at their own exits and never arrive here.

        The default is the model-based branch's ``Busy:`` wording, which
        :meth:`_is_busy_only` reads as "resolves itself, stay quiet". That is also
        the right answer for the connected-but-no-telemetry second or two after a
        reconnect: the model-based branch has always reported it that way, and it
        is not something to wake anybody up for.

        A plate nobody has confirmed is the one case here that does not resolve
        itself — somebody has to walk over to the printer — so it is worded as
        itself and allowed to notify.
        """
        if _plate_clear_holds(printer_id, require_plate_clear):
            return f"Waiting for plate confirmation: {printer_name}"
        return f"Busy: {printer_name}"

    async def _get_setting(self, db: AsyncSession, key: str) -> str | None:
        """Read a setting value from the database."""
        result = await db.execute(select(Settings).where(Settings.key == key))
        setting = result.scalar_one_or_none()
        return setting.value if setting else None

    async def _get_bool_setting(self, db: AsyncSession, key: str, default: bool = False) -> bool:
        """Read a boolean setting from the database."""
        result = await db.execute(select(Settings).where(Settings.key == key))
        setting = result.scalar_one_or_none()
        if setting:
            return setting.value.lower() == "true"
        return default

    async def _get_int_setting(self, db: AsyncSession, key: str, default: int) -> int:
        """Read an int setting; falls back to default on missing/unparseable rows."""
        result = await db.execute(select(Settings).where(Settings.key == key))
        setting = result.scalar_one_or_none()
        if setting and setting.value:
            try:
                return int(setting.value)
            except ValueError:
                pass
        return default

    async def _get_optional_int_setting(
        self,
        db: AsyncSession,
        key: str,
        default: int | None,
        *,
        min_value: int | None = None,
        max_value: int | None = None,
    ) -> int | None:
        """Read an int setting that may be unset on purpose (#3587).

        Missing row: ``default``. A stored "None" or "" is the user's "no
        limit": None. An unparseable value, or one outside ``min_value`` ..
        ``max_value``, falls back to ``default``.
        """
        result = await db.execute(select(Settings).where(Settings.key == key))
        setting = result.scalar_one_or_none()
        if setting is None:
            return default
        value = (setting.value or "").strip()
        if value in ("", "None"):
            return None
        try:
            number = int(value)
        except ValueError:
            return default
        if (min_value is not None and number < min_value) or (max_value is not None and number > max_value):
            return default
        return number

    async def _get_drying_presets(self, db: AsyncSession) -> dict[str, dict[str, int]]:
        """Get drying presets (user-configured or built-in defaults)."""
        return await load_material_table(db)

    async def _get_humidity_thresholds(self, db: AsyncSession) -> dict[str, int]:
        """Per-filament humidity thresholds (#1605).

        Returns the user-configured overrides map keyed by normalized filament
        type (uppercase base, e.g. ``PLA``, ``ASA``) plus a ``default`` key for
        unknown / unmapped types. Empty / unset → empty dict, in which case
        callers fall back to ``ams_humidity_fair``.
        """
        result = await db.execute(select(Settings).where(Settings.key == "ams_humidity_thresholds"))
        setting = result.scalar_one_or_none()
        if not setting or not setting.value:
            return {}
        try:
            data = json.loads(setting.value)
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, int] = {}
        for key, value in data.items():
            try:
                out[str(key).upper() if key != "default" else "default"] = int(value)
            except (TypeError, ValueError):
                continue
        return out

    # Materials whose AMS spelling differs from the table keys (#3067). Shared
    # with the drying plan, which needs the same resolution (#3892).
    FILAMENT_KEY_ALIASES: dict[str, str] = MATERIAL_KEY_ALIASES

    @classmethod
    def _resolve_filament_key(cls, tray_type: str | None, table: Mapping[str, object]) -> str | None:
        """The key in *table* that answers for this tray's material, or None.

        The drying plan's ``resolve_material_key``: exact match, then the suffix
        dropped, then the polyamide aliases (#3067). The chamber targets and the
        humidity thresholds resolve through it too, so all of them agree.
        """
        return resolve_material_key(tray_type, table)

    @staticmethod
    def resolve_humidity_threshold(trays: list[dict], thresholds: dict[str, int], fallback: int) -> int:
        """Resolve the effective humidity threshold for an AMS unit (#1605).

        For mixed filament types loaded into one AMS, returns the most
        restrictive (lowest) threshold across all loaded tray types — matches
        the conservative-params strategy already used for drying temp/hours.
        Empty / unloaded trays contribute no constraint. Unknown types use the
        ``default`` key, falling through to ``fallback`` (= ``ams_humidity_fair``)
        when no per-type map is configured at all.
        """
        default = thresholds.get("default", fallback)
        if not thresholds:
            return fallback
        candidates: list[int] = []
        for tray in trays:
            tray_type = str(tray.get("tray_type") or "").strip()
            if not tray_type:
                continue
            # A composite carries its base material's threshold when it has no
            # row of its own, the same way it takes its drying preset (#3067).
            key = PrintScheduler._resolve_filament_key(tray_type, thresholds)
            candidates.append(thresholds[key] if key is not None else default)
        if not candidates:
            return default
        return min(candidates)

    async def _check_filament_low(self, db: AsyncSession) -> None:
        """Alert on AMS slots whose assigned spool has crossed its low-stock threshold (#2913).

        ``on_filament_low`` has had a column, a schema field, a route, a template
        and a UI toggle since the notification system was built, and no caller --
        so the toggle could be switched on and could never fire. This is the
        producer.

        No new setting. ``low_stock_threshold`` (default 20%) with the per-spool
        ``low_stock_threshold_pct`` override is already exactly this decision:
        already configurable, already surfaced, already driving the Inventory
        page's Low Stock count. The AMS ``remain`` percentage is deliberately not
        consulted -- it has been measured up to 56 points out against a scale,
        which is not a number to page someone on.

        Only slots with an assigned spool produce an event. A slot Bambuddy
        cannot resolve to a spool has no remaining weight it can stand behind,
        and guessing one is how the remain percentage would have got in.
        """
        # Time-gated rather than run on every pass. run() sleeps
        # _fast_check_interval -- 3 seconds -- on any productive pass, and the
        # early-return path counts as productive while an upload is in flight
        # (#2602), so an unthrottled check would re-read the whole spool
        # collection every 3 seconds for the length of a batch drain. In
        # Spoolman mode that is a request storm against a third-party service,
        # which is the thing this producer's design note argues against; and
        # when Spoolman is down, _get_with_retry burns ~16 s inside
        # check_queue holding the scheduler's session, so the outage would
        # throttle the print queue itself. A low spool is not a 3-second
        # concern -- the idle interval is the natural resolution.
        now = time.monotonic()
        if now < self._filament_low_next_check:
            return
        self._filament_low_next_check = now + _FILAMENT_LOW_MIN_INTERVAL

        await self._load_filament_low_notified()
        before = (set(self._notified_filament_low), set(self._relayed_filament_low))
        try:
            await self._check_filament_low_slots(db)
        finally:
            if (self._notified_filament_low, self._relayed_filament_low) != before:
                await self._save_filament_low_notified()

    async def _load_filament_low_notified(self) -> None:
        """Restore the low-filament alerts sent before the restart (#3877).

        A failed read only costs that protection once: it is logged and not
        retried, so the check is not held up by it.
        """
        if self._filament_low_loaded:
            return
        self._filament_low_loaded = True
        from backend.app.services.filament_low_notified import NOTIFY, RELAY, load_filament_low_notified

        try:
            loaded = await load_filament_low_notified()
        except Exception as e:
            logger.warning("Could not load the low-filament alerts already sent: %s", e)
            return
        self._notified_filament_low |= loaded[NOTIFY]
        self._relayed_filament_low |= loaded[RELAY]

    async def _save_filament_low_notified(self) -> None:
        """Store the low-filament alerts sent so far (#3877).

        A failed write only costs that protection for the next restart, so it is
        logged and the check goes on.
        """
        from backend.app.services.filament_low_notified import NOTIFY, RELAY, save_filament_low_notified

        try:
            await save_filament_low_notified(
                lambda: {NOTIFY: self._notified_filament_low, RELAY: self._relayed_filament_low}
            )
        except Exception as e:
            logger.warning("Could not store the low-filament alerts already sent: %s", e)

    async def _check_filament_low_slots(self, db: AsyncSession) -> None:
        """The body of ``_check_filament_low``, after its time gate."""
        from backend.app.models.spool import Spool

        try:
            # on_filament_low defaults to off on every provider, so on most
            # installs nobody wants this alert. Without this the check would
            # still read every assigned spool each interval -- the whole
            # collection over HTTP in Spoolman mode -- for an event that is
            # switched off. One query against the provider table settles it
            # before any spool work, the same guard the bed-cooled waiter uses.
            # No printer_id: this asks whether any provider wants the event at
            # all; per-printer scoping is applied when the event is sent.
            #
            # While nobody wants it, no pass sees a slot go back above its
            # threshold, so nothing can re-arm; a spool refilled under the same
            # id in that time would stay silenced until a restart. Forgetting
            # what was sent is right anyway: whoever switches the event back on
            # is told about the spools that are low now.
            #
            # The MQTT relay publishes the same event, so a connected relay is
            # reason enough to run the check. Its record is forgotten when the
            # relay is switched off, not when the broker drops: a reconnect must
            # not re-send every low slot.
            notify = bool(await notification_service._get_providers_for_event(db, "on_filament_low", fleet_wide=True))
            relay = mqtt_relay.enabled and mqtt_relay.connected
            if not notify:
                self._notified_filament_low.clear()
            if not mqtt_relay.enabled:
                self._relayed_filament_low.clear()
            if not notify and not relay:
                return

            global_threshold = await self._get_low_stock_threshold(db)
            spoolman_on = await self._get_bool_setting(db, "spoolman_enabled")

            # (printer_id, ams_id, tray_id, spool_id) -> (remaining_pct, threshold, colour name, the spool)
            slots: _FilamentLowSlots = {}

            if spoolman_on:
                slots = await self._filament_low_slots_spoolman(db, global_threshold)
            else:
                rows = (
                    await db.execute(
                        select(SpoolAssignment, Spool)
                        .join(Spool, SpoolAssignment.spool_id == Spool.id)
                        # An archived spool is not stock. The Inventory page's
                        # Low Stock count skips them (InventoryPage.tsx:1089)
                        # and get_all_spools without allow_archived already
                        # excludes them in Spoolman mode, so without this the
                        # internal path is the only one that alerts on them.
                        .where(Spool.archived_at.is_(None))
                    )
                ).all()
                for assignment, spool in rows:
                    pct = _remaining_percent(spool.label_weight, spool.weight_used)
                    if pct is None:
                        continue
                    threshold = float(spool.low_stock_threshold_pct or global_threshold)
                    slots[(assignment.printer_id, assignment.ams_id, assignment.tray_id, spool.id)] = (
                        pct,
                        threshold,
                        spool.color_name,
                        NotificationFilament(
                            type=spool.material or None,
                            color_hex=spool.rgba,
                            color_name=spool.color_name,
                            extra_colors=spool.extra_colors,
                        ),
                    )

            if not slots:
                # Nothing resolvable this pass. Deliberately not clearing the
                # notified set: a Spoolman that is briefly unreachable would
                # otherwise re-alert on every spool as soon as it came back.
                return

            await self._emit_filament_low(db, slots, notify=notify, relay=relay)
        except Exception as e:
            logger.warning("Low-filament check failed: %s", e, exc_info=True)

    async def _get_low_stock_threshold(self, db: AsyncSession) -> float:
        """The global low-stock percentage, defaulting to the schema's 20.0."""
        raw = (await db.execute(select(Settings).where(Settings.key == "low_stock_threshold"))).scalar_one_or_none()
        if raw is None or raw.value is None:
            return 20.0
        try:
            value = float(raw.value)
        except (TypeError, ValueError):
            return 20.0
        return value if 0 < value <= 100 else 20.0

    async def _filament_low_slots_spoolman(self, db: AsyncSession, global_threshold: float) -> _FilamentLowSlots:
        """Resolve Spoolman-mode slots to (remaining %, threshold, colour name).

        Spoolman spools carry no per-spool override -- ``low_stock_threshold_pct``
        is a column on Bambuddy's own spool table and has no Spoolman equivalent,
        so the global threshold is the only one that applies here. That matches
        what the Inventory page already does in this mode.

        One ``get_all_spools`` call covers every slot rather than a request per
        spool. Archived spools do not appear -- ``get_all_spools`` excludes them
        without ``allow_archived`` -- which is the behaviour the internal path
        has to ask for explicitly.

        An unreachable Spoolman returns no slots rather than raising. It is an
        ordinary state for a third-party service, not an error in this pass: the
        caller's "nothing resolvable" branch already leaves the notified set
        alone, which is exactly right here, whereas letting it reach the broad
        ``except`` would write a full traceback every time the check runs.
        """
        from backend.app.api.routes._spoolman_helpers import _map_spoolman_spool
        from backend.app.services.spoolman import SpoolmanUnavailableError, get_spoolman_client

        assignments = (await db.execute(select(SpoolmanSlotAssignment))).scalars().all()
        if not assignments:
            return {}

        client = await get_spoolman_client()
        if client is None:
            return {}

        try:
            all_spools = await client.get_all_spools()
        except SpoolmanUnavailableError as e:
            logger.debug("Low-filament check skipped, Spoolman unreachable: %s", e)
            return {}

        by_id: dict[int, dict] = {}
        for raw in all_spools:
            raw_id = raw.get("id")
            if isinstance(raw_id, int):
                by_id[raw_id] = raw

        slots: _FilamentLowSlots = {}
        for assignment in assignments:
            raw = by_id.get(assignment.spoolman_spool_id)
            if raw is None:
                continue
            try:
                mapped = _map_spoolman_spool(raw)
            except ValueError:
                continue
            pct = _remaining_percent(mapped.get("label_weight"), mapped.get("weight_used"))
            if pct is None:
                continue
            key = (assignment.printer_id, assignment.ams_id, assignment.tray_id, assignment.spoolman_spool_id)
            slots[key] = (
                pct,
                global_threshold,
                mapped.get("color_name"),
                NotificationFilament(
                    type=mapped.get("material") or None,
                    color_hex=mapped.get("rgba"),
                    color_name=mapped.get("color_name"),
                    extra_colors=mapped.get("extra_colors"),
                ),
            )
        return slots

    async def _emit_filament_low(
        self,
        db: AsyncSession,
        slots: _FilamentLowSlots,
        *,
        notify: bool = True,
        relay: bool = False,
    ) -> None:
        """Send one notification and/or MQTT relay event per slot that has newly crossed its threshold."""
        printers: dict[int, Printer] = {}
        for key, (pct, threshold, color, spool_filament) in slots.items():
            printer_id, ams_id, tray_id, spool_id = key
            if pct >= threshold:
                # Back above the line: re-arm rather than expire on a timer, so a
                # refilled slot can alert again and a spool sitting just under the
                # threshold stays quiet.
                self._notified_filament_low.discard(key)
                self._relayed_filament_low.discard(key)
                continue
            send_notification = notify and key not in self._notified_filament_low
            # Only while connected, so a crossing the relay missed reaches it
            # after the reconnect.
            send_relay = relay and key not in self._relayed_filament_low
            if not send_notification and not send_relay:
                continue
            # Marked before sending, which is a choice rather than the only
            # option, and it is the opposite failure mode from the one the
            # debounce argues against: one transient provider failure loses this
            # alert until the spool goes back above the threshold and crosses it
            # again. Marking after a successful send would trade that for
            # re-alerting on every pass while a provider is down -- which is the
            # repetition the whole debounce exists to prevent, and the louder of
            # the two failures. A spool that is low stays low, so the next real
            # signal is not far away; a provider stuck retrying is a signal that
            # never stops.
            if send_notification:
                self._notified_filament_low.add(key)
            if send_relay:
                self._relayed_filament_low.add(key)

            if printer_id not in printers:
                printer = (await db.execute(select(Printer).where(Printer.id == printer_id))).scalar_one_or_none()
                if printer is None:
                    continue
                printers[printer_id] = printer
            printer = printers[printer_id]
            slot = _ams_slot_label(ams_id, tray_id, printer_tray_layout(printer_id, printer_manager))
            if send_notification:
                try:
                    await notification_service.on_filament_low(
                        printer_id,
                        printer.name,
                        slot,
                        int(pct),
                        db,
                        color=color,
                        filament=dataclasses.replace(spool_filament, slot=slot) if spool_filament else None,
                    )
                except Exception as e:
                    logger.warning("Low-filament notification failed for slot %s: %s", key, e)
            if send_relay:
                try:
                    await mqtt_relay.on_filament_low(
                        printer_id, printer.name, printer.serial_number, slot, int(pct), color, spool_id
                    )
                except Exception as e:
                    logger.warning("Low-filament MQTT relay event failed for slot %s: %s", key, e)

    async def _check_stock_forecast(self, db: AsyncSession) -> None:
        """Alert when a filament SKU reaches its reorder point or is about to break (#2955).

        ``on_stock_reorder_alert`` and ``on_stock_break_alert`` have had a column,
        a schema field, a template and a UI toggle, and nothing that computes the
        condition -- the Forecast panel does it in the browser, so with no page
        open nothing could ever alert. This runs the same arithmetic
        (``stock_forecast``) from the scheduler loop.

        An alert is sent when a SKU *moves into* a condition, once, and again
        after the condition has cleared. A SKU that worsens from reorder to break
        alerts again as a break, because the panel treats the two as exclusive; one
        that eases from break back to reorder does not alert again.
        A SKU with alerts snoozed is treated as not alerting, so un-snoozing it
        while it is still low tells you.

        Time-gated to hourly for the reasons ``_check_filament_low`` is gated: the
        loop runs every 3 s while an upload is in flight, and the whole spool
        collection is read over HTTP in Spoolman mode. Both events default to off
        on every provider, so nothing is read unless a provider wants one.
        """
        now = time.monotonic()
        if now < self._stock_forecast_next_check:
            return
        self._stock_forecast_next_check = now + _STOCK_FORECAST_MIN_INTERVAL

        try:
            if self._stock_alerts_persisted is None:
                await self._load_stock_alerts(db)
            wanted = {
                "reorder": bool(
                    await notification_service._get_providers_for_event(db, "on_stock_reorder_alert", fleet_wide=True)
                ),
                "break": bool(
                    await notification_service._get_providers_for_event(db, "on_stock_break_alert", fleet_wide=True)
                ),
            }
            if not any(wanted.values()):
                # Nobody wants either event. Forget what was sent, so whoever
                # switches one on is told about the SKUs that are low now.
                self._notified_stock_alerts.clear()
                await self._save_stock_alerts(db)
                return

            forecasts = await self._stock_forecasts(db)
            if forecasts is None:
                # Spoolman unreachable. Deliberately not clearing the notified
                # set: a brief outage would otherwise re-alert every SKU when it
                # came back.
                return

            await self._emit_stock_alerts(db, forecasts, wanted)
            await self._save_stock_alerts(db)
        except Exception as e:
            logger.warning("Stock forecast check failed: %s", e, exc_info=True)

    def _serialize_stock_alerts(self) -> str:
        """The notified set as JSON, in a fixed order so an unchanged set compares equal."""
        rows = sorted([list(key), kind, sorted(events)] for key, (kind, events) in self._notified_stock_alerts.items())
        return json.dumps(rows)

    async def _load_stock_alerts(self, db: AsyncSession) -> None:
        """Read the notified set saved by the last run, once per process.

        A missing or unreadable row is an empty set: the worst that does is one
        repeat of what a restart used to cause every time.
        """
        raw = (await db.execute(select(Settings).where(Settings.key == _STOCK_ALERTS_SETTING_KEY))).scalar_one_or_none()
        loaded: dict[stock_forecast.SkuKey, tuple[str, frozenset[str]]] = {}
        if raw and raw.value:
            try:
                for key, kind, events in json.loads(raw.value):
                    if len(key) == 4 and kind in ("reorder", "break"):
                        loaded[tuple(str(part) for part in key)] = (kind, frozenset(str(e) for e in events))
            except (ValueError, TypeError):
                logger.warning("Ignoring unreadable %s setting", _STOCK_ALERTS_SETTING_KEY)
                loaded = {}
        self._notified_stock_alerts = loaded
        self._stock_alerts_persisted = self._serialize_stock_alerts()

    async def _save_stock_alerts(self, db: AsyncSession) -> None:
        """Write the notified set to its settings row if it changed since it was last read or written."""
        serialized = self._serialize_stock_alerts()
        if serialized == self._stock_alerts_persisted:
            return
        from backend.app.core.db_dialect import upsert_setting

        await upsert_setting(db, Settings, _STOCK_ALERTS_SETTING_KEY, serialized)
        await db.commit()
        self._stock_alerts_persisted = serialized

    async def _stock_forecasts(self, db: AsyncSession) -> stock_forecast.ForecastMap | None:
        """Forecast every active SKU in whichever inventory mode is on. None if it cannot be read."""
        from backend.app.models.filament_sku_settings import FilamentSkuSettings

        global_lead_time = max(0, await self._get_int_setting(db, "forecast_global_lead_time_days", default=0))
        sku_rows = (await db.execute(select(FilamentSkuSettings))).scalars().all()
        sku_settings = {
            stock_forecast.sku_key(row.material, row.subtype, row.brand, row.color_name): stock_forecast.SkuSettings(
                lead_time_days=row.lead_time_days,
                safety_margin_value=row.safety_margin_value,
                safety_margin_unit=row.safety_margin_unit,
                alerts_snoozed=bool(row.alerts_snoozed),
            )
            for row in sku_rows
        }

        if await self._get_bool_setting(db, "spoolman_enabled"):
            spools = await self._stock_spools_spoolman()
            if spools is None:
                return None
            # The Spoolman spools' own rows (#3407), keyed by Spoolman id. Never
            # the built-in ones: a Spoolman id that matches a local spool id
            # (left over from before Spoolman was switched on) would borrow an
            # unrelated spool's history (#3406).
            history = await self._stock_usage_history(db, spoolman=True)
            history = {
                spool.id: stock_forecast.own_records(spool, history[spool.id])
                for spool in spools
                if spool.id in history
            }
        else:
            spools = await self._stock_spools_internal(db)
            history = await self._stock_usage_history(db)

        return stock_forecast.forecast_all(spools, history, sku_settings, global_lead_time, utcnow_naive())

    async def _stock_spools_internal(self, db: AsyncSession) -> list[stock_forecast.StockSpool]:
        from backend.app.models.spool import Spool

        # Every spool: stock, the recently archived ones that count towards the
        # rate, and the older ones that tell it the SKU was in use before its
        # window (#3407). stock_forecast.forecast_all sorts them.
        rows = (await db.execute(select(Spool))).scalars().all()
        return [
            stock_forecast.StockSpool(
                id=spool.id,
                material=spool.material,
                subtype=spool.subtype,
                brand=spool.brand,
                color_name=spool.color_name,
                label_weight=float(spool.label_weight or 0),
                weight_used=float(spool.weight_used or 0),
                weight_used_baseline=float(spool.weight_used_baseline or 0),
                created_at=spool.created_at,
                archived_at=spool.archived_at,
                last_used_at=spool.last_used,
            )
            for spool in rows
        ]

    async def _stock_usage_history(
        self, db: AsyncSession, *, spoolman: bool = False
    ) -> dict[int, list[stock_forecast.UsageRecord]]:
        """Usage rows by spool id, for one inventory: its own ids, as the forecast
        panel reads them from the usage endpoint."""
        from backend.app.models.spool_usage_history import SpoolUsageHistory

        spool_id = SpoolUsageHistory.spoolman_spool_id if spoolman else SpoolUsageHistory.spool_id
        rows = (
            await db.execute(
                select(spool_id, SpoolUsageHistory.created_at, SpoolUsageHistory.weight_used)
                .where(
                    SpoolUsageHistory.spoolman_spool_id.is_not(None)
                    if spoolman
                    else SpoolUsageHistory.spoolman_spool_id.is_(None)
                )
                .order_by(SpoolUsageHistory.created_at.desc())
                .limit(_STOCK_FORECAST_HISTORY_LIMIT)
            )
        ).all()
        history: dict[int, list[stock_forecast.UsageRecord]] = {}
        for spool_id, created_at, weight_used in rows:
            # A deleted spool's usage forecasts no stock. Skipped here rather than
            # filtered before the limit, so the window matches the forecast panel's.
            if created_at is None or spool_id is None:
                continue
            history.setdefault(spool_id, []).append(stock_forecast.UsageRecord(created_at, float(weight_used or 0)))
        return history

    async def _stock_spools_spoolman(self) -> list[stock_forecast.StockSpool] | None:
        """Spoolman's spools in the forecast's shape, or None when Spoolman cannot be reached.

        Archived ones too: a recently used-up spool counts towards its SKU's
        rate (#3399). ``_map_spoolman_spool`` is the same mapping the Inventory
        page (and so the panel) reads; it dates archiving by the spool's last
        use, as Spoolman records no archive date.
        """
        from backend.app.api.routes._spoolman_helpers import _map_spoolman_spool
        from backend.app.services.spoolman import SpoolmanUnavailableError, get_spoolman_client

        client = await get_spoolman_client()
        if client is None:
            logger.debug("Stock forecast skipped, no Spoolman client (spoolman_enabled without a URL?)")
            return None
        try:
            raw_spools = await client.get_all_spools(allow_archived=True)
        except SpoolmanUnavailableError as e:
            logger.debug("Stock forecast skipped, Spoolman unreachable: %s", e)
            return None

        spools: list[stock_forecast.StockSpool] = []
        for raw in raw_spools:
            try:
                mapped = _map_spoolman_spool(raw)
            except ValueError:
                continue
            created_at = _spoolman_time(mapped.get("created_at"))
            archived_at = None
            if raw.get("archived"):
                # Archived without a date to tell when: not stock, and too old to
                # count towards the rate.
                archived_at = _spoolman_time(mapped.get("archived_at")) or datetime(1970, 1, 1, tzinfo=timezone.utc)
            spools.append(
                stock_forecast.StockSpool(
                    id=mapped["id"],
                    material=mapped["material"],
                    subtype=mapped.get("subtype"),
                    brand=mapped.get("brand"),
                    color_name=mapped.get("color_name"),
                    label_weight=float(mapped.get("label_weight") or 0),
                    weight_used=float(mapped.get("weight_used") or 0),
                    weight_used_baseline=float(mapped.get("weight_used_baseline") or 0),
                    created_at=created_at,
                    archived_at=archived_at,
                    first_used_at=_spoolman_time(mapped.get("first_used")),
                    last_used_at=_spoolman_time(mapped.get("last_used")),
                    color_name_is_synthesized=bool(mapped.get("color_name_is_synthesized")),
                )
            )
        return spools

    async def _emit_stock_alerts(
        self,
        db: AsyncSession,
        forecasts: stock_forecast.ForecastMap,
        wanted: dict[str, bool],
    ) -> None:
        """Send the notifications for each SKU that has moved into a stock alert condition.

        A SKU in break has also reached its reorder point, so both events apply to
        it: the break event goes to providers that have it on, and the reorder event
        to the providers that have only that one on. A provider with both on gets the
        break and no second message.

        What is remembered per SKU is the condition and which events had a
        subscriber when it was sent. An event with no subscriber is forgotten, so
        switching it on later reports the SKUs already in that condition.
        """
        active_events = {event for event, on in wanted.items() if on}
        for key, (forecast, spool) in forecasts.items():
            kind: str | None = None
            if not forecast.snoozed:
                if forecast.stock_break_alert:
                    kind = "break"
                elif forecast.reorder_alert:
                    kind = "reorder"
            applicable = {"break": {"break", "reorder"}, "reorder": {"reorder"}}.get(kind or "", set())
            events = applicable & active_events
            if not events:
                self._notified_stock_alerts.pop(key, None)
                continue

            previous = self._notified_stock_alerts.get(key)
            told = (previous[1] & active_events) if previous else frozenset()
            # Trimmed to the events this condition can send. That is what makes easing from
            # break back to reorder silent (the reorder event was told with the break) and
            # worsening again news again (the break event is no longer remembered).
            self._notified_stock_alerts[key] = (kind, frozenset((told | events) & applicable))
            # Recorded before sending, for the reason _emit_filament_low gives: a
            # provider that is down should lose this alert, not repeat it every hour.
            to_send = events - told

            # Both flags imply a positive rate and so a day count.
            days_left = forecast.days_remaining if forecast.days_remaining is not None else 0
            rate = forecast.daily_rate_g if forecast.daily_rate_g is not None else 0.0
            color = None if spool.color_name_is_synthesized else spool.color_name
            try:
                if "break" in to_send:
                    await notification_service.on_stock_break_alert(
                        spool.material,
                        spool.brand,
                        forecast.remaining_g,
                        rate,
                        days_left,
                        forecast.effective_lead_time_days,
                        db,
                        subtype=spool.subtype,
                        color=color,
                    )
                if "reorder" in to_send:
                    await notification_service.on_stock_reorder_alert(
                        spool.material,
                        spool.brand,
                        forecast.remaining_g,
                        rate,
                        days_left,
                        db,
                        subtype=spool.subtype,
                        color=color,
                        skip_break_subscribers=kind == "break",
                    )
            except Exception as e:
                logger.warning("Stock %s notification failed for %s: %s", kind, key, e)

        # A SKU with no spools left is no longer alerting.
        for key in [k for k in self._notified_stock_alerts if k not in forecasts]:
            del self._notified_stock_alerts[key]

    @staticmethod
    async def _creator_printer_scope(db: AsyncSession, user_id: int | None) -> PrinterScope:
        """The printers a job's creator may use (#1727), as the queue pass reads them."""
        from backend.app.core.auth import is_auth_enabled

        if user_id is None or not await is_auth_enabled(db):
            return ALL_PRINTERS
        return await resolve_user_id_printer_scope(db, user_id)

    async def _model_job_printer_ids(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        scope: PrinterScope,
        cache: dict[tuple[str, str | None, int | None], set[int]],
    ) -> set[int]:
        """Every printer an "Any <model>" job could land on: the active printers
        of each of its candidate models, in its location, that its creator may use.

        ``cache`` holds one lookup per model, location and creator for the pass,
        so a long queue of model jobs does not query once per job.

        A printer whose last known nozzle cannot print the file is left out
        (#3536): the job stays pending there, so it must not hold drying off."""
        printer_ids: set[int] = set()
        for candidate in _candidates_for(item):
            if not candidate.target_model:
                continue
            key = (candidate.target_model, item.target_location, item.created_by_id)
            if key not in cache:
                printers = await self._printers_for_model(db, candidate.target_model, item.target_location, scope)
                cache[key] = {printer.id for printer in printers}
            # #3536: a job with no fitting nozzle now stays pending instead of
            # failing at once, so it must not count for a printer whose last
            # known nozzle cannot print it (it would block or trigger drying
            # there for good). Unknown nozzle fits (fail-safe). The cache stays
            # per model; the filter runs per candidate, not per cache entry.
            printer_ids |= {
                pid
                for pid in cache[key]
                if _wrong_nozzle_label(
                    "",
                    printer_manager.get_status(pid),
                    candidate.sliced_nozzle,
                    candidate.extruder_nozzles,
                    candidate.extruder_flows,
                )
                is None
            }
        return printer_ids

    async def _check_auto_drying(
        self,
        db: AsyncSession,
        queue_items: list[PrintQueueItem],
        dispatching_printers: set[int],
    ):
        """Start drying on idle printers based on humidity.

        Three modes (can all be enabled independently):
        - queue_drying_enabled: Dry between scheduled queue prints
        - ambient_drying_enabled: Dry any idle printer when humidity is high, regardless of queue
        - print_drying_enabled: Also evaluate printers that are currently printing,
          when model+firmware supports "Print While Drying" (gated by
          supports_drying_while_printing). Each spool's temperature is then
          capped for drying while printing: by Bambu Studio's printing,
          softening and heat distortion temperatures where it has a profile,
          else at max(40, preset_temp - 5) (drying_plan, #3892).
        """
        queue_drying_enabled = await self._get_bool_setting(db, "queue_drying_enabled")
        ambient_drying_enabled = await self._get_bool_setting(db, "ambient_drying_enabled")
        print_drying_enabled = await self._get_bool_setting(db, "print_drying_enabled")
        sustained_minutes = await self._get_int_setting(db, "ambient_drying_sustained_minutes", default=0)
        # The wait belongs to ambient drying: the settings UI only shows it while
        # ambient drying is on, so a value left behind when ambient is turned off
        # must not keep delaying the one path that still reaches the wait gate
        # without it (a mid-print start under print_drying).
        sustained_wait_active = sustained_minutes > 0 and ambient_drying_enabled
        # Clear every streak as soon as the wait is inactive. An early return (or
        # an already-drying unit) may otherwise skip the per-unit cleanup and let
        # a quick toggle-on inherit an old streak.
        if not sustained_wait_active:
            self._auto_dry_above.clear()
        if not queue_drying_enabled and not ambient_drying_enabled:
            # Stop active drying on all printers if both features disabled
            if self._drying_in_progress:
                for pid in list(self._drying_in_progress):
                    if pid in self._scheduled_drying_printer_ids:
                        continue
                    logger.info("Auto-drying: printer %d — stopping, auto-drying disabled", pid)
                    await self._stop_drying(pid)
            return

        # Update drying state from printer status (handles backend restart)
        self._sync_drying_state()

        # Find printers with scheduled items (for queue drying mode)
        # An "Any <model>" job counts for every printer it could land on.
        printers_with_scheduled: set[int] = set()
        # Printers with a job that could start now: the ones block mode keeps
        # a new cycle off. A job waiting for its start time is what queue
        # drying dries ahead of.
        printers_with_ready_items: set[int] = set()
        now_utc = datetime.now(timezone.utc)
        creator_scopes: dict[int | None, PrinterScope] = {}
        model_printers: dict[tuple[str, str | None, int | None], set[int]] = {}
        for item in queue_items:
            if item.printer_id:
                item_printers = {item.printer_id}
            elif item.target_model or item.variants:
                if item.created_by_id not in creator_scopes:
                    creator_scopes[item.created_by_id] = await self._creator_printer_scope(db, item.created_by_id)
                item_printers = await self._model_job_printer_ids(
                    db, item, creator_scopes[item.created_by_id], model_printers
                )
            else:
                continue
            if item.scheduled_time and not item.manual_start:
                printers_with_scheduled |= item_printers
            sched = item.scheduled_time
            if sched is not None and sched.tzinfo is None:
                sched = sched.replace(tzinfo=timezone.utc)
            if sched is None or sched <= now_utc:
                printers_with_ready_items |= item_printers

        # If only queue mode is on and no printers have scheduled items, stop drying
        # (but skip this short-circuit when print_drying_enabled is on — busy printers
        # may still be eligible for mid-print drying regardless of queue state).
        if not ambient_drying_enabled and not printers_with_scheduled and not print_drying_enabled:
            for pid in list(self._drying_in_progress):
                if pid in self._scheduled_drying_printer_ids:
                    continue
                logger.info("Auto-drying: printer %d — stopping, no scheduled prints in queue", pid)
                await self._stop_drying(pid)
            return

        # Get humidity threshold (global fallback)
        result = await db.execute(select(Settings).where(Settings.key == "ams_humidity_fair"))
        setting = result.scalar_one_or_none()
        global_humidity_threshold = int(setting.value) if setting else 60

        # Per-filament humidity threshold overrides (#1605). Empty → fall back
        # to the global threshold for every AMS unit.
        per_type_thresholds = await self._get_humidity_thresholds(db)

        # Get drying presets
        presets = await self._get_drying_presets(db)

        # Determine if drying should be skipped for printers with pending items
        block_for_drying = await self._get_bool_setting(db, "queue_drying_block")

        # Get all active printers
        all_printers = await db.execute(select(Printer).where(Printer.is_active.is_(True)))
        for printer in all_printers.scalars():
            pid = printer.id

            # Resolve model+firmware up front — needed to decide whether this printer
            # qualifies for mid-print drying (busy printer on capable hardware).
            state = printer_manager.get_status(pid)
            if not state:
                logger.debug("Auto-drying: printer %d skipped — no state", pid)
                continue
            model = printer_manager.get_model(pid)
            firmware = state.firmware_version

            # "Mid-print" has to mean the printer is actually printing (#2801).
            # It used to be inferred from the dispatch set, which also holds
            # printers that merely could not be dispatched to -- so a printer
            # sitting in FINISH behind an unacknowledged plate was treated as
            # printing, had its drying temperature capped by the mid-print
            # spool protection, and was logged as (mid-print) while idle.
            is_printing = state.state in _ACTIVE_PRINT_STATES
            mid_print = is_printing and print_drying_enabled and supports_drying_while_printing(model, firmware)

            # A printer whose print is running or imminent is left alone unless
            # it can dry through it. `dispatching_printers` is deliberately the
            # narrow set: running, held post-dispatch, or mid-upload.
            if (is_printing or pid in dispatching_printers) and not mid_print:
                logger.debug("Auto-drying: printer %d skipped — printing or about to", pid)
                continue

            if not mid_print:
                # In queue-only mode, only dry printers that have scheduled prints
                if not ambient_drying_enabled and pid not in printers_with_scheduled:
                    if self._drying_in_progress.get(pid) and pid not in self._scheduled_drying_printer_ids:
                        logger.info("Auto-drying: printer %d — stopping, no scheduled prints for this printer", pid)
                        await self._stop_drying(pid)
                    logger.debug("Auto-drying: printer %d skipped — no scheduled prints", pid)
                    continue
                # When block mode is on, don't START new drying on printers with
                # a job that could start now: the cycle would hold it. One
                # scheduled for later may pre-dry; if the cycle is still running
                # at its time, the hold applies then. Already-drying printers go
                # through so humidity auto-stop logic still runs.
                if block_for_drying and pid in printers_with_ready_items and not self._drying_in_progress.get(pid):
                    logger.debug("Auto-drying: printer %d skipped — has a job ready to start (block mode)", pid)
                    continue
            if not printer_manager.is_connected(pid):
                logger.debug("Auto-drying: printer %d skipped — not connected", pid)
                continue
            # Plate-clear is deliberately ignored here (#2801). It answers
            # "is the bed ready for the next job", which says nothing about
            # whether the AMS may heat -- and the gap between a finished print
            # and the acknowledgment is exactly when drying is most useful,
            # because the printer is free and nobody is waiting on it. Leaving
            # the plate unacknowledged is also how people hold the queue by
            # hand, and that hold should not cost them their drying.
            if not mid_print and not self._is_printer_idle(pid, ignore_plate_clear=True):
                logger.debug("Auto-drying: printer %d skipped — not idle", pid)
                continue

            # Check drying capability. For mid-print path, supports_drying_while_printing
            # was already verified when computing mid_print above.
            if not mid_print and not supports_drying(model, firmware):
                logger.debug("Auto-drying: printer %d skipped — model %s does not support drying", pid, model)
                continue

            # Check each AMS unit from raw_data
            ams_list = state.raw_data.get("ams", [])
            logger.debug("Auto-drying: printer %d — checking %d AMS units", pid, len(ams_list))
            for ams_data in ams_list:
                ams_id = int(ams_data.get("id", 0))
                # The AMS 2 Pro, the AMS HT and the H3C's AMS 3H dry. The AMS 3H
                # was skipped here until #3892, its module_type being "n10a";
                # the P3C's AMS 3P ("n11a") still is, as its dryer has not been
                # seen working with Bambuddy.
                dryer = dryer_type(ams_data)
                if dryer not in AUTO_DRYING_DRYERS:
                    logger.debug(
                        "Auto-drying: printer %d AMS %d skipped — module_type=%s",
                        pid,
                        ams_id,
                        ams_data.get("module_type"),
                    )
                    continue

                # Spools assigned to slots the printer reports blank (put in
                # without feeding the filament), and spools whose filament is
                # fed through a rack hotend's bypass inlet, are in the dryer too:
                # the threshold and the plan count them, as the popover does (#3892).
                assigned = await blank_slot_trays(db, pid, ams_data, state.raw_data.get("vt_tray"))

                # Resolve per-filament humidity threshold for this AMS unit (#1605).
                # Most-restrictive of the trays the dryer heats (all of them, or
                # an AMS 3H's two drying-zone slots, #3892); falls back to the
                # global threshold when no overrides are configured.
                trays = [tray for _, tray in dryer_trays(ams_data, assigned)]
                humidity_threshold = self.resolve_humidity_threshold(
                    trays, per_type_thresholds, global_humidity_threshold
                )

                dry_time = int(ams_data.get("dry_time") or 0)

                # Read humidity as a percentage. The 1-5 index is never
                # substituted: it is inverted, and being unable to exceed any
                # threshold it would read as "dry" forever (#3140). ``None``
                # already means "skip this unit" everywhere below. On an AMS 3H
                # it is the drying zone's reading: the unit's own is the ambient
                # zone's, which drying cannot lower (#3892).
                humidity_pct = dryer_humidity_percent(ams_data)
                humidity = int(round(humidity_pct)) if humidity_pct is not None else None
                unit_key = (pid, ams_id)
                unit_state = self._auto_dry_units.get(unit_key)

                # Already drying — let it run to its configured duration (#1892).
                #
                # We deliberately do NOT stop drying from a humidity re-check here.
                # Relative humidity drops steeply in heated air, so the AMS sensor
                # reads ~15-20% within minutes of the dryer starting even while the
                # filament is still saturated. A humidity-based early-stop therefore
                # always fires at the minimum-time floor, truncating both user-started
                # manual cycles and Bambuddy's own preset-duration dries to ~30 min.
                # The firmware stops when the configured duration elapses; scheduling
                # stops (print takes priority, queue no longer needs drying) are
                # handled separately via _stop_drying().
                #
                # A parked countdown is not a running cycle (#3478): the firmware
                # took the command and left the heater off, so dry_time sits at
                # its full duration and never reaches 0 on its own. Treating it
                # as running blocked auto-drying on that unit for days. A sample
                # the stall detector has not classified yet (its first 150 s)
                # still counts as running.
                parked = is_countdown_parked(ams_data)
                if dry_time > 0 and not parked:
                    if pid not in self._drying_in_progress:
                        # Drying we didn't start (manual or from before restart) —
                        # track it so scheduling stops still apply; never auto-stop it.
                        self._drying_in_progress[pid] = time.monotonic()
                    if unit_state is not None:
                        unit_state["running"] = True
                    logger.debug(
                        "Auto-drying: printer %d AMS %d — drying (%dm left, humidity %s%%), letting it run",
                        pid,
                        ams_id,
                        dry_time,
                        humidity,
                    )
                    continue

                # Nothing is drying. Close out a cycle we armed ourselves and
                # judge whether it achieved anything (#2770).
                #
                # "Achieved anything" is measured against the LOWEST reading any
                # cycle on this unit has ended at, not against the threshold and
                # not against the previous cycle. A spool that is genuinely wet
                # in a humid room comes down slowly — 40, 37, 35 — and must be
                # allowed to keep going for as long as it is still coming down,
                # however far it still is from the threshold. What must not
                # continue is a cycle that ends exactly where the last one did,
                # which is the reporter's signature: 15, 15, 16, 15, forever.
                # Comparing against the running minimum rather than the previous
                # end is what stops a sensor oscillating by one point between two
                # values from reading as progress every other cycle.
                if unit_state is not None and unit_state.pop("running", False):
                    unit_state["ended_at"] = time.monotonic()
                    # The streak that armed this cycle is spent; the next one
                    # starts fresh (and accumulates through the re-arm cooldown
                    # below, so the wait overlaps the cooldown, never stacks on
                    # top of it).
                    self._auto_dry_above.pop(unit_key, None)
                    if parked:
                        # The timer stood still (never started, or paused by the
                        # power limit or the print), so the cycle says nothing
                        # about humidity: count it apart from the unproductive
                        # cycles below (#3478).
                        never_heated = _never_heated(unit_state) + 1
                        unit_state["never_heated"] = never_heated
                        logger.warning(
                            "Auto-drying: printer %d AMS %d — drying cycle not running: the timer stands "
                            "still at %dm with the status Off, %d in a row",
                            pid,
                            ams_id,
                            dry_time,
                            never_heated,
                        )
                    else:
                        # A cycle that counted down ran; the parked streak is over.
                        unit_state.pop("never_heated", None)
                    if not parked and humidity is not None and humidity > humidity_threshold:
                        best = unit_state.get("best_end_humidity")
                        if isinstance(best, int) and humidity < best:
                            # Still coming down. Keep going, however far the
                            # threshold still is.
                            unproductive = 0
                        else:
                            unproductive = int(unit_state.get("unproductive", 0)) + 1
                        if not isinstance(best, int) or humidity < best:
                            unit_state["best_end_humidity"] = humidity
                        unit_state["unproductive"] = unproductive
                        logger.info(
                            "Auto-drying: printer %d AMS %d — cycle ended with humidity still %d%% > "
                            "threshold %d%% (best so far %s%%, %d unproductive in a row)",
                            pid,
                            ams_id,
                            humidity,
                            humidity_threshold,
                            unit_state.get("best_end_humidity"),
                            unproductive,
                        )
                    # A cycle that ended at or below the threshold needs no
                    # counter reset here: the branch below drops the whole entry.

                # Humidity below threshold — no need to start drying. This is
                # also the only thing that lifts a suspension: the reading we
                # gave up on has come down, so auto-drying works again and the
                # unit goes back to having no history at all.
                if humidity is None or humidity <= humidity_threshold:
                    if unit_state is not None and unit_state.get("suspended"):
                        logger.info(
                            "Auto-drying: printer %d AMS %d — humidity %s%% is back at or below the %d%% "
                            "threshold, resuming automatic drying",
                            pid,
                            ams_id,
                            humidity,
                            humidity_threshold,
                        )
                    # Clear the judgement, keep the clock (#2801). Dropping the
                    # whole entry also dropped `ended_at`, and with it the
                    # 30-minute cooldown -- so a reading that dips to the
                    # threshold as the AMS cools and comes back above it once
                    # warm wiped its own history and re-armed immediately. That
                    # oscillation is the very thing #2770's cooldown exists to
                    # ride out, and it is worst at exactly the margin that makes
                    # a unit dry repeatedly: a point or two above the threshold.
                    if unit_state is not None:
                        unit_state.pop("suspended", None)
                        unit_state.pop("unproductive", None)
                        unit_state.pop("best_end_humidity", None)
                        unit_state.pop("never_heated", None)
                    # A real below-threshold reading ends any sustained-wait
                    # streak (#2518) -- "continuously above" means exactly that.
                    # An absent reading (humidity is None) is no-information and
                    # leaves the streak alone; the observation-gap guard handles
                    # a prolonged sensor silence.
                    if humidity is not None:
                        _above = self._auto_dry_above.pop(unit_key, None)
                        if _above is not None and sustained_wait_active:
                            logger.info(
                                "Auto-drying: printer %d AMS %d — humidity fell back to %s%% after "
                                "%.0fs of the required %dm above the %d%% threshold; not drying",
                                pid,
                                ams_id,
                                humidity,
                                time.monotonic() - _above["since"],
                                sustained_minutes,
                                humidity_threshold,
                            )
                    logger.debug(
                        "Auto-drying: printer %d AMS %d skipped — humidity %s <= threshold %d",
                        pid,
                        ams_id,
                        humidity,
                        humidity_threshold,
                    )
                    continue

                # Sustained-humidity streak (#2518): updated on every pass that
                # observes the reading above the threshold, BEFORE the
                # suspension/cooldown gates below -- a suspended or cooling-down
                # unit still accumulates streak time, so the wait overlaps those
                # gates instead of stacking after them. Inert when the feature
                # is off: no entries are written, and an entry left over from a
                # toggle-off is dropped so it cannot seed a stale streak later.
                if sustained_wait_active:
                    _now = time.monotonic()
                    # Four missed scheduler passes, floored: a single slow pass
                    # must not void a streak, but the ceiling has to scale with
                    # the cadence or a slow loop silently restarts every streak.
                    _gap_ceiling = max(4 * self._check_interval, AUTO_DRY_SUSTAINED_GAP_FLOOR_SECONDS)
                    _above = self._auto_dry_above.get(unit_key)
                    if _above is None:
                        self._auto_dry_above[unit_key] = {"since": _now, "last": _now}
                    elif _now - _above["last"] > _gap_ceiling:
                        # Restart, and say so at the same level as the dip
                        # reset: a silent restart voids the streak invisibly,
                        # and a user who set a long wait and never gets a dry
                        # has no way to see why.
                        logger.info(
                            "Auto-drying: printer %d AMS %d — sustained-humidity streak restarted after a "
                            "%.0fs observation gap (ceiling %ds); the %dm wait starts over",
                            pid,
                            ams_id,
                            _now - _above["last"],
                            _gap_ceiling,
                            sustained_minutes,
                        )
                        self._auto_dry_above[unit_key] = {"since": _now, "last": _now}
                    else:
                        _above["last"] = _now
                else:
                    self._auto_dry_above.pop(unit_key, None)

                if unit_state is not None:
                    if unit_state.get("suspended"):
                        logger.debug(
                            "Auto-drying: printer %d AMS %d skipped — suspended until humidity is back at "
                            "or below the %d%% threshold",
                            pid,
                            ams_id,
                            humidity_threshold,
                        )
                        continue

                    never_heated = _never_heated(unit_state)
                    if never_heated >= AUTO_DRY_MAX_NEVER_HEATED_CYCLES:
                        unit_state["suspended"] = True
                        logger.warning(
                            "Auto-drying: printer %d AMS %d — suspending automatic drying. The printer "
                            "accepted %d drying commands in a row, but each time the timer stood still and "
                            "the unit did not heat. Clear the timer with Stop on the printer card and check "
                            "the AMS power; automatic drying resumes once humidity is back at or below the "
                            "%d%% threshold.",
                            pid,
                            ams_id,
                            never_heated,
                            humidity_threshold,
                        )
                        await self._notify_auto_drying_suspended(
                            db, printer, ams_id, humidity, humidity_threshold, never_heated, never_heated=True
                        )
                        continue

                    if int(unit_state.get("unproductive", 0)) >= AUTO_DRY_MAX_UNPRODUCTIVE_CYCLES:
                        unit_state["suspended"] = True
                        logger.warning(
                            "Auto-drying: printer %d AMS %d — suspending automatic drying. %d cycles in a "
                            "row ended with humidity at %d%%, still above the %d%% threshold. The AMS reads "
                            "higher while it is warm, so a threshold in that range can never be reached and "
                            "re-arming would loop. Raise the threshold or dry the spools off the printer.",
                            pid,
                            ams_id,
                            int(unit_state.get("unproductive", 0)),
                            humidity,
                            humidity_threshold,
                        )
                        await self._notify_auto_drying_suspended(
                            db, printer, ams_id, humidity, humidity_threshold, int(unit_state.get("unproductive", 0))
                        )
                        continue

                    ended_at = unit_state.get("ended_at")
                    if isinstance(ended_at, float) and time.monotonic() - ended_at < AUTO_DRY_REARM_COOLDOWN_SECONDS:
                        logger.debug(
                            "Auto-drying: printer %d AMS %d skipped — cooling off for %ds after the last "
                            "cycle before the humidity reading is worth acting on",
                            pid,
                            ams_id,
                            AUTO_DRY_REARM_COOLDOWN_SECONDS,
                        )
                        continue

                # Check cannot-dry reasons (power constraints etc.). Sits
                # ahead of the sustained wait so a unit the firmware refuses
                # to dry never logs a wait it was never going to cash in.
                sf_reasons = ams_data.get("dry_sf_reason", [])
                if sf_reasons:
                    logger.debug(
                        "Auto-drying: printer %d AMS %d skipped — cannot dry reasons: %s",
                        pid,
                        ams_id,
                        sf_reasons,
                    )
                    continue

                # Sustained-humidity wait (#2518): ambient-triggered starts
                # wait; only a printer with a scheduled queue item pending
                # keeps the instant behavior, because that drying has a real
                # deadline. Mid-print is deliberately NOT exempt while ambient
                # drying is on: a humidity start on a printer that happens to be
                # printing is as vulnerable to a lid-open spike as one on an idle
                # printer (proven live: a 2-point threshold crossing mid-print
                # bought a parked 12h command). Inactive when ambient drying is
                # off: print_drying then still starts mid-print cycles on its own
                # (#1816, "regardless of queue state"), and those stay instant.
                if sustained_wait_active and pid not in printers_with_scheduled:
                    _above = self._auto_dry_above.get(unit_key)
                    _waited = time.monotonic() - _above["since"] if _above else 0.0
                    if _waited < sustained_minutes * 60:
                        logger.debug(
                            "Auto-drying: printer %d AMS %d waiting — humidity %s%% above the %d%% "
                            "threshold for %.0fs of the required %dm",
                            pid,
                            ams_id,
                            humidity,
                            humidity_threshold,
                            _waited,
                            sustained_minutes,
                        )
                        continue

                # The shared drying plan (#3892), the same the drying popover
                # shows: each spool's Studio / tag / material setting, the lowest
                # temperature and longest time across the trays the dryer heats.
                # Mid-print it caps each spool at what it may take while printing
                # (Bambu warns the drying temperature must not exceed the
                # filament's softening temperature during Print While Drying).
                plan = plan_drying(ams_data, presets, printing=mid_print, assigned=assigned)
                if plan is None or plan.temp is None or plan.filament is None:
                    logger.debug(
                        "Auto-drying: printer %d AMS %d skipped — no drying-eligible filaments in trays", pid, ams_id
                    )
                    continue

                # The inlet-safe temperature, not Studio's recommendation: above
                # a loaded spool's heat distortion temperature Studio only
                # starts once that filament end is pulled out of the inlet
                # (AMSDryControl.cpp, update_filament_guide_info), and nobody is
                # there to pull it out of an unattended cycle (#3892).
                temp = plan.inlet_safe_temp if plan.inlet_safe_temp is not None else plan.temp
                duration_hours, filament_type = plan.hours or 12, plan.filament

                # Start drying
                logger.info(
                    "Auto-drying: printer %d AMS %d — humidity %d%% > threshold %d%%, "
                    "starting %s drying at %d°C for %dh (limited by slot %s)%s",
                    pid,
                    ams_id,
                    humidity,
                    humidity_threshold,
                    filament_type,
                    temp,
                    duration_hours,
                    ", ".join(str(slot + 1) for slot in plan.limiting_slots),
                    " (mid-print)" if mid_print else "",
                )
                success = printer_manager.send_drying_command(
                    pid, ams_id, temp, duration_hours, mode=1, filament=filament_type
                )
                if success:
                    self._drying_in_progress[pid] = time.monotonic()
                    armed = self._auto_dry_units.setdefault(
                        unit_key, {"unproductive": 0, "suspended": False, "ended_at": None}
                    )
                    armed["running"] = True

    async def _notify_auto_drying_suspended(
        self,
        db: AsyncSession,
        printer: Printer,
        ams_id: int,
        humidity: int,
        threshold: int,
        cycles: int,
        *,
        never_heated: bool = False,
    ) -> None:
        """Tell the user auto-drying has given up on one AMS unit (#2770).

        ``never_heated`` picks the message for cycles the printer accepted but
        never ran (#3478) instead of cycles that left humidity high.

        Fires once per suspension — the caller sets ``suspended`` before calling
        and every later pass short-circuits on it — because the whole point is
        that Bambuddy has stopped acting. Somebody whose printer sits in another
        building needs that to reach them, and the hourly humidity alarm they
        are already getting says the opposite of what happened here.

        Never raises: a notification provider being down must not stop the
        suspension itself from taking effect.
        """
        ams_label = unit_label(ams_id, printer_tray_layout(printer.id, printer_manager).ams_type(ams_id))
        try:
            await notification_service.on_ams_drying_suspended(
                printer.id,
                printer.name,
                ams_label,
                float(humidity),
                float(threshold),
                cycles,
                db,
                never_heated=never_heated,
            )
        except Exception as e:
            logger.warning("Failed to send auto-drying suspended notification: %s", e)

    def forget_auto_dry_cycle(self, printer_id: int, ams_id: int) -> None:
        """Stop judging the drying cycle currently on this AMS unit (#2770).

        The unproductive-cycle counter exists to notice that *drying* is not
        moving the humidity reading. A cycle that ended because somebody sent a
        stop says nothing about that — it was cut short before it had a chance —
        so counting it would suspend auto-drying for a reason that has nothing to
        do with the loop the counter is there to break.

        Two callers, both of them a stop Bambuddy is responsible for: the
        print-takes-priority stop below, and the manual Stop button. Left
        uncalled, an install that dries between queue jobs would suspend its own
        auto-drying after two prints interrupted a dry — exactly the install
        queue-drying exists for.

        The rest of the unit's history is kept: the cooldown before re-arming
        still applies, and an earlier count still stands.
        """
        state = self._auto_dry_units.get((printer_id, ams_id))
        if state is not None:
            state.pop("running", None)
            state["ended_at"] = time.monotonic()
        # A stopped cycle spends the streak that armed it, same as a completed
        # one (#2518).
        self._auto_dry_above.pop((printer_id, ams_id), None)

    def _sync_drying_state(self):
        """Drop printers from ``_drying_in_progress`` that are no longer drying.

        One direction only: it prunes, it never adds. A printer drying without an
        entry here — because the user started the cycle from Studio, the printer's
        screen or Bambuddy's own manual Dry button, or because Bambuddy restarted
        mid-cycle — stays unknown to the scheduler, so the "print takes priority"
        stop at ``check_queue`` only ever applies to cycles Bambuddy itself began.

        That is deliberate for now rather than an oversight: populating this from
        telemetry would hand the scheduler authority to stop drying a user started
        by hand. It also means the backend-restart case this used to claim to
        handle is not handled.
        """
        to_remove = []
        for pid in self._drying_in_progress:
            state = printer_manager.get_status(pid)
            if not state:
                to_remove.append(pid)
                continue
            # Check if any AMS unit is still drying
            ams_list = state.raw_data.get("ams", [])
            # A parked timer is not drying (#3478): it never ends on its own,
            # so it would keep the printer in here for good.
            any_drying = any(int(a.get("dry_time") or 0) > 0 and not is_countdown_parked(a) for a in ams_list)
            if not any_drying:
                to_remove.append(pid)
        for pid in to_remove:
            self._drying_in_progress.pop(pid, None)

        # A printer that has gone away entirely takes its per-AMS auto-drying
        # history with it (#2770), so a printer deleted and re-added does not
        # inherit a suspension it never earned.
        for key in [k for k in self._auto_dry_units if printer_manager.get_status(k[0]) is None]:
            self._auto_dry_units.pop(key, None)
        # Same for sustained-wait streaks (#2518): a deleted-and-re-added
        # printer starts a fresh wait, and vanished printers do not leak
        # entries.
        for key in [k for k in self._auto_dry_above if printer_manager.get_status(k[0]) is None]:
            self._auto_dry_above.pop(key, None)

    @staticmethod
    def _drying_is_only_parked(printer_id: int) -> bool:
        """True when every AMS unit with a drying timer on this printer is parked.

        A parked timer (#2896: the command was taken but the countdown never
        runs) does not end on its own, so nothing may wait on it. False when no
        unit reports a timer yet -- a command just sent that the firmware has not
        reported back is real drying about to begin.
        """
        state = printer_manager.get_status(printer_id)
        units = [a for a in ((state.raw_data or {}).get("ams") or [] if state else []) if isinstance(a, dict)]
        timed = []
        for unit in units:
            try:
                if int(unit.get("dry_time") or 0) > 0:
                    timed.append(unit)
            except (TypeError, ValueError):
                continue
        return bool(timed) and all(is_countdown_parked(unit) for unit in timed)

    async def _drying_may_continue_through_print(self, db: AsyncSession, printer_id: int) -> bool:
        """True when a running cycle can be left alone while the next print runs.

        Some hardware dries happily through a print and #2758 settled that we
        should not tear those cycles down: the X2D there was refusing to
        *start* a job, which is a different problem, and stopping drying before
        every dispatch would throw away cycles the printer was content to run.
        Where the model cannot do it, or the user has not enabled it, the print
        takes priority and the cycle stops -- which is what the queue_drying_block
        setting has always promised in its off position.
        """
        if not await self._get_bool_setting(db, "print_drying_enabled"):
            return False
        status = printer_manager.get_status(printer_id)
        return supports_drying_while_printing(
            printer_manager.get_model(printer_id),
            status.firmware_version if status else None,
        )

    async def _stop_drying(self, printer_id: int):
        """Stop drying cycles Bambuddy armed on a printer (print takes priority).

        Scoped to units in ``_auto_dry_units``. It used to send a stop to every
        AMS reporting ``dry_time > 0``, which meant one auto-dried unit was
        enough to kill a cycle the user had started by hand on a *different*
        unit of the same printer (#2801). That contradicted the contract
        ``_sync_drying_state`` already documents -- the entry gate deliberately
        only knows about cycles Bambuddy began, so the action must not reach
        past them either.
        """
        state = printer_manager.get_status(printer_id)
        if not state:
            self._drying_in_progress.pop(printer_id, None)
            return

        ams_list = state.raw_data.get("ams", [])
        for ams_data in ams_list:
            dry_time = int(ams_data.get("dry_time") or 0)
            if dry_time > 0:
                ams_id = int(ams_data.get("id", 0))
                if (printer_id, ams_id) not in self._auto_dry_units:
                    logger.debug(
                        "Auto-drying: leaving printer %d AMS %d alone — not a cycle Bambuddy started",
                        printer_id,
                        ams_id,
                    )
                    continue
                logger.info(
                    "Auto-drying: stopping drying on printer %d AMS %d — print takes priority",
                    printer_id,
                    ams_id,
                )
                printer_manager.send_drying_command(printer_id, ams_id, 0, 0, mode=0)
                self.forget_auto_dry_cycle(printer_id, ams_id)
        self._drying_in_progress.pop(printer_id, None)

    # Scheduled manual drying (#2638) -----------------------------------

    SCHEDULED_DRYING_GRACE_SECONDS = 120  # firmware needs time to report dry_time
    SCHEDULED_DRYING_COMPLETE_FRACTION = 0.9  # dry_time==0 earlier than this = interrupted

    async def _check_scheduled_dryings(self, db: AsyncSession):
        """Dispatch due scheduled drying runs and track running ones."""
        now = utcnow_naive()

        # Hourly, not every pass: see SCHEDULED_DRYING_PRUNE_INTERVAL_SECONDS.
        # Monotonic, so a clock adjustment cannot park the prune for hours.
        since_prune = time.monotonic()
        if (
            self._last_scheduled_drying_prune is None
            or since_prune - self._last_scheduled_drying_prune >= SCHEDULED_DRYING_PRUNE_INTERVAL_SECONDS
        ):
            self._last_scheduled_drying_prune = since_prune
            await db.execute(
                delete(ScheduledDrying).where(
                    ScheduledDrying.status.in_(("completed", "cancelled", "failed")),
                    ScheduledDrying.completed_at.is_not(None),
                    ScheduledDrying.completed_at < now - timedelta(days=SCHEDULED_DRYING_RETENTION_DAYS),
                )
            )

        # Same order as the list route: with two rows due on one printer the
        # earliest scheduled wins rather than whatever the DB hands back first.
        result = await db.execute(
            select(ScheduledDrying)
            .where(ScheduledDrying.status.in_(("pending", "running")))
            .order_by(ScheduledDrying.start_after.asc().nullsfirst(), ScheduledDrying.id.asc())
        )
        rows = list(result.scalars().all())

        # Rebuild from the DB every tick so route-side cancels and completions
        # show up. Auto-drying's stop-all branches check this set before
        # stopping anything (#2638).
        # Kept from the previous pass so a run that ended between passes — a
        # cancel through the route, say — can still be released below.
        previously_running = self._scheduled_drying_printer_ids
        self._scheduled_drying_printer_ids = {row.printer_id for row in rows if row.status == "running"}
        running_printer_ids = set(self._scheduled_drying_printer_ids)

        # Model and firmware come from the printer row, not the live state.
        printer_ids = {row.printer_id for row in rows}
        printers_by_id: dict[int, Printer] = {}
        if printer_ids:
            printer_rows = await db.execute(select(Printer).where(Printer.id.in_(printer_ids)))
            printers_by_id = {p.id: p for p in printer_rows.scalars()}

        for row in rows:
            if row.status == "running":
                self._update_running_scheduled_drying(row, now)
                continue

            if row.start_after is not None and row.start_after > now:
                continue

            state = printer_manager.get_status(row.printer_id)
            if not state:
                row.waiting_reason = "printer_offline"
                continue

            # Same preflight the immediate endpoint runs. Without it the publish
            # succeeds, the row goes to running, the printer ignores the command
            # and the run silently cancels itself after the grace window.
            printer = printers_by_id.get(row.printer_id)
            unsupported = drying_preflight.check_drying_supported(
                printer.model if printer else None, state.firmware_version
            )
            if unsupported:
                row.status = "failed"
                row.error_message = unsupported
                row.error_code = drying_preflight.DETAIL_CODES.get(unsupported)
                row.completed_at = now
                logger.warning("Scheduled drying %d: %s", row.id, unsupported)
                continue

            if (
                self._drying_in_progress.get(row.printer_id) and not self._drying_is_only_parked(row.printer_id)
            ) or row.printer_id in running_printer_ids:
                row.waiting_reason = "already_drying"
                continue
            # A pre-dispatch RFID read is moving the AMS (#3131); it is over in
            # about two minutes, and the drying starts on a later pass.
            if row.printer_id in self._rfid_reads or not self._is_printer_idle(row.printer_id, ignore_plate_clear=True):
                row.waiting_reason = "printer_busy"
                continue

            target = drying_preflight.find_ams_unit(state, row.ams_id)
            if target is None:
                row.waiting_reason = "ams_not_found"
                continue
            blocking = drying_preflight.blocking_reason_codes(target)
            if blocking:
                # Keep the power case distinct; it needs the user to act, so the
                # card can say so instead of waiting silently.
                row.waiting_reason = drying_preflight.waiting_reason_for_codes(blocking)
                continue

            filament = drying_preflight.resolve_filament(target, row.filament)
            logger.info(
                "Scheduled drying %d: starting on printer %d AMS %d at %d°C for %dh",
                row.id,
                row.printer_id,
                row.ams_id,
                row.temp,
                row.duration_hours,
            )
            success = printer_manager.send_drying_command(
                row.printer_id,
                row.ams_id,
                row.temp,
                row.duration_hours,
                mode=1,
                filament=filament,
                rotate_tray=row.rotate_tray,
            )
            if success:
                row.status = "running"
                row.started_at = now
                row.waiting_reason = None
                row.filament = filament
                self._drying_in_progress[row.printer_id] = time.monotonic()
                self._scheduled_drying_printer_ids.add(row.printer_id)
                running_printer_ids.add(row.printer_id)
            else:
                row.waiting_reason = "printer_offline"

        # Release the printers whose run has ended. `_drying_in_progress` is
        # shared with auto-drying, which prunes it in `_sync_drying_state()` —
        # but that call sits behind the auto-drying enabled check, and this
        # method is the one writer that runs whether auto-drying is on or not.
        # With it off, nothing would ever drop the entry short of a print being
        # dispatched to the same printer, so the next scheduled run would wait
        # on "already_drying" forever and `queue_drying_block` would hold the
        # printer's prints too. Covers a run that ended during this pass and one
        # cancelled through the route between passes.
        self._scheduled_drying_printer_ids = {row.printer_id for row in rows if row.status == "running"}
        for printer_id in (previously_running | running_printer_ids) - self._scheduled_drying_printer_ids:
            self._drying_in_progress.pop(printer_id, None)

        await db.commit()

    def _update_running_scheduled_drying(self, row: ScheduledDrying, now: datetime):
        """Detect completion or interruption of a running scheduled drying.

        The firmware reports remaining minutes in ams.dry_time; 0 means not
        drying. Within the grace window after start we ignore dry_time==0
        (the status lags the command). After that, dry_time==0 near the end
        of the configured duration means completed. Much earlier means the
        run was stopped: re-queue it if a print preempted the dryer, but a
        stop while the printer is idle was deliberate, so cancel the row
        rather than restart drying the user just stopped.
        """
        if row.started_at is None:
            row.started_at = now
            return
        elapsed = (now - row.started_at).total_seconds()
        if elapsed < self.SCHEDULED_DRYING_GRACE_SECONDS:
            return

        state = printer_manager.get_status(row.printer_id)
        if not state:
            return  # offline mid-dry; resolve when it reconnects

        # find_ams_unit, not a local lookup: this runs inside check_queue, so a
        # throw on a malformed id would cost the whole pass including print
        # dispatch, every tick.
        target = drying_preflight.find_ams_unit(state, row.ams_id)
        try:
            dry_time = int(target.get("dry_time") or 0) if target else 0
        except (TypeError, ValueError):
            dry_time = 0
        if dry_time > 0 and is_countdown_parked(target):
            # The printer took the command but the countdown is not running
            # (#2896) and will never reach 0, so the run would stay "running"
            # forever. A print in progress is the likely cause (the power budget
            # is spent), so re-queue it like any interruption; the next start
            # waits for the printer to be idle. Parked on an idle printer is a
            # refusal, not something a retry fixes. The timer itself is left on
            # the printer: it may yet start once power frees up.
            if not self._is_printer_idle(row.printer_id, ignore_plate_clear=True):
                logger.info(
                    "Scheduled drying %d: AMS %d countdown is not running during a print; re-queued",
                    row.id,
                    row.ams_id,
                )
                row.status = "pending"
                row.started_at = None
                row.waiting_reason = "interrupted"
            else:
                logger.warning(
                    "Scheduled drying %d: printer accepted the command but AMS %d never started drying",
                    row.id,
                    row.ams_id,
                )
                row.status = "failed"
                row.error_message = drying_preflight.DID_NOT_START_DETAIL
                row.error_code = drying_preflight.DETAIL_CODES[drying_preflight.DID_NOT_START_DETAIL]
                row.completed_at = now
            return
        if dry_time > 0:
            return

        if elapsed >= row.duration_hours * 3600 * self.SCHEDULED_DRYING_COMPLETE_FRACTION:
            row.status = "completed"
            row.completed_at = now
        elif not self._is_printer_idle(row.printer_id, ignore_plate_clear=True):
            row.status = "pending"
            row.started_at = None
            row.waiting_reason = "interrupted"
        else:
            row.status = "cancelled"
            row.completed_at = now

    async def _get_smart_plugs(self, db: AsyncSession, printer_id: int) -> list[SmartPlug]:
        """Get all smart plugs associated with a printer."""
        result = await db.execute(select(SmartPlug).where(SmartPlug.printer_id == printer_id))
        return list(result.scalars().all())

    @staticmethod
    def _auto_on_plugs(plugs: list[SmartPlug]) -> list[SmartPlug]:
        """The plugs that may power a printer on: enabled, auto on, and not a
        monitor-only MQTT plug, which Bambuddy cannot switch (#3583). Must
        match the query in :meth:`_wakeable_printer_ids`."""
        return [p for p in plugs if p.auto_on and p.enabled and not is_monitor_only(p)]

    @staticmethod
    def _pick_power_plug(auto_on_plugs: list[SmartPlug]) -> SmartPlug:
        """Pick the plug to power-cycle a printer back online with (#2629).

        Only a plug flagged ``controls_printer_power`` can actually bring the
        printer back; waiting for a boot on an accessory (filter fan, lights)
        just burns the power-on timeout and fails the dispatch. Falls back to
        the first plug when none is flagged, which is the pre-#2629 behaviour.
        Callers must pass a non-empty list.
        """
        for plug in auto_on_plugs:
            if plug.controls_printer_power:
                return plug
        return auto_on_plugs[0]

    # Bundled defaults for preheat_filament_targets (#1468). Values are the
    # chamber-temperature recommendations BambuStudio ships for the matching
    # filament profile; users can override via Settings → Workflow → Preheat
    # card. "default" applies when a loaded tray's normalised type isn't in
    # the map (rare — Bambu RFID-tagged spools always carry a known type).
    DEFAULT_PREHEAT_FILAMENT_TARGETS: dict[str, int] = {
        "PLA": 0,
        "PETG": 0,
        "PETG-CF": 40,
        "ABS": 45,
        "ASA": 45,
        "PA": 50,
        "PA-CF": 55,
        "PC": 50,
        "PC-FR": 50,
        "TPU": 0,
        "PVA": 0,
        "default": 0,
    }

    @classmethod
    def _bundled_preheat_targets(cls) -> dict[str, int]:
        """The bundled map under the same key casing a parsed one gets.

        The constant is declared with a lowercase ``default`` because that is
        the key the Settings editor writes and displays. Every read of the map
        happens after ``str(key).upper()``, so handing the constant back as
        declared broke the contract the parser documents: an install that had
        never touched the setting returned a dict with no ``DEFAULT`` in it,
        and the resolution loop's fallback silently found nothing. It read the
        right number only because the bundled default happens to be 0 -- change
        that constant and every unconfigured install would keep preheating to
        zero with no way to tell why.
        """
        return {key.upper(): value for key, value in cls.DEFAULT_PREHEAT_FILAMENT_TARGETS.items()}

    async def _get_preheat_filament_targets(self, db: AsyncSession) -> dict[str, int]:
        """Parse the user-configured filament→chamber-target map, falling back
        to DEFAULT_PREHEAT_FILAMENT_TARGETS on missing / malformed JSON. Keys
        are uppercased and the 'default' fallback is always present in the
        returned dict so the resolution loop can index it unconditionally."""
        raw = await self._get_setting(db, "preheat_filament_targets")
        if not raw:
            return self._bundled_preheat_targets()
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("not an object")
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("preheat_filament_targets unparseable, using defaults: %s", exc)
            return self._bundled_preheat_targets()
        # Coerce values to int; drop unparseable rows so a stray string
        # doesn't crash the loop.
        out: dict[str, int] = {}
        for key, value in parsed.items():
            try:
                out[str(key).upper()] = int(value)
            except (TypeError, ValueError):
                continue
        if "DEFAULT" not in out:
            out["DEFAULT"] = self.DEFAULT_PREHEAT_FILAMENT_TARGETS["default"]
        return out

    @staticmethod
    def _normalize_filament_type(tray_type: str) -> str:
        """Reduce the printer's tray_type to a preset-lookup key. Mirrors the
        existing drying-preset normalisation (split-at-space, upper-case) so
        the two maps share vocabulary — "PLA Basic" → "PLA", "PA-CF" stays
        "PA-CF" (no space to split on).

        This is the first stage of ``_resolve_filament_key``, which goes on to
        drop the suffix and consult the alias map; on its own it only decides
        what the tray is called, not which row answers for it.

        Indexing the split rather than testing the input: a tray_type of spaces
        is truthy and splits to nothing, so the old ``if tray_type`` guard let
        it through to an IndexError.
        """
        return normalize_material(tray_type)

    def _target_for_tray_type(self, tray_type: str | None, targets: dict[str, int]) -> int:
        """Per-filament chamber target for one tray's reported type, or 0 when
        the tray is empty / RFID-less and reports no type at all.

        A filled or foamed variant wants its base material's chamber when the
        map has no row of its own: ASA-GF is ASA and needs ASA's 45 degrees,
        not the 0 an unknown type falls to. The specific type is still tried
        first, so PETG-CF and PA-CF keep the hotter rows they are listed with
        (#2902).

        That lookup is now the shared one, which adds the polyamide aliases on
        top of the suffix it already dropped -- so PA6-CF reaches PA's row here
        too, rather than the catch-all it was landing on (#3067).
        """
        if not self._normalize_filament_type(tray_type or ""):
            return 0
        key = self._resolve_filament_key(tray_type, targets)
        if key is not None:
            return targets[key]
        # A type the map does not list at all, which is not the same as a tray
        # with nothing in it -- that already returned 0 above.
        return targets.get("DEFAULT", 0)

    def _derive_chamber_target(
        self,
        printer: Printer,
        targets: dict[str, int],
        item: PrintQueueItem | None = None,
    ) -> int:
        """Chamber target for the trays this print actually loads: the max of
        their per-filament targets. Returns 0 when there is nothing to read (no
        status, no AMS telemetry — e.g. external-spool prints) or when every
        tray considered maps to 0, and the chamber phase then short-circuits in
        the main loop.

        ``item`` narrows the scan to the trays named in its ``ams_mapping``.
        Scanning the whole unit instead meant one ASA spool parked in the AMS
        forced a 45°C chamber onto every PLA job sharing it — the full max-wait
        plus soak burned ahead of each upload, on a printer whose chamber never
        reaches the target anyway (#2886). An item with no usable mapping falls
        back to scanning every loaded tray: that is the only signal left, and
        narrowing to nothing would skip preheat on prints that genuinely need
        it.

        Reads from `printer_manager.get_status(...).raw_data['ams']`, which is
        the same source the dispatcher uses for AMS slot mapping. Empty / RFID-
        less slots have empty `tray_type` and contribute nothing. The external
        spool is consulted only when the mapping names it (>= 254); it stays
        out of the unnarrowed scan, so an item without a mapping derives from
        the AMS alone exactly as before.
        """
        state = printer_manager.get_status(printer.id)
        if state is None:
            return 0
        raw_data = state.raw_data or {}
        used = _used_global_tray_ids(item)
        ams_list = raw_data.get("ams")
        # Older Bambu firmware nests AMS as {"ams": {"ams": [...]}} — try both.
        if isinstance(ams_list, dict):
            ams_list = ams_list.get("ams") or []
        if not isinstance(ams_list, list):
            ams_list = []
        best = 0
        layout = TrayLayout.from_state(state)
        for ams in ams_list:
            if not isinstance(ams, dict):
                continue
            ams_id = _int_or(ams.get("id"), 0)
            for tray in ams.get("tray") or []:
                # A non-dict entry has never been seen from real firmware, but
                # `.get` on one raises, and nothing between here and
                # `_dispatch_one`'s try/finally catches it — the item would be
                # left holding its dispatch claim. Preheat is best-effort by
                # contract, so step over it instead.
                if not isinstance(tray, dict):
                    continue
                if used is not None and _global_tray_id(ams_id, _int_or(tray.get("id"), 0), layout) not in used:
                    continue
                best = max(best, self._target_for_tray_type(tray.get("tray_type"), targets))
        if used is not None and any(t >= _EXTERNAL_TRAY_ID_MIN or layout.is_external(t) for t in used):
            for vt in raw_data.get("vt_tray") or []:
                if not isinstance(vt, dict):
                    continue
                # `_build_loaded_filaments` addresses external feeds by the id
                # the firmware reports — 255 main, 254 deputy — defaulting to
                # 254 when the field is absent. Same expression here so the two
                # agree on which entry a mapping's 254/255 refers to.
                if _int_or(vt.get("id"), _EXTERNAL_TRAY_ID_MIN) not in used:
                    continue
                best = max(best, self._target_for_tray_type(vt.get("tray_type"), targets))
        return best

    def _release_keep_warm(self, pid: int) -> None:
        """Release keep-warm on a printer that left the candidate set.

        Publishes ``set_bed_temperature(0)`` once — but only if firmware still
        reports the target we set (``entry.held_target``), so a user or
        subsequent print that changed the bed target since is not clobbered.
        Best-effort, never raises.

        The entry is kept, not dropped, when the printer cannot be reached
        right now: a printer that is briefly offline still has a hot bed, and
        holding the entry is what keeps the max-duration timeout applying and
        lets a later tick retry the release. Only a printer that has left the
        manager entirely gives up on that, in ``_sample_chamber_temps``.
        """
        entry = self._keep_warm.get(pid)
        if entry is None:
            return
        state = printer_manager.get_status(pid)
        client = printer_manager.get_client(pid)
        if state is None or client is None:
            logger.debug(
                "Queue: keep-warm release for printer %d deferred — printer unreachable, entry kept",
                pid,
            )
            return
        cur_bed_target = float((state.temperatures or {}).get("bed_target", 0) or 0)
        if int(cur_bed_target) != entry.held_target:
            # Someone else owns the bed now, so there is nothing of ours to
            # undo and nothing left to track.
            logger.info(
                "Queue: keep-warm release for printer %d skipped bed-off (firmware target %d != held %d)",
                pid,
                int(cur_bed_target),
                entry.held_target,
            )
            self._keep_warm.pop(pid, None)
            return
        try:
            client.set_bed_temperature(0)
            logger.info("Queue: keep-warm released for printer %d (bed → 0)", pid)
            self._keep_warm.pop(pid, None)
        except Exception as exc:
            # Keep the entry so the next tick tries again rather than leaving
            # the bed hot with nothing tracking it.
            logger.warning("Queue: keep-warm release for printer %d failed: %s", pid, exc)

    def _sweep_keep_warm(self, active_candidates: set[int], dispatched: set[int]) -> None:
        """Release printers that dropped out of the keep-warm candidate set.

        Called from ``_apply_keep_warm`` on every tick (with the current
        candidate set), and from ``check_queue``'s no-pending-items early
        return (with an empty candidate set) so orphaned holds still get
        released when the queue empties. Also called with an empty candidate
        set when any of the three gate settings toggles off, so a printer
        whose feature was disabled mid-hold gets its bed released.

        Printers being dispatched this tick are excluded from the bed-off
        publish: ``_preheat_and_soak`` owns the bed from that tick on, so a
        transient 0 in between would just churn against preheat. Ownership of
        the hot bed transfers to the preheat rollback pin instead — if the
        dispatch aborts before the print starts (failed upload, cancelled
        item), `_rollback_preheat_pin` turns the bed off; if preheat itself
        skips (e.g. the item has no bed_temperature metadata) the pin entry
        is the ONLY thing standing between an aborted dispatch and a bed
        left hot with no owner. A successful print start clears the pin and
        the print's own gcode takes over, as usual.
        """
        for _pid in list(self._keep_warm):
            if _pid in active_candidates:
                continue
            if _pid in dispatched:
                handed_over = self._keep_warm.pop(_pid, None)
                self._preheat_pin.setdefault(_pid, set()).add("bed")
                if handed_over is not None:
                    self._preheat_pin_bed[_pid] = handed_over.held_target
                continue
            self._release_keep_warm(_pid)

    async def _apply_keep_warm(
        self,
        db: AsyncSession,
        items: list[PrintQueueItem],
        dispatch_ids: list[int] | set[int],
        busy_printers: set[int],
        require_plate_clear: bool,
    ) -> None:
        """Hold the bed warm on FINISH printers whose next queued item needs chamber heat.

        When a printer just finished a job (FINISH state) and the next queued
        item needs chamber heating, hold the bed hot so the chamber stays warm
        during the bed-clearing window. The bed is the chamber's heating
        element here, not a print surface — nothing is printing during the
        hold and the dispatched print's own preheat/gcode re-targets the bed —
        so the hold temperature is ``queue_keep_warm_bed_temp`` (default 90°C,
        chosen to sustain chamber warmth and to satisfy bed-threshold-linked
        aftermarket chamber heaters), raised to the item's own parsed
        bed_temperature when that is higher. Items whose archive metadata has
        no bed temperature (e.g. OrcaSlicer gcode.3mf exports) therefore still
        get a hold — chamber need is what gates the feature, not metadata.
        Skips entirely for filaments that map to a 0°C chamber target
        (PLA, PETG, etc.) — read off the trays the next item's ``ams_mapping``
        names, so a hot-chamber spool it never touches does not hold the bed of
        a PLA job (#2886). An item still awaiting its mapping is judged on the
        whole unit, as every item was before. Printers being dispatched this
        cycle are excluded:
        ``_preheat_and_soak`` already handles their bed temperature.

        Bounded by ``queue_keep_warm_max_minutes`` — on timeout the bed is
        released to 0 and the entry is latched ``expired=True`` so
        subsequent ticks neither re-engage nor re-seed the clock. Idempotent
        MQTT: publish is skipped when firmware already has the target.

        The release sweep runs BEFORE the engagement gate so a printer that
        was owned by keep-warm still gets its bed released when any of the
        three gate settings is toggled off mid-hold. The
        ``check_queue`` early-return-when-no-items path also calls
        ``_sweep_keep_warm`` directly to release orphaned holds.
        """
        dispatch_set = set(dispatch_ids)
        dispatched_printers = {it.printer_id for it in items if it.id in dispatch_set and it.printer_id}
        pending_printer_ids = {it.printer_id for it in items if it.printer_id}
        # Only a printer the plate-clear gate applies to waits for its plate to
        # be cleared; the others go straight on to the next job (#2860).
        warm_candidates = {
            pid
            for pid in (pending_printer_ids & busy_printers) - dispatched_printers
            if plate_clear.applies(pid, require_plate_clear)
            and pid not in self._plate_changer_empty
            and pid not in self._no_sd_card
        }

        keep_warm_enabled = await self._get_bool_setting(db, "queue_keep_bed_warm", default=False)
        preheat_on = await self._get_bool_setting(db, "preheat_enabled", default=False)
        gate_open = keep_warm_enabled and preheat_on and bool(warm_candidates)

        # Release sweep first — must run even when gate_open is False so a
        # printer owned by keep-warm when a gate toggles off gets released.
        self._sweep_keep_warm(
            active_candidates=warm_candidates if gate_open else set(),
            dispatched=dispatched_printers,
        )

        if not gate_open:
            return

        hold_temp = await self._get_int_setting(db, "queue_keep_warm_bed_temp", default=90)
        max_hold_seconds = (
            await self._get_int_setting(db, "queue_keep_warm_max_minutes", default=_KEEP_WARM_MAX_MINUTES_DEFAULT) * 60
        )
        now_mono = time.monotonic()
        filament_targets: dict[str, int] | None = None
        for pid in warm_candidates:
            entry = self._keep_warm.get(pid)
            # Latched-expired: max-duration timeout already fired for this
            # printer. Skip until the release sweep drops the entry (i.e.
            # until the printer leaves the candidate set).
            if entry is not None and entry.expired:
                continue
            # These two guards sit ahead of the max-duration check below, so an
            # engaged hold only ages out while its printer is still reachable
            # and still in FINISH. That is deliberate rather than a hole: with
            # no status or no client there is no M140 to send anyway, and the
            # elapsed check runs off `entry.started` so it fires on the first
            # tick after the printer comes back. Leaving FINISH means the plate
            # was cleared, which drops the printer out of `warm_candidates` and
            # hands it to `_release_keep_warm` instead. The invariant worth
            # preserving if this is ever reordered: every path out of an
            # engaged hold ends in a bed-off, whether by timeout or release.
            state = printer_manager.get_status(pid)
            if state is None or state.state != "FINISH":
                continue
            client = printer_manager.get_client(pid)
            if client is None:
                continue
            next_item = next((it for it in items if it.printer_id == pid), None)
            if next_item is None:
                continue
            # Hold temperature: the configured keep-warm temp, raised to the
            # item's own bed temp when the metadata reports a higher one. A
            # missing bed_temperature (Orca gcode.3mf exports parse without
            # one) does NOT skip the hold — chamber need gates the feature.
            archive = next_item.archive
            item_bed = await _queued_plate_bed_temperature(next_item, archive)
            bed_target = max(item_bed, hold_temp)
            if bed_target <= 0:
                continue
            explicit = getattr(next_item, "preheat_chamber_target_override", None)
            if explicit is not None:
                chamber_needed = int(explicit) > 0
            else:
                if filament_targets is None:
                    filament_targets = await self._get_preheat_filament_targets(db)
                printer_obj = await self._get_printer(db, pid)
                chamber_needed = (
                    printer_obj is not None
                    and self._derive_chamber_target(printer_obj, filament_targets, next_item) > 0
                )
            if not chamber_needed:
                continue

            # Seed the timer on first engagement; keep it on subsequent ticks
            # (never re-seed — that would defeat the max-duration cap).
            if entry is None:
                entry = _KeepWarmEntry(started=now_mono, held_target=bed_target)
                self._keep_warm[pid] = entry

            elapsed = now_mono - entry.started
            if elapsed > max_hold_seconds:
                # Timeout: publish bed → 0 once (if firmware still holds our
                # target) and latch expired. The entry stays until the release
                # sweep drops it, preventing the next tick from re-seeding.
                logger.warning(
                    "Queue: keep-warm timeout for printer %d (held for %.0fs) — publishing bed → 0",
                    pid,
                    elapsed,
                )
                cur_bed_target = float((state.temperatures or {}).get("bed_target", 0) or 0)
                if int(cur_bed_target) == entry.held_target:
                    try:
                        client.set_bed_temperature(0)
                    except Exception as exc:
                        logger.warning(
                            "Queue: keep-warm timeout bed-off failed for printer %d: %s",
                            pid,
                            exc,
                        )
                else:
                    logger.info(
                        "Queue: keep-warm timeout for printer %d skipped bed-off (firmware target %d != held %d)",
                        pid,
                        int(cur_bed_target),
                        entry.held_target,
                    )
                entry.expired = True
                continue

            # Idempotence: skip publish when firmware already has our target.
            cur_bed_target = float((state.temperatures or {}).get("bed_target", 0) or 0)
            if int(cur_bed_target) == bed_target:
                entry.held_target = bed_target
                continue
            try:
                client.set_bed_temperature(bed_target)
                entry.held_target = bed_target
                logger.info(
                    "Queue: keeping bed warm at %d°C for printer %d (FINISH, next item needs chamber heat)",
                    bed_target,
                    pid,
                )
            except Exception as exc:
                logger.warning("Queue: keep-warm bed command failed for printer %d: %s", pid, exc)

    def _sample_chamber_temps(self) -> None:
        """Record a chamber temperature sample for every connected printer.

        Called once per scheduler tick (every 3–30 s). Entries older than
        _chamber_history_ttl are pruned on each write so the deques stay bounded.
        Also evicts per-printer state whose printer_id is no longer registered
        (e.g. deleted from the DB), so nothing accumulates for gone printers.
        """
        now = time.monotonic()
        cutoff = now - self._chamber_history_ttl
        statuses = printer_manager.get_all_statuses()
        known_pids = set(statuses.keys())
        for pid, status in statuses.items():
            if status is None or not status.connected:
                continue
            temps = status.temperatures or {}
            chamber = temps.get("chamber")
            if chamber is None:
                continue
            hist = self._chamber_history.setdefault(pid, deque())
            hist.append((now, float(chamber)))
            while hist and hist[0][0] < cutoff:
                hist.popleft()
        # Evict state for printers that are no longer registered with the manager.
        # This is the one place a keep-warm entry is dropped without releasing
        # the bed: the printer is gone from the manager, so there is no client
        # left to send M140 to. `_release_keep_warm` deliberately keeps entries
        # for printers that are merely unreachable, which is what makes this
        # the terminal case rather than a silent leak.
        for pid in list(self._chamber_history):
            if pid not in known_pids:
                self._chamber_history.pop(pid, None)
        for pid in list(self._keep_warm):
            if pid not in known_pids:
                logger.info(
                    "Queue: dropping keep-warm state for printer %d — no longer registered",
                    pid,
                )
                self._keep_warm.pop(pid, None)
        for pid in list(self._preheat_pin):
            if pid not in known_pids:
                self._preheat_pin.pop(pid, None)
                self._preheat_pin_bed.pop(pid, None)

    def _chamber_soak_remaining(
        self,
        printer_id: int,
        chamber_target: float,
        soak_seconds: int,
        tolerance: float = 2.0,
    ) -> int:
        """Return how many seconds of soak time are still needed.

        Credits the time the chamber has already spent at temperature against
        the configured soak. The credit may not start earlier than any of:

        * **The newest sample.** Nothing recent means the printer stopped
          reporting mid-observation and the chamber may have cooled unseen, so
          the full soak is required. (A 2 h history whose last reading is half
          an hour old is not evidence of anything — the measured cooling rate
          is fast enough to cross the threshold in that time.)
        * **The most recent contiguous run of samples.** A gap wider than
          ``_CHAMBER_SAMPLE_MAX_GAP_SECONDS`` is a disconnect, and time on its
          far side is not evidence of temperature.
        * **The end of the most recent real dip below the threshold.**

        A dip only counts as real once it lasts ``_CHAMBER_DIP_GRACE_SECONDS``
        — see that constant for the thermal reasoning. A stray low reading is
        an artifact, and treating it as cooling would discard a soak that
        actually happened.

        Returns ``soak_seconds`` when nothing can be credited (no history,
        stale history, or the chamber is below the threshold right now) and 0
        once the credited time covers the whole soak.
        """
        hist = self._chamber_history.get(printer_id)
        if not hist:
            return soak_seconds

        now = time.monotonic()
        newest_ts, newest_temp = hist[-1]
        if now - newest_ts > _CHAMBER_SAMPLE_MAX_GAP_SECONDS:
            return soak_seconds  # stale — no fresh evidence to credit

        threshold = chamber_target - tolerance
        if newest_temp < threshold:
            return soak_seconds  # below target right now; nothing is soaked

        samples = list(hist)

        # Earliest point we have unbroken observations for.
        credit_from = samples[-1][0]
        for i in range(len(samples) - 1, 0, -1):
            if samples[i][0] - samples[i - 1][0] > _CHAMBER_SAMPLE_MAX_GAP_SECONDS:
                break
            credit_from = samples[i - 1][0]

        # Pull the credit forward to the end of the last significant dip. Each
        # excursion is measured between the in-range readings that bracket it,
        # so a lone stray sample is charged one sampling interval rather than
        # zero, and the comparison errs towards calling a dip real.
        i = 0
        while i < len(samples):
            if samples[i][1] >= threshold:
                i += 1
                continue
            j = i
            while j < len(samples) and samples[j][1] < threshold:
                j += 1
            # `newest_temp >= threshold` was checked above, so j is in range.
            opened_at = samples[i - 1][0] if i > 0 else samples[i][0]
            if samples[j][0] - opened_at >= _CHAMBER_DIP_GRACE_SECONDS:
                # Credit resumes at the last below-threshold sample rather than
                # the first good one after it, so a recovered dip over-credits
                # by up to one sampling interval — the opposite lean to the
                # bracketing above. Both are bounded by the sample cadence and
                # dwarfed by the grace period, so neither is worth the extra
                # arithmetic to remove.
                credit_from = max(credit_from, samples[j - 1][0])
            i = j

        return max(0, soak_seconds - int(now - credit_from))

    def notify_dispatch_cancelled(self, item_id: int) -> None:
        """Tell an in-flight dispatch that its item no longer wants to print.

        Called by the queue's cancel and delete routes. Those only write to the
        database, which a dispatch coroutine parked in ``asyncio.sleep`` cannot
        observe — so preheat would keep heating for the rest of max_wait + soak
        (45 minutes at the defaults) and keep the printer in ``busy_printers``,
        blocking every other queued item behind a print that is not happening.

        Signalling in memory rather than re-reading the row keeps this off the
        database entirely: no second session, no transaction held across a long
        sleep, and no snapshot staleness deciding whether a print goes ahead.
        Bambuddy serves from a single uvicorn process with one scheduler task,
        so the route and the dispatch always share this object. The flag is
        advisory — dropping it (e.g. after a restart) only costs a wasted
        preheat, never a wrongly-abandoned print.

        Only ids with a dispatch actually in flight are recorded, so the set
        stays bounded by the upload pool rather than growing once per cancelled
        item for the life of the process. Skipping the rest loses nothing: an
        item that is not in flight cannot start heating later either, because
        ``_claim_for_dispatch`` only claims rows that are still ``pending`` and
        the caller has already committed a terminal status (or deleted the row)
        before calling this.
        """
        if item_id in self._inflight:
            self._cancelled_dispatches.add(item_id)
        # A print sent for it earlier that never started is not one any more.
        self._forget_unstarted_print(item_id, unless_printing=False)

    def request_preheat_skip(self, item_id: int) -> bool:
        """Start now: end an item's preheat or heat soak and send it (#3839).

        Returns False when the item is not in the stage (it never was, or the
        stage just ended), so the route can say so. Advisory like a cancel.
        """
        if item_id not in self._preheating:
            return False
        self._skip_preheat.add(item_id)
        return True

    async def _preheat_sleep(self, item_id: int, seconds: float) -> bool:
        """Sleep in slices, returning False as soon as the item stops wanting preheat.

        A single long ``asyncio.sleep`` cannot notice a cancellation that lands
        while it is parked, so the wait is chopped into
        ``_PREHEAT_CANCEL_CHECK_SECONDS`` slices with a check after each. Start
        now (#3839) ends the sleep early with True: the item still prints.
        """
        remaining = float(seconds)
        while remaining > 0:
            slice_secs = min(_PREHEAT_CANCEL_CHECK_SECONDS, remaining)
            await asyncio.sleep(slice_secs)
            remaining -= slice_secs
            if item_id in self._cancelled_dispatches:
                return False
            if item_id in self._skip_preheat:
                return True
        return True

    def _preheat_flap_to_cooling(self, item_id: int, printer: Printer) -> None:
        """Put the airduct flap back to cooling for a print that wants no chamber heat.

        The full preheat stage does this as part of its own dispatch: an H2D
        left in heating mode by the ABS job before it would otherwise cook the
        PLA that follows. The skip path never reaches that code, so it calls
        this instead -- one idempotent MQTT command, no waiting, and nothing to
        add to the rollback pin, because a flap set to cooling for a print that
        needs no heat is where it should have been either way.

        Best-effort like everything else in the stage: a refused command logs
        and the dispatch carries on.
        """
        model = printer.model or ""
        if not supports_airduct(model):
            return
        state = printer_manager.get_status(printer.id)
        current = getattr(state, "airduct_mode", None) if state else None
        if current == _AIRDUCT_MODE_COOLING:
            return
        client = printer_manager.get_client(printer.id)
        if client is None:
            return
        try:
            client.set_airduct_mode("cooling")
        except Exception as exc:
            logger.warning("Queue item %s: preheat-skip airduct cooling failed: %s", item_id, exc)

    async def _preheat_and_soak(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        printer: Printer,
        archive: PrintArchive | None,
    ) -> bool:
        """Run the per-printer preheat + heat-soak stage before FTP upload (#1468).

        Returns True when the dispatch should carry on to the upload — including
        every case where preheat is skipped, since a skipped preheat is not a
        reason to abandon the print. Returns False only when the item stopped
        wanting to be printed while the stage was waiting (cancelled or
        deleted); the caller must then abandon the dispatch, and
        ``_dispatch_one``'s rollback shuts the heaters off on the way out.

        Resolution order:
          1. `item.preheat_override` — 'off' skips entirely; 'inherit' falls back
             to the global `preheat_enabled` setting; 'on' forces the stage on
             even if the global is off.
          2. Chamber target — `item.preheat_chamber_target_override` if non-null;
             else max of `preheat_filament_targets[normalize(t.tray_type)]`
             across the trays `item.ams_mapping` names (every loaded slot when
             it names none).
          3. A target of 0 off the filament map skips the whole stage: the
             materials this print loads want no chamber, so there is nothing to
             soak for and the bed phase would only delay the upload (#3041).
             An explicit 0 typed into the per-item override, or a per-item
             'on', still runs the bed phase and the soak — both are the user
             asking for a warm bed in so many words.
          4. Three hardware tiers branch the wait loop:
             - Chamber heater (H2C/H2D/H2DPro/H2S/X2D/X1E via supports_chamber_heater):
               send M141 to the resolved target, then wait for the chamber sensor
               to reach it (or the max-wait timeout to elapse).
             - Chamber sensor only (X1C/P2S via supports_chamber_temp ∧ ¬supports_chamber_heater):
               no M141; the bed is the only heat source, so we wait for the chamber
               sensor to rise via bed radiation OR fall through on timeout.
             - No chamber sensor (P1S/P1P/A1/A1 Mini): no way to verify chamber
               temperature; the function just heats the bed and holds for the
               configured soak duration.

        The bed target comes from the archive's parsed metadata
        (`bed_temperature`); if missing the preheat stage logs and returns
        without dispatching anything, rather than guessing at a default that
        might wreck filament setup.

        Failures are logged but never re-raised — preheat is best-effort. A
        printer that goes offline mid-soak, a refused gcode command, or a
        missing temperature reading must not turn into a failed queue item; the
        normal upload + start path runs immediately after this method returns.
        """
        override = (getattr(item, "preheat_override", None) or "inherit").lower()
        if override == "off":
            return True
        if override == "inherit":
            enabled = await self._get_bool_setting(db, "preheat_enabled", default=False)
            if not enabled:
                return True
        # override == "on" forces the stage on regardless of the global setting.

        max_wait = await self._get_int_setting(db, "preheat_max_wait_seconds", default=900)
        soak_seconds = await self._get_int_setting(db, "preheat_soak_seconds", default=300)

        # Chamber target resolution:
        #   1. Explicit per-item override beats everything (user knows best).
        #   2. Otherwise derive from the filament types this print loads, via
        #      the per-filament target map. A PLA-only print derives 0 and the
        #      block below skips the stage without the user touching anything,
        #      even when an ASA spool is sitting in another slot of the same
        #      AMS (#2886).
        explicit_target = getattr(item, "preheat_chamber_target_override", None)
        if explicit_target is not None and explicit_target > 0:
            chamber_target = int(explicit_target)
            chamber_source = "item-override"
        elif explicit_target == 0:
            chamber_target = 0  # explicit 0 means "no chamber, even if filament wants it"
            chamber_source = "item-override-zero"
        else:
            targets = await self._get_preheat_filament_targets(db)
            chamber_target = self._derive_chamber_target(printer, targets, item)
            chamber_source = "filament-map"

        # Nothing to preheat *for*. A zero that came out of the filament map is
        # the map saying this print's materials want no chamber conditioning --
        # PLA, PETG, TPU and PVA all sit at 0 by default. Running the stage
        # anyway heated the bed and then held it for the full soak, which
        # delayed every PLA dispatch by minutes and bought nothing: the print's
        # own G-code sets the bed the moment it starts, so preheating it here
        # only moves that heating ahead of the upload instead of overlapping
        # with it, and the soak has no chamber to condition (#3041).
        #
        # An explicit statement from the user still runs the stage. Forcing the
        # per-item override to 'on', or typing a chamber target of exactly 0,
        # both mean "preheat the bed for this print" -- the second is
        # documented as doing precisely that. Only the automatic path, the
        # global toggle plus the filament map, short-circuits here.
        if chamber_target <= 0 and chamber_source == "filament-map" and override != "on":
            logger.info(
                "Queue item %s: preheat skipped -- the loaded filaments derive no chamber "
                "target, so there is nothing to soak for (override=%s model=%s)",
                item.id,
                override,
                printer.model or "",
            )
            self._preheat_flap_to_cooling(item.id, printer)
            return True

        bed_target = await _queued_plate_bed_temperature(item, archive)
        if bed_target <= 0:
            # No bed temperature in the slicer metadata. When the print needs a
            # hot chamber the bed is simply how we heat it, so fall back to the
            # configured chamber-heating bed temperature rather than skipping
            # the whole stage — otherwise the print starts with a cold chamber,
            # which is exactly what preheat exists to prevent. Without a chamber
            # requirement there is nothing to preheat *for*, so skip as before
            # rather than guess a bed temperature for the print itself.
            if chamber_target <= 0:
                logger.info(
                    "Queue item %s: preheat skipped — archive has no bed_temperature metadata and no chamber target",
                    item.id,
                )
                return True
            bed_target = await self._get_int_setting(db, "queue_keep_warm_bed_temp", default=90)
            logger.info(
                "Queue item %s: archive has no bed_temperature metadata — heating the bed to "
                "%d°C to drive the chamber to %d°C",
                item.id,
                bed_target,
                chamber_target,
            )

        client = printer_manager.get_client(printer.id)
        if client is None:
            logger.warning("Queue item %s: preheat skipped — printer client unavailable", item.id)
            return True

        model = printer.model or ""
        has_heater = supports_chamber_heater(model)
        has_sensor = supports_chamber_temp(model)
        do_chamber = chamber_target > 0 and (has_heater or has_sensor)

        # Fast path: if the chamber has been continuously above target for at
        # least soak_seconds and the bed is already at temperature, skip the
        # entire preheat stage. Typical case: keep-warm held the bed between
        # consecutive same-material prints and the chamber never dropped.
        if do_chamber and has_sensor and soak_seconds > 0:
            remaining = self._chamber_soak_remaining(printer.id, float(chamber_target), soak_seconds)
            if remaining == 0:
                cur = printer_manager.get_status(printer.id)
                if cur:
                    cur_temps = cur.temperatures or {}
                    if (
                        float(cur_temps.get("bed", 0) or 0) >= bed_target - 2.0
                        and float(cur_temps.get("chamber", 0) or 0) >= chamber_target - 2.0
                    ):
                        logger.info(
                            "Queue item %s: preheat skipped — chamber has been above %d°C for ≥%ds "
                            "and bed is already at temperature (chamber history fast-path)",
                            item.id,
                            chamber_target,
                            soak_seconds,
                        )
                        # Still set targets to prevent cooling during the 3MF upload window.
                        # Register each successful set in the preheat pin so `_dispatch_one`
                        # unwinds them on any non-success exit.
                        pin = self._preheat_pin.setdefault(printer.id, set())
                        try:
                            client.set_bed_temperature(bed_target)
                            pin.add("bed")
                            self._preheat_pin_bed[printer.id] = bed_target
                        except Exception as exc:
                            logger.warning("Queue item %s: fast-path bed M140 failed: %s", item.id, exc)
                        if supports_airduct(model):
                            cur_airduct = getattr(cur, "airduct_mode", None)
                            if cur_airduct != _AIRDUCT_MODE_HEATING:
                                try:
                                    client.set_airduct_mode("heating")
                                    # Only undo what we can see we replaced. `None`
                                    # means no mode has been observed yet, and
                                    # rolling that back to cooling would assert a
                                    # state the printer never reported.
                                    if cur_airduct == _AIRDUCT_MODE_COOLING:
                                        pin.add("airduct")
                                except Exception as exc:
                                    logger.warning("Queue item %s: fast-path airduct failed: %s", item.id, exc)
                        if has_heater:
                            try:
                                client.set_chamber_temperature(chamber_target)
                                pin.add("chamber")
                            except Exception as exc:
                                logger.warning("Queue item %s: fast-path chamber M141 failed: %s", item.id, exc)
                        return True

        # What the card, the queue row and the Cam Wall show (#3839).
        job_name = (getattr(archive, "print_name", None) or getattr(archive, "filename", None)) if archive else None
        stage_info: dict = {
            "queue_item_id": item.id,
            # Who may press Start now, as for starting the job.
            "created_by_id": getattr(item, "created_by_id", None),
            "job_name": job_name,
            "stage": "preheat",
            "bed_target": int(bed_target),
            "chamber_target": int(chamber_target) if do_chamber else 0,
            "chamber_measured": bool(do_chamber and has_sensor),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "wait_ends_at": (datetime.now(timezone.utc) + timedelta(seconds=max_wait)).isoformat(),
            "soak_seconds": int(soak_seconds),
            "soak_ends_at": None,
            "timed_out": False,
            "bed_reached": None,
            "chamber_reached": None,
        }
        self._preheating.add(item.id)
        printer_manager.set_queue_preheat(printer.id, dict(stage_info))
        try:
            logger.info(
                "Queue item %s: preheat starting — bed=%d°C chamber_target=%d°C (source=%s override=%s "
                "model=%s has_heater=%s has_sensor=%s) max_wait=%ds soak=%ds",
                item.id,
                bed_target,
                chamber_target if do_chamber else 0,
                chamber_source,
                override,
                model,
                has_heater,
                has_sensor,
                max_wait,
                soak_seconds,
            )

            # Preheat rollback registry: everything we set below is recorded here so
            # `_dispatch_one`'s finally clause can unwind the whole heating regime
            # (bed off, chamber off, airduct back to cooling) on any non-success
            # exit. Populated as each command succeeds; consumed and cleared by
            # `_dispatch_one`.
            pin = self._preheat_pin.setdefault(printer.id, set())

            # Dispatch heaters. set_bed_temperature / set_chamber_temperature already
            # cache the target locally so the polling reads below see consistent
            # state (firmware MQTT echoes lag by ~1s).
            try:
                client.set_bed_temperature(bed_target)
                pin.add("bed")
                self._preheat_pin_bed[printer.id] = bed_target
            except Exception as exc:
                logger.warning("Queue item %s: preheat bed M140 failed: %s", item.id, exc)
                return True

            # Airduct mode (#1468 follow-up). Models with the cooling/heating flap
            # (H2C/H2D/H2D Pro/H2S/X2D/P2S) keep the flap whatever the user last
            # left it on, regardless of M141. Default cooling actively vents the
            # chamber, so a `chamber_target > 0` print with the flap stuck in
            # cooling never converges — the heater fights the open exhaust. We
            # flip the flap BEFORE M141 to "heating" when the preheat wants
            # chamber heat, and back to "cooling" when it doesn't (PLA-only print
            # on an H2D that was previously running ABS would otherwise stay in
            # heating mode and overheat PLA). The current-state read keeps the
            # command idempotent — no MQTT chatter when the flap is already where
            # we want it.
            if supports_airduct(model):
                desired_airduct = "heating" if chamber_target > 0 else "cooling"
                desired_id = _AIRDUCT_MODE_HEATING if desired_airduct == "heating" else _AIRDUCT_MODE_COOLING
                current_state = printer_manager.get_status(printer.id)
                current_airduct = getattr(current_state, "airduct_mode", None) if current_state else None
                if current_airduct != desired_id:
                    try:
                        client.set_airduct_mode(desired_airduct)
                        # As in the fast path: only pin a rollback for a flap we
                        # saw in cooling. `current_airduct` of None means no mode
                        # has been observed, so there is nothing to restore to.
                        if desired_airduct == "heating" and current_airduct == _AIRDUCT_MODE_COOLING:
                            pin.add("airduct")
                    except Exception as exc:
                        logger.warning(
                            "Queue item %s: preheat airduct %s mode failed: %s",
                            item.id,
                            desired_airduct,
                            exc,
                        )

            if do_chamber and has_heater:
                try:
                    client.set_chamber_temperature(chamber_target)
                    pin.add("chamber")
                except Exception as exc:
                    logger.warning("Queue item %s: preheat chamber M141 failed: %s", item.id, exc)

            # Release the pooled DB connection before the (potentially many-minute)
            # heat-soak wait below (#2572). Every setting this method needs is read
            # above; the wait/soak loop only polls printer_manager state and sleeps —
            # it never touches the DB. Without this the caller's transaction sat
            # "idle in transaction" for the whole soak, pinning one pooled connection
            # per preheating printer. expire_on_commit=False keeps item/printer
            # readable afterwards; there are no pending writes to lose here.
            await db.commit()

            # Wait for convergence. Bed warm-up is fast (~5 min from cold); chamber
            # via M141 takes a few minutes; chamber via bed radiation can take 20+.
            # Poll every 3s — frequent enough for responsive logging without
            # spamming the MQTT state stream. The "converged" predicate is:
            #   bed reached target (within 2°C tolerance for floating-point + heater hysteresis),
            #   AND
            #   chamber phase satisfied (no chamber phase, no sensor, or sensor reached target).
            BED_TOLERANCE = 2.0
            CHAMBER_TOLERANCE = 2.0
            POLL_INTERVAL = 3.0
            deadline = asyncio.get_event_loop().time() + max_wait

            while True:
                state = printer_manager.get_status(printer.id)
                if state is None:
                    logger.warning("Queue item %s: preheat lost state during wait", item.id)
                    break

                temps = state.temperatures or {}
                bed_now = float(temps.get("bed", 0) or 0)
                chamber_now = float(temps.get("chamber", 0) or 0)
                bed_ok = bed_now >= bed_target - BED_TOLERANCE

                if not do_chamber:
                    chamber_ok = True  # phase disabled or model has neither sensor nor heater
                elif not has_sensor:
                    chamber_ok = True  # P1S etc — can't read, rely on soak timer only
                else:
                    chamber_ok = chamber_now >= chamber_target - CHAMBER_TOLERANCE

                if bed_ok and chamber_ok:
                    logger.info(
                        "Queue item %s: preheat target reached (bed=%.1f chamber=%.1f) — entering soak",
                        item.id,
                        bed_now,
                        chamber_now,
                    )
                    break

                if asyncio.get_event_loop().time() >= deadline:
                    logger.info(
                        "Queue item %s: preheat max_wait reached (bed=%.1f/%d chamber=%.1f/%d) — falling through to soak",
                        item.id,
                        bed_now,
                        bed_target,
                        chamber_now,
                        chamber_target if do_chamber else 0,
                    )
                    # Shown on the card for the rest of the stage (the soak),
                    # and kept on the job once it is sent (#3839): the print
                    # started short of its targets.
                    stage_info.update(
                        timed_out=True,
                        bed_reached=round(bed_now, 1),
                        chamber_reached=round(chamber_now, 1) if do_chamber and has_sensor else None,
                    )
                    printer_manager.set_queue_preheat(printer.id, dict(stage_info))
                    self._preheat_notes[item.id] = json.dumps(
                        {
                            "kind": "max_wait",
                            "waited_seconds": int(max_wait),
                            "bed": round(bed_now, 1),
                            "bed_target": int(bed_target),
                            "chamber": stage_info["chamber_reached"],
                            "chamber_target": stage_info["chamber_target"],
                        }
                    )
                    break

                if not await self._preheat_sleep(item.id, POLL_INTERVAL):
                    logger.info(
                        "Queue item %s: preheat aborted — item cancelled or deleted while waiting for temperature",
                        item.id,
                    )
                    return False
                if item.id in self._skip_preheat:
                    logger.info("Queue item %s: preheat ended by Start now (bed=%.1f)", item.id, bed_now)
                    break

            if soak_seconds > 0 and item.id not in self._skip_preheat:
                if do_chamber and has_sensor:
                    remaining = self._chamber_soak_remaining(printer.id, float(chamber_target), soak_seconds)
                else:
                    remaining = soak_seconds  # no sensor — can't verify history, run full soak
                if remaining > 0:
                    stage_info.update(
                        stage="soak",
                        soak_ends_at=(datetime.now(timezone.utc) + timedelta(seconds=remaining)).isoformat(),
                    )
                    printer_manager.set_queue_preheat(printer.id, dict(stage_info))
                    logger.info(
                        "Queue item %s: preheat soak — holding for %ds (of %ds configured; chamber "
                        "has been above target for ~%ds already)",
                        item.id,
                        remaining,
                        soak_seconds,
                        soak_seconds - remaining,
                    )
                    if not await self._preheat_sleep(item.id, remaining):
                        logger.info(
                            "Queue item %s: preheat aborted — item cancelled or deleted during soak",
                            item.id,
                        )
                        return False
                else:
                    logger.info(
                        "Queue item %s: preheat soak skipped — chamber has been above %d°C for ≥%ds",
                        item.id,
                        chamber_target,
                        soak_seconds,
                    )

            logger.info("Queue item %s: preheat complete — proceeding to upload", item.id)
            return True
        finally:
            self._preheating.discard(item.id)
            self._skip_preheat.discard(item.id)
            printer_manager.set_queue_preheat(printer.id, None)

    @staticmethod
    async def _printer_is_active(db: AsyncSession, printer_id: int) -> bool:
        """Whether the printer is out of maintenance mode (#3922), without leaving a transaction open."""
        is_active = await db.scalar(select(Printer.is_active).where(Printer.id == printer_id))
        await db.commit()
        return bool(is_active)

    async def _wait_for_ams_report(self, printer_id: int) -> None:
        """Wait after a power-on until the AMS has reported its loaded slots (#4079).

        The connect comes first; the AMS slots follow some seconds later, and a
        fixed 5 s let the filament match run while a slot holding the job's
        spool was still blank. That staged the job as "Needs ..." with the
        filament loaded. Waits at least 5 s, as before, then until every slot
        firmware marks occupied names its filament, at most
        ``_power_on_ams_wait`` seconds. A spool nobody set up stays blank for
        good, so the wait gives up and the match runs as it did. With no AMS
        unit reported, after ``_power_on_no_ams_wait`` seconds.
        """
        waited = 5
        await asyncio.sleep(waited)
        while waited < self._power_on_ams_wait:
            status = printer_manager.get_status(printer_id)
            settled = _ams_slots_reported(status.raw_data if status is not None else None)
            if settled or (settled is None and waited >= self._power_on_no_ams_wait):
                return
            await asyncio.sleep(1)
            waited += 1
        logger.info(
            "Printer %s: AMS slots not all reported %ss after connect, matching filament anyway",
            printer_id,
            waited,
        )

    async def _power_on_and_wait(self, plug: SmartPlug, printer_id: int, db: AsyncSession) -> bool:
        """Turn on smart plug and wait for printer to connect.

        Returns True if printer connected successfully within timeout.

        Never for a printer in maintenance mode (#3922): its plug stays off and
        it is not connected, also when maintenance starts during the boot wait.
        """
        # Get printer from database for connection
        result = await db.execute(select(Printer).where(Printer.id == printer_id))
        printer = result.scalar_one_or_none()
        if not printer:
            logger.error("Printer %s not found in database", printer_id)
            return False
        if not printer.is_active:
            logger.info("Printer %s is in maintenance mode, not powering it on", printer_id)
            return False

        # Get the appropriate service for the plug type (Tasmota or Home Assistant)
        service = await smart_plug_manager.get_service_for_plug(plug, db)

        # Check current plug state
        status = await service.get_status(plug)
        if not status.get("reachable"):
            logger.warning("Smart plug '%s' is not reachable", plug.name)
            return False

        # Turn on if not already on
        if status.get("state") != "ON":
            success = await service.turn_on(plug)
            if not success:
                logger.warning("Failed to turn on smart plug '%s'", plug.name)
                return False
            await publish_plug_state(plug.id, plug.name, plug.printer_id, on=True, ha_entity_id=plug.ha_entity_id)
            logger.info("Powered on smart plug '%s' for printer %s", plug.name, printer_id)

        # End the pass's transaction before waiting up to minutes for the boot:
        # held open, it pins a pooled connection idle in transaction
        # (PostgreSQL) and a stale read snapshot (SQLite). Nothing below reads
        # through it.
        await db.commit()

        # Wait for printer to boot (give it some time before trying to connect)
        logger.info("Waiting 30s for printer %s to boot...", printer_id)
        await asyncio.sleep(30)

        # Try to connect to the printer periodically
        elapsed = 30  # Already waited 30s
        while elapsed < self._power_on_wait_time:
            if not await self._printer_is_active(db, printer_id):
                logger.info("Printer %s entered maintenance mode while booting, not connecting", printer_id)
                return False

            # Try to connect
            logger.info("Attempting to connect to printer %s...", printer_id)
            try:
                connected = await printer_manager.connect_printer(printer)
                if connected:
                    logger.info("Printer %s connected after %ss", printer_id, elapsed)
                    await self._wait_for_ams_report(printer_id)
                    return True
            except Exception as e:
                logger.debug("Connection attempt failed: %s", e)

            await asyncio.sleep(self._power_on_check_interval)
            elapsed += self._power_on_check_interval
            logger.debug("Waiting for printer %s to connect... (%ss)", printer_id, elapsed)

        logger.warning("Printer %s did not connect within %ss after power on", printer_id, self._power_on_wait_time)
        return False

    async def _failed_printers_for_model(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        model: str,
        target_location: str | None,
        printer_scope: PrinterScope,
    ) -> set[int]:
        """The printers of ``model`` ``item`` could go to whose last print failed (#3965)."""
        return {
            printer.id
            for printer in await self._printers_for_model(db, model, target_location, printer_scope)
            if not await self._check_previous_success(db, item, printer_id=printer.id)
        }

    async def _check_previous_success(
        self, db: AsyncSession, item: PrintQueueItem, printer_id: int | None = None
    ) -> bool:
        """Check if the previous print on this printer succeeded.

        ``printer_id`` names the printer to look at when the item has none yet
        (a job for any printer of a model, checked against the one offered).

        A user-cancelled predecessor is treated as neutral — `cancelled` is a
        deliberate action, not a failure, so subsequent items should still
        dispatch (#1667). `skipped` is excluded from the lookback entirely:
        a skip isn't an actual print attempt, so it must not gate downstream
        items — counting it as a failed predecessor was the cascade bug that
        let a single cancellation block 18 items over 3 days for the reporter.
        Only `failed` and `aborted` — real print-attempt failures — block.

        Failures with `gate_acknowledged=True` (set by the per-printer Resume
        action — #1818) are also excluded from the lookback so the user can
        clear the gate after fixing the physical issue without having to
        re-queue every downstream job.
        """
        result = await db.execute(
            select(PrintQueueItem)
            .where(PrintQueueItem.printer_id == (printer_id if printer_id is not None else item.printer_id))
            .where(PrintQueueItem.id != item.id)
            .where(PrintQueueItem.status.in_(["completed", "failed", "cancelled", "aborted"]))
            .where(PrintQueueItem.gate_acknowledged == False)  # noqa: E712
            # A row ended without a completion time must not count as the
            # latest: PostgreSQL sorts NULL first in a descending order.
            .order_by(PrintQueueItem.completed_at.desc().nulls_last(), PrintQueueItem.id.desc())
            .limit(1)
        )
        prev_item = result.scalar_one_or_none()

        # If no previous item, assume success (first in queue)
        if not prev_item:
            return True

        return prev_item.status in ("completed", "cancelled")

    def _hold_archive(self, item_id: int, archive_id: int) -> None:
        """Hold the archive a dispatch prints into until it ends (archive_work)."""
        from backend.app.services import archive_work

        self._release_held_archive(item_id)
        archive_work.hold(archive_id)
        self._held_archives[item_id] = archive_id

    async def _discard_unsent_new_archive(self, item_id: int) -> None:
        """Remove the archive a dispatch created when it sent no print (#4110).

        A failed or cancelled start left it behind as "Not printed", with no
        reason and its file on disk. Kept when the job went back to pending
        (its next dispatch prints into it), when the job consumed its File
        Manager file, and when anything else uses it: another job, a batch,
        or a dispatch holding it. Best-effort: a failure
        here leaves the archive as it was before this fix.
        """
        archive_id = self._unsent_new_archives.pop(item_id, None)
        if archive_id is None:
            return
        from backend.app.models.print_batch import PrintBatch
        from backend.app.services import archive_work
        from backend.app.services.archive import ArchiveService

        try:
            # Its own session: the dispatch's may be the one that failed.
            async with async_session() as db:
                item = await db.get(PrintQueueItem, item_id)
                if item is not None and item.status not in ("failed", "cancelled"):
                    return
                if archive_work.is_held(archive_id):
                    return
                other_job = await db.scalar(
                    select(PrintQueueItem.id)
                    .where(PrintQueueItem.archive_id == archive_id, PrintQueueItem.id != item_id)
                    .limit(1)
                )
                batch = await db.scalar(select(PrintBatch.id).where(PrintBatch.archive_id == archive_id).limit(1))
                if other_job is not None or batch is not None:
                    return
                if item is not None and item.archive_id == archive_id:
                    # A job that consumed its File Manager file prints from
                    # this archive, the only copy left of the file.
                    if item.library_file_id is None:
                        return
                    # The job row would go with the archive (ON DELETE CASCADE).
                    item.archive_id = None
                    await db.commit()
                if await ArchiveService(db).delete_archive(archive_id):
                    logger.info("Queue item %s: removed archive %s, its print was never sent", item_id, archive_id)
        except Exception as e:
            logger.warning("Queue item %s: could not remove unsent archive %s: %s", item_id, archive_id, e)

    def _release_held_archive(self, item_id: int) -> None:
        from backend.app.services import archive_work

        if (archive_id := self._held_archives.pop(item_id, None)) is not None:
            archive_work.release(archive_id)

    @staticmethod
    async def _printing_elsewhere(db: AsyncSession, archive_id: int) -> bool:
        """Whether a print of the archive is running (its run open)."""
        from backend.app.models.print_log import INCLUDE_OPEN_RUNS, RUN_OPEN, PrintLogEntry

        return (
            await db.scalar(
                select(PrintLogEntry.id)
                .where(PrintLogEntry.archive_id == archive_id, PrintLogEntry.status == RUN_OPEN)
                .limit(1)
                .execution_options(**{INCLUDE_OPEN_RUNS: True})
            )
            is not None
        )

    @staticmethod
    async def _vp_prefers_filename(db: AsyncSession, library_file: LibraryFile) -> bool:
        """Whether a virtual printer's upload names its archive after the file.

        Settings > Virtual Printer chooses between the file name and the title
        in the 3MF for the archives of uploads; other files keep the default.
        """
        from backend.app.api.routes.settings import get_setting
        from backend.app.services.virtual_printer.library_store import SOURCE_TYPE

        if library_file.source_type != SOURCE_TYPE:
            return False
        return (await get_setting(db, "virtual_printer_archive_name_source")) == "filename"

    async def _claim_reusable_archive(
        self, db: AsyncSession, item: PrintQueueItem, file_path: Path
    ) -> PrintArchive | None:
        """The archive a library dispatch adds its run to, or None for a new one.

        The same file of the same owner, in the same project, archived from
        this library file or from none (one since deleted, or a print started
        elsewhere), with its copy of the file still on disk. Also while it is
        printing, queued or finishing elsewhere: each print of an archive is
        its own run, with its own start, end, charge, energy, outcome,
        timelapse and photos (archive redesign), as for the copies of a batch.
        """
        from backend.app.services.archive import ArchiveService

        # Off the file as it is now: the stored hash is not refreshed when the
        # file changes on disk (an external folder, overwritten in place).
        content_hash = await asyncio.to_thread(ArchiveService.compute_file_hash, file_path)
        owner = (
            PrintArchive.created_by_id.is_(None)
            if item.created_by_id is None
            else PrintArchive.created_by_id == item.created_by_id
        )
        project = (
            PrintArchive.project_id.is_(None) if item.project_id is None else PrintArchive.project_id == item.project_id
        )
        candidates = (
            await db.scalars(
                select(PrintArchive)
                .where(
                    PrintArchive.content_hash == content_hash,
                    owner,
                    project,
                    or_(PrintArchive.library_file_id == item.library_file_id, PrintArchive.library_file_id.is_(None)),
                    PrintArchive.deleted_at.is_(None),
                )
                .order_by(PrintArchive.id.desc())
            )
        ).all()
        from backend.app.services import archive_work

        for candidate in candidates:
            # Not one a merge is moving into another archive right now; held
            # from here, with no await between, until the dispatch ends.
            if archive_work.is_merging(candidate.id):
                continue
            if candidate.file_path and (settings.base_dir / candidate.file_path).is_file():
                self._hold_archive(item.id, candidate.id)
                return candidate
        return None

    async def _repoint_siblings_at_archive(
        self,
        db: AsyncSession,
        *,
        consumed_library_file_id: int,
        archive_id: int,
        dispatched_item_id: int,
    ) -> int:
        """Move the other queue items off a library row that is about to be deleted (#2819).

        ``cleanup_library_after_dispatch`` consumes the library row: the printer-card
        upload-and-print flow uploads a transient file, prints it, and deletes it.
        Queue creation happily puts that flag on every copy of a ``quantity > 1``
        request, and ``_clone_queue_item`` copies ``library_file_id`` onto batch
        clones, so the first dispatch could pull the file out from under rows that
        had not run yet. What those rows did next depended on the database, and
        neither answer was right: SQLite ships with ``PRAGMA foreign_keys`` off, so
        the ``ON DELETE CASCADE`` on ``print_queue.library_file_id`` never fired and
        they were left pointing at a row that no longer existed, failing with
        "Library file not found" whenever someone started them -- or sitting
        ``pending`` forever under ``manual_start``. PostgreSQL enforces the same
        constraint, so there the rows were deleted outright and the queued copies
        simply vanished, with no error and no history.

        The archive holds its own copy of the 3MF, so the remaining copies can print
        from it instead. Two things happen here, and both must happen *before* the
        delete -- afterwards there is nothing left to repair on PostgreSQL:

        * every row still naming the file has ``library_file_id`` cleared, which is
          what takes it out of the cascade's reach. That covers rows this cannot
          re-point as well -- a copy already printing from its own archive, and the
          finished ones, which are not spare parts but the record a batch order
          counts its progress from.
        * the rows that still need something to print are pointed at the archive.

        Returns how many items were re-pointed.
        """
        variant_item_ids = (
            (
                await db.execute(
                    select(PrintQueueVariant.queue_item_id).where(
                        PrintQueueVariant.library_file_id == consumed_library_file_id
                    )
                )
            )
            .scalars()
            .all()
        )
        # Candidate rows naming the consumed file have to go rather than be
        # cleared: `library_file_id` is NOT NULL there, so there is no way to keep
        # one out of the cascade. This is what PostgreSQL already does, and
        # _candidates_for skips such a variant on SQLite anyway, so no selection
        # outcome changes -- the two backends simply stop disagreeing about
        # whether the row is still there.
        #
        # It also has to happen before the re-point below: a cross-model item
        # (#671) picks a variant every pass and folds it onto the row, and
        # _resolve_variant clears archive_id as it does so, which would undo the
        # re-point on the very next lap.
        await db.execute(delete(PrintQueueVariant).where(PrintQueueVariant.library_file_id == consumed_library_file_id))

        # An item left with other candidates still has somewhere to go, and those
        # carry their own target model -- pointing it at this archive would print a
        # file the matcher never chose. It is excluded from the re-point and simply
        # re-resolves against what is left.
        surviving_variant_item_ids = set(
            (
                await db.execute(
                    select(PrintQueueVariant.queue_item_id).where(
                        PrintQueueVariant.queue_item_id.in_(variant_item_ids) if variant_item_ids else false()
                    )
                )
            )
            .scalars()
            .all()
        )
        repoint_ids = set(
            (
                await db.execute(
                    select(PrintQueueItem.id)
                    .where(PrintQueueItem.id != dispatched_item_id)
                    .where(PrintQueueItem.archive_id.is_(None))
                    # "skipped" belongs here with the two live states: it is not
                    # terminal. Clearing a printer's previous-success gate puts
                    # every item skipped by it back to "pending"
                    # (resume_after_failure), and one restored onto a deleted
                    # file is the same orphan by a slower route. "failed",
                    # "cancelled", "aborted" and "completed" never return.
                    .where(PrintQueueItem.status.in_(("pending", "printing", "skipped")))
                    .where(
                        PrintQueueItem.id.notin_(surviving_variant_item_ids) if surviving_variant_item_ids else true()
                    )
                    .where(
                        or_(
                            PrintQueueItem.library_file_id == consumed_library_file_id,
                            PrintQueueItem.id.in_(variant_item_ids) if variant_item_ids else false(),
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
        if repoint_ids:
            await db.execute(
                update(PrintQueueItem)
                .where(PrintQueueItem.id.in_(repoint_ids))
                .values(
                    archive_id=archive_id,
                    library_file_id=None,
                    # The file this flag named is already consumed. Leaving it set
                    # would arm every re-pointed copy to delete whatever library
                    # row it is next given.
                    cleanup_library_after_dispatch=False,
                )
            )
            logger.info(
                "Queue items %s: re-pointed at archive %s -- library file %s was consumed by item %s",
                sorted(repoint_ids),
                archive_id,
                consumed_library_file_id,
                dispatched_item_id,
            )

        # Everything else that still names the file: taken out of the cascade's
        # reach without touching what it prints. The file is gone either way; what
        # this preserves is the row.
        await db.execute(
            update(PrintQueueItem)
            .where(PrintQueueItem.id != dispatched_item_id)
            .where(PrintQueueItem.library_file_id == consumed_library_file_id)
            .values(library_file_id=None)
        )
        return len(repoint_ids)

    async def _power_off_if_needed(self, db: AsyncSession, item: PrintQueueItem):
        """Schedule power-off if the queue item enabled auto_off_after.

        Delegates to the smart-plug manager so the off honours each plug's
        configured strategy (time delay or temperature threshold), is cancelled
        if the printer starts printing again, and never cuts power on a loaded
        print (#1890). Previously this hardcoded a 50°C / 600s cooldown wait and
        powered off on the timeout regardless of print state.
        """
        if not item.auto_off_after:
            return
        try:
            await smart_plug_manager.schedule_off_after_queue_job(item.printer_id, db)
        except Exception as e:
            logger.warning("Auto-off: Failed to schedule power-off for printer %s: %s", item.printer_id, e)

    async def _get_job_name(self, db: AsyncSession, item: PrintQueueItem) -> str:
        """Get a human-readable name for a queue item."""
        if item.archive_id:
            result = await db.execute(select(PrintArchive).where(PrintArchive.id == item.archive_id))
            archive = result.scalar_one_or_none()
            if archive:
                return archive.filename.replace(".gcode.3mf", "").replace(".3mf", "")
        if item.library_file_id:
            result = await db.execute(LibraryFile.active().where(LibraryFile.id == item.library_file_id))
            library_file = result.scalar_one_or_none()
            if library_file:
                return library_file.filename.replace(".gcode.3mf", "").replace(".3mf", "")
        # A cross-model item (#671) holds no file of its own until a printer is
        # picked, so name it after its first candidate — otherwise every waiting
        # notification for one reads "Job #12". Queried rather than read off
        # item.variants because callers outside the selection loop have not
        # eager-loaded them, and a lazy load raises in async.
        first_variant_name = (
            await db.execute(
                select(LibraryFile.filename)
                .join(PrintQueueVariant, PrintQueueVariant.library_file_id == LibraryFile.id)
                .where(PrintQueueVariant.queue_item_id == item.id)
                .order_by(PrintQueueVariant.position, PrintQueueVariant.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if first_variant_name:
            return first_variant_name.replace(".gcode.3mf", "").replace(".3mf", "")
        return f"Job #{item.id}"

    async def _get_printer(self, db: AsyncSession, printer_id: int) -> Printer | None:
        """Get printer by ID."""
        result = await db.execute(select(Printer).where(Printer.id == printer_id))
        return result.scalar_one_or_none()

    async def _notify_dispatch_gave_up(
        self,
        queue_item_id: int,
        printer_id: int,
        created_by_id: int | None,
        reason: str = "Printer accepted the file but never started printing",
    ) -> None:
        """Tell the user the queue item was failed after exhausting its dispatch retries.

        Called from the watchdog, which is a background task with no session of
        its own — hence the fresh one here. Best-effort throughout: the row is
        already marked failed and that is the load-bearing part; a notification
        provider being down must not resurrect the retry loop we just stopped.

        ``reason`` defaults to the exhausted-retries wording. The command-rejected
        path passes its own, because "accepted the file but never started" is the
        opposite of what happened there — the printer refused it outright (#2732).
        """
        try:
            async with async_session() as db:
                item = await db.get(PrintQueueItem, queue_item_id)
                if not item:
                    return
                job_name = await self._get_job_name(db, item)
                printer = await self._get_printer(db, printer_id)
                await notification_service.on_queue_job_failed(
                    job_name=job_name,
                    printer_id=printer_id,
                    printer_name=printer.name if printer else "Unknown",
                    reason=reason,
                    db=db,
                )
        except Exception as e:
            logger.warning("Queue item %s: give-up notification failed: %s", queue_item_id, e)

        try:
            await ws_manager.send_queue_item_failed(
                user_id=created_by_id,
                queue_item_id=queue_item_id,
                printer_id=printer_id,
                reason="never_started",
            )
        except Exception:
            pass  # toast is best-effort

    async def _filament_short_on(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        printer_id: int,
        *,
        require_known: bool = False,
    ) -> bool:
        """Would ``item`` be held for a filament deficit on ``printer_id`` (#3137)?

        Asks what ``_block_on_filament_deficit`` would answer once the item is
        assigned there, with the mapping the item would get there, but changes
        nothing. The model-based matcher uses it to prefer a printer whose
        spools can finish the job.

        False whenever the gate would let the item through: "Print Anyway",
        no mapping, or a check that fails. With ``require_known`` all three of
        those, and any printed slot whose remaining amount is unknown, count
        as short instead: releasing a held job starts it with nobody asked, so
        it needs the amount on record, not merely nothing against it.
        """
        if item.skip_filament_check:
            return False
        try:
            mapping = await self._compute_ams_mapping_for_printer(db, printer_id, item)
            if not mapping:
                return require_known
            deficit = await compute_deficit_for_queue_item(
                db, item, printer_id=printer_id, ams_mapping=mapping, require_known=require_known
            )
        except Exception as e:
            logger.warning("Filament deficit check failed for item %s on printer %s: %s", item.id, printer_id, e)
            return require_known
        if deficit:
            self._short_deficit_memo[self._unmatched_key(item, printer_id)] = deficit
        return bool(deficit)

    async def _short_text_on(self, db: AsyncSession, item: PrintQueueItem, printer_id: int) -> str:
        """The spools ``_filament_short_on`` found too short on ``printer_id`` this pass, worded (#4033).

        What that check read, not a second reading: the reason names the
        amounts the printer was passed over for. "" when it found none.
        """
        deficit = self._short_deficit_memo.get(self._unmatched_key(item, printer_id), [])
        return await self._describe_deficit_on(db, item, deficit, printer_id)

    async def _describe_deficit_on(
        self, db: AsyncSession, item: PrintQueueItem, deficit: list[FilamentDeficit], printer_id: int
    ) -> str:
        """``_describe_deficit`` with the job's colours and the slot names of ``printer_id``."""
        if not deficit:
            return ""
        return _describe_deficit(
            deficit,
            await self._deficit_color_names(db, item, deficit),
            printer_tray_layout(printer_id, printer_manager),
        )

    async def _short_filaments_on(self, db: AsyncSession, item: PrintQueueItem, printer_id: int) -> list[TodoFilament]:
        """The filaments whose spools on ``printer_id`` cannot finish ``item``, structured (#3587, #3615).

        The question of ``_filament_short_on`` answered with the slots instead
        of a yes; [] when it is not short or cannot be told. Recording only.
        """
        if item.skip_filament_check:
            return []
        try:
            mapping = await self._compute_ams_mapping_for_printer(db, printer_id, item)
            if not mapping:
                return []
            deficit = await compute_deficit_for_queue_item(db, item, printer_id=printer_id, ams_mapping=mapping)
            return await self._deficit_todo_filaments(db, item, deficit, printer_id) if deficit else []
        except Exception as e:
            logger.debug("Queue item %s: short filaments on printer %s not read: %s", item.id, printer_id, e)
            return []

    async def _notify_filament_wait_once(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        previous_reason: str | None,
        new_reason: str,
        printer_id: int | None,
        target_model: str = "",
        filaments: Sequence[NotificationFilament] = (),
    ) -> bool:
        """Say once that a job skipped for filament needs a spool (#3587).

        With a limit the one moment is the job gaining priority; without one it
        is the job starting to wait for filament. Whether that was told already,
        by this job before a printer went busy in between or by a copy of it,
        `_tell_waiting` decides (#3967). True when it was said now.
        """
        previous = previous_reason or ""
        if new_reason.endswith(_HAS_PRIORITY):
            saved_shows_it = previous.endswith(_HAS_PRIORITY)
        elif _PRIORITY_IN_RE.search(new_reason):
            return False
        elif _is_filament_wait(new_reason):
            saved_shows_it = _is_filament_wait(previous)
        else:
            return False
        if saved_shows_it:
            return False
        return await self._tell_waiting(
            db,
            item,
            new_reason,
            target_model=target_model,
            printer_id=printer_id,
            once_per_job=True,
            filaments=filaments,
        )

    async def _tell_waiting(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        reason: str,
        *,
        target_model: str,
        printer_id: int | None = None,
        text: str | None = None,
        once_per_job: bool = False,
        filaments: Sequence[NotificationFilament] = (),
    ) -> bool:
        """Send "Queue Job Waiting" for *reason*, unless all it asks for was told already (#3967).

        The callers decide that a notice is due, as each always has; whether
        another job, a copy or this job before a refused upload already told
        the same thing for the same printer or models, `_WaitNotices` decides.
        *text* is what the notice says, when it is not the reason itself.
        *once_per_job*: see `_WaitNotices.claim`. *filaments* is what the reason
        names, as data for the notification (#3641). True when it was sent.
        """
        asks = {ask for ask in _asks_of(item, reason) if ask[0] != _STOCK}
        if asks and not self._wait_notices.claim(item.id, _notice_scope(item), asks, once_per_job=once_per_job):
            logger.debug("Queue item %s: waiting notice already told — %s", item.id, reason)
            return False
        try:
            await notification_service.on_queue_job_waiting(
                job_name=await self._get_job_name(db, item),
                target_model=target_model,
                waiting_reason=reason if text is None else text,
                db=db,
                printer_id=printer_id,
                filaments=filaments,
            )
        except Exception as e:
            # A queue that stops dispatching because a notification provider
            # is down would be worse than a notice that did not go out.
            logger.debug("Waiting notification failed for item %s: %s", item.id, e)
        return True

    async def _tell_out_of_stock(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        reason: str,
        *,
        filament: str,
        target_model: str,
        printer_id: int | None = None,
        out_of_stock: list[str] | None = None,
    ) -> None:
        """Send "Filament Out of Stock" for *reason*, unless told already for its printer or models (#3590, #3967).

        *out_of_stock* names the filaments when the reason is not one the
        matcher writes (the staged unmatched-filament hold).
        """
        if out_of_stock is not None:
            asks = {(_STOCK, _one_spelling(text)) for text in out_of_stock}
        else:
            asks = {ask for ask in _asks_of(item, reason) if ask[0] == _STOCK}
        if asks and not self._wait_notices.claim(item.id, _notice_scope(item), asks):
            logger.debug("Queue item %s: out-of-stock notice already told — %s", item.id, filament)
            return
        try:
            await notification_service.on_filament_out_of_stock(
                job_name=await self._get_job_name(db, item),
                target_model=target_model,
                filament=filament,
                db=db,
                printer_id=printer_id,
            )
        except Exception as e:
            logger.debug("Out-of-stock notification failed for item %s: %s", item.id, e)

    async def _settle_wait_notices(
        self,
        db: AsyncSession,
        items: list[PrintQueueItem],
        dispatched: set[int],
        reasons_before: dict[int, tuple[_NoticeScope, str | None]],
    ) -> None:
        """Bring what was told in line with the reasons this pass left (#3967).

        A job going out keeps what it was told while it is matched and its
        upload runs: a refused upload hands it back with no reason, and the next
        pass must not tell the same thing again. Any other job without a reason
        is waiting for nothing and lets go of it all. A filament a job going out
        waited for on the printer that took it (*reasons_before*: the scopes
        and reasons the pass started from) was loaded there, so it is done for
        every job.
        """
        shown: dict[int, tuple[_NoticeScope, set[tuple[str, str]]] | None] = {}
        for item in items:
            if item.waiting_reason is not None:
                shown[item.id] = (_notice_scope(item), _asks_of(item))
            elif item.id in dispatched:
                shown[item.id] = None
            else:
                self._wait_notices.forget(item.id)
        sent_to: dict[int, tuple[int, str]] = {}
        targets = {item.id: item.printer_id for item in items if item.id in dispatched and item.printer_id}
        met: set[_NoticeKey] = set()
        if targets:
            names: dict[int, str] = {}
            try:
                async with db.begin_nested():
                    rows = await db.execute(
                        select(Printer.id, Printer.name).where(Printer.id.in_(set(targets.values())))
                    )
                    names = {pid: name or "" for pid, name in rows.all()}
            except Exception as e:
                logger.warning("Could not read printer names for the queue waits told: %s", e)
            sent_to = {item_id: (pid, names.get(pid, "")) for item_id, pid in targets.items()}
            by_id = {item.id: item for item in items}
            for item_id, (_pid, name) in sent_to.items():
                item = by_id[item_id]
                scope, before = reasons_before.get(item_id, (None, None))
                if name and scope and before:
                    asks = _wait_asks(before, _item_models(item), _job_identity(item), on=name)
                    met |= {(scope, kind, text) for kind, text in asks}
        self._wait_notices.settle(shown, sent_to, met)

    async def _prune_wait_notices(self, db: AsyncSession, pending_ids: set[int]) -> None:
        """Let jobs that left the queue go of what was told, reading which of them started (#3967)."""
        printed: set[int] = set()
        if left := self._wait_notices.left(pending_ids):
            try:
                async with db.begin_nested():
                    rows = await db.execute(
                        select(PrintQueueItem.id).where(
                            PrintQueueItem.id.in_(left),
                            or_(
                                PrintQueueItem.started_at.is_not(None),
                                PrintQueueItem.status.in_(("printing", "completed")),
                            ),
                        )
                    )
                    printed = set(rows.scalars().all())
            except Exception as e:
                # Read as not started: the waiting jobs keep the filament told.
                logger.warning("Could not read which jobs that left the queue started: %s", e)
        self._wait_notices.prune(pending_ids, printed)

    async def _release_restocked_waits(self, db: AsyncSession, items: list[PrintQueueItem]) -> None:
        """Let every job go of "none left in inventory" for a filament the inventory has again (#3967).

        A staged job keeps its reason, and a busy printer hides another job's, so
        the reason cannot say that the filament was bought in between. Only
        forced colours are ever marked, so the overrides name them all.
        """
        back: set[_NoticeKey] = set()
        for item in items:
            stock_keys = {key for key in self._wait_notices.held_by(item.id) if key[1] == _STOCK} - back
            if not stock_keys:
                continue
            sources = [item, *(vars(item).get("variants") or ())]
            for override in (o for source in sources for o in _forced_override_requirements(source)):
                # A model job's matcher names it by its canonical type (PA12-CF as
                # PA-CF), a staged job's hold by the override's own.
                names = {
                    _one_spelling(_describe_filament({**override, "type": t}, "nozzle_id"))
                    for t in (override["type"], canonical_filament_type(override["type"]))
                }
                keys = {key for key in stock_keys for name in names if _asks_for(key[2], name, _item_models(item))}
                if not keys:
                    continue
                # Written when none of the approved colours was left, so any one of them ends it (#3721).
                for c in accepted_colors(override):
                    if await self._has_stock(db, override["type"] or "", c["color"], c["tray_info_idx"]):
                        back |= keys
                        break
        if back:
            self._wait_notices.release(back)

    async def _release_loaded_staged_waits(self, db: AsyncSession, items: list[PrintQueueItem]) -> None:
        """Let staged jobs go of a missing filament that is loaded by now (#3967).

        A job staged by the unmatched-filament hold keeps its reason while it is
        staged, so the reason cannot say that the filament was there in between.
        Read from the trays instead, in every pass: a print that uses it starts
        in a pass that sees it loaded. Once it was there, the filament running
        out again is new for the next job, and so is the inventory having none.
        """
        self._staged_loaded = {i.id: self._staged_loaded[i.id] for i in items if i.id in self._staged_loaded}
        printers: dict[tuple[str, str | None], list[Printer]] = {}
        for item in items:
            if not item.manual_start or item.skip_filament_check or not self._wait_notices.held_by(item.id):
                continue
            try:
                # A failed read must not take the pass's transaction with it.
                async with db.begin_nested():
                    loaded = await self._staged_filaments_loaded(db, item, printers)
            except Exception as e:
                # Read as not loaded: what was told stays told.
                logger.warning("Could not read whether queue item %s has its filament by now: %s", item.id, e)
                continue
            if not loaded:
                continue
            scope = _notice_scope(item)
            asks = {ask for ask in _asks_of(item) if ask[0] == _ASK}
            asks |= {(_STOCK, _one_spelling(name)) for name in loaded}
            self._wait_notices.release({(scope, kind, text) for kind, text in asks})

    async def _staged_filaments_loaded(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        printers_by_model: dict[tuple[str, str | None], list[Printer]],
    ) -> set[str]:
        """The filaments a job's unmatched-filament hold names that a printer it may take has loaded now.

        For a job with versions for several models, each printer is asked with
        the version it would print. *printers_by_model* is filled for the pass.
        """
        reason = item.waiting_reason or ""
        held_name = ""
        asked: list[tuple[Printer, PrintQueueItem]] = []
        if item.printer_id:
            printer = await self._get_printer(db, item.printer_id)
            if printer is not None:
                held_name = printer.name or ""
                asked = [(printer, item)]
        if not _is_unmatched_hold_reason(reason, held_name):
            return set()
        if not item.printer_id:
            for candidate in _candidates_for(item):
                key = (candidate.target_model or "", item.target_location)
                if key not in printers_by_model:
                    printers_by_model[key] = await self._printers_for_model(db, *key)
                version = item
                if candidate.variant is not None:
                    # A stand-in: the staged job's own row must not change.
                    columns = {c.key: getattr(item, c.key) for c in PrintQueueItem.__table__.columns}
                    version = cast(PrintQueueItem, SimpleNamespace(**columns))
                    self._resolve_variant(version, candidate)
                asked += [(printer, version) for printer in printers_by_model[key]]
        wanted = reason.removeprefix(f"{held_name.strip()}{_UNMATCHED_HOLD_VERB}").removeprefix(_UNMATCHED_HOLD_PREFIX)
        named = {name.removesuffix(_NO_STOCK_SUFFIX) for name in wanted.split(", ")}
        loaded: set[str] = set()
        for printer, version in asked:
            loaded |= await self._loaded_for(db, version, printer.id)
        return named & loaded

    async def _loaded_for(self, db: AsyncSession, item: PrintQueueItem, printer_id: int) -> frozenset[str]:
        """The filaments ``item`` needs that a printer has loaded, read again only when its trays or the job changed.

        A staged job can wait for days, and the answer takes a match and the
        file's requirements.
        """
        trays = self._tray_state(printer_id)
        if trays is None:
            # No tray reported says nothing of what is loaded.
            return frozenset()
        status = printer_manager.get_status(printer_id)
        state = (
            trays,
            bool(getattr(getattr(status, "fila_switch", None), "installed", False)),
            item.archive_id,
            item.library_file_id,
            item.plate_id,
            item.filament_overrides,
            await self._creator_filament_scope(db, item.created_by_id),
        )
        known = self._staged_loaded.setdefault(item.id, {})
        # By file too: two versions of a job can be for one model.
        key = (printer_id, item.library_file_id, item.plate_id)
        if key in known and known[key][0] == state:
            return known[key][1]
        mapping = await self._compute_ams_mapping_for_printer(db, printer_id, item)
        required = await self._unmatched_requirements(db, item, printer_id, [])
        missing = await self._unmatched_requirements(db, item, printer_id, mapping)
        loaded = frozenset(_describe_filament(r, "nozzle_id") for r in required) - {
            _describe_filament(r, "nozzle_id") for r in missing
        }
        known[key] = (state, loaded)
        return loaded

    async def _load_wait_notices(self, db: AsyncSession) -> None:
        """Read what was told before a restart, once per process (#3967)."""
        if self._wait_notices.loaded:
            return
        try:
            async with db.begin_nested():
                row = (
                    await db.execute(select(Settings).where(Settings.key == _WAIT_NOTICES_SETTING_KEY))
                ).scalar_one_or_none()
        except Exception as e:
            # Tried again next pass; nothing is saved over the row until it was read.
            logger.warning("Could not read the queue waits already told: %s", e)
            return
        self._wait_notices.loads(row.value if row else None, keep=True)
        self._wait_notices.loaded = True

    async def _save_wait_notices(self, db: AsyncSession, *, commit: bool = False) -> str | None:
        """Write what was told to its settings row when it changed (#3967).

        In a savepoint, so a failure leaves the pass's own changes alone. With
        *commit* it is committed here; otherwise the pass commits it with its
        selections and marks it saved then, from what this returns.
        """
        serialized = self._wait_notices.dumps()
        if not self._wait_notices.loaded or serialized == self._wait_notices.saved:
            return None
        try:
            from backend.app.core.db_dialect import upsert_setting

            async with db.begin_nested():
                await upsert_setting(db, Settings, _WAIT_NOTICES_SETTING_KEY, serialized)
            if commit:
                await db.commit()
                self._wait_notices.saved = serialized
        except Exception as e:
            # Kept in memory all the same; a restart may tell a copy again.
            logger.warning("Could not save the queue waits already told: %s", e)
            return None
        return serialized

    async def _reservable_printer_for_model(
        self,
        db: AsyncSession,
        candidates: list[_ModelCandidate],
        exclude_ids: set[int],
        item: PrintQueueItem,
        printer_scope: PrinterScope,
        require_plate_clear: bool,
    ) -> Printer | None:
        """The printer a prioritised "any model" job waiting for filament keeps free (#3587).

        The first idle printer the normal selection would walk to: candidates in
        their order, each model's printers in the configured dispatch order
        (#2915, #3480). Idle only, so a busy printer's own queue is not
        disturbed. Worked out afresh every pass and never stored.
        """
        for candidate in candidates:
            if candidate.target_model is None:
                continue
            for printer in await self._printers_for_model(
                db, candidate.target_model, item.target_location, printer_scope
            ):
                if printer.id in exclude_ids or not printer_manager.is_connected(printer.id):
                    continue
                # A plate changer with no plate left takes no work (#3575), so it
                # is never the printer kept free.
                if printer.id in self._plate_changer_empty or printer.id in self._no_sd_card:
                    continue
                if not self._is_printer_idle(printer.id, require_plate_clear):
                    continue
                # The printer the job lands on must have passed its last print
                # (#3587); one that failed is passed over, as in the matcher.
                if item.require_previous_success and not await self._check_previous_success(
                    db, item, printer_id=printer.id
                ):
                    continue
                if _wrong_nozzle_label(
                    printer.name,
                    printer_manager.get_status(printer.id),
                    candidate.sliced_nozzle,
                    candidate.extruder_nozzles,
                    candidate.extruder_flows,
                ):
                    continue
                return printer
        return None

    async def _release_short_model_hold(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        unavailable: set[int],
        require_plate_clear: bool,
        printer_scope: PrinterScope,
    ) -> bool:
        """Free an "any model" job held for low filament once a printer can run it (#3137).

        The deficit gate holds a model-based job on the printer the matcher
        gave it, because "Print Anyway" needs a printer to print on. When
        another idle printer of the job's model has the filament, the job is
        moved to that printer and its hold lifted, and the fixed-printer
        branch dispatches it in this same pass, through the same checks a
        held job meets when the user presses Start. It is moved rather than
        put back in the pool because the model-based branch would pick again
        without requiring the amounts on record (below), and could pick a
        different printer. Only the deficit gate sets ``filament_short``, so a
        job held for any other reason stays held.

        The printer it is held on is left out: a spool loaded there is started
        with Start, as before, rather than while someone may still be loading
        the next one. Each job is checked at most every
        ``_SHORT_HOLD_RECHECK_SECONDS``, as every check matches its filament
        on each idle printer again.

        Cross-model jobs (#671) stay held: checking a variant writes its file
        onto the item, which would leave a job that is not moved holding
        another variant's file for the printer it waits on.

        A printer qualifies only on a positive finding: every slot the plate
        prints mapped to a spool whose remaining amount is on record and
        enough. A printer whose spools Bambuddy does not track is not one.

        Returns True when the job was moved. A check that fails keeps the hold
        rather than stopping the queue pass.
        """
        if not item.filament_short or item.skip_filament_check or item.printer_id is None:
            return False
        if not item.target_model or item.variants:
            return False
        now = time.monotonic()
        if now - self._short_hold_checked_at.get(item.id, float("-inf")) < _SHORT_HOLD_RECHECK_SECONDS:
            return False
        self._short_hold_checked_at[item.id] = now

        try:
            candidates = _candidates_for(item)
            if not candidates:
                return False
            effective_types, filament_overrides = _filament_constraints(candidates[0])

            async def is_short(pid: int) -> bool:
                return await self._filament_short_on(db, item, pid, require_known=True)

            async def unmatched_on(pid: int) -> list[str]:
                return await self._unmatched_on(db, item, pid)

            # Moved only to a printer that passed its last print, as the model
            # branch would pick (#3965): the fixed-printer branch would skip it there.
            failed = (
                await self._failed_printers_for_model(db, item, item.target_model, item.target_location, printer_scope)
                if item.require_previous_success
                else set()
            )

            match_id, _ = await self._find_idle_printer_for_model(
                db,
                item.target_model,
                unavailable | {item.printer_id} | failed,
                effective_types,
                item.target_location,
                filament_overrides=filament_overrides,
                require_plate_clear=require_plate_clear,
                printer_scope=printer_scope,
                is_short=is_short,
                unmatched_on=unmatched_on,
                sliced_nozzle=candidates[0].sliced_nozzle,
                extruder_nozzles=candidates[0].extruder_nozzles,
                external_only=candidates[0].external_spool_only,
                extruder_flows=candidates[0].extruder_flows,
            )
            # Every idle printer short comes back as the first of them.
            if match_id is None or await is_short(match_id):
                return False
        except Exception as e:
            logger.warning("Queue item %s: looking for another printer failed: %s", item.id, e)
            return False

        logger.info(
            "Queue item %s: printer %s has the filament it was short of on printer %s — moving it there",
            item.id,
            match_id,
            item.printer_id,
        )
        self._short_hold_checked_at.pop(item.id, None)
        item.printer_id = match_id
        # Resolved against the printer it leaves (#3239): the tray mapping and
        # the nozzle positions.
        drop_printer_resolved(item)
        item.manual_start = False
        item.filament_short = False
        item.waiting_reason = None
        await db.commit()

        try:
            printer = await self._get_printer(db, match_id)
            await notification_service.on_queue_job_assigned(
                job_name=await self._get_job_name(db, item),
                printer_id=match_id,
                printer_name=printer.name if printer else "Unknown",
                target_model=item.target_model,
                db=db,
            )
        except Exception as e:
            logger.debug("Assignment notification failed for item %s: %s", item.id, e)
        return True

    async def _filament_deficit_verdict(self, db: AsyncSession, item: PrintQueueItem) -> list[FilamentDeficit] | None:
        """The short slots of ``item`` on its printer, or None when there is no verdict.

        None for "Print Anyway" and for a check that fails: neither says the
        spool is fine, so the staging caller leaves a stale flag alone then.
        """
        # User has explicitly acknowledged the deficit ("Print Anyway") —
        # don't re-flag, don't even compute. Without this short-circuit the
        # scheduler bounces between "user said anyway" (route clears
        # manual_start) and "scheduler re-blocked" (this method re-flags it
        # on identical spool state) (#1698-followup).
        if item.skip_filament_check:
            # #1762 diagnostic: surface the short-circuit at INFO so a
            # future "Print Anyway didn't work" report (e.g. issue #1762
            # comment 3) has actionable evidence in the support bundle
            # without needing DEBUG enabled.
            logger.info(
                "Queue item %s honouring user's Print Anyway acknowledgement — skipping deficit check",
                item.id,
            )
            return None

        try:
            return await compute_deficit_for_queue_item(db, item) or []
        except Exception as e:
            # Never let a flaky deficit check wedge the queue — log and let
            # dispatch proceed. The PrintModal-side check still runs on the
            # manual paths.
            logger.warning("Filament deficit check failed for item %s: %s", item.id, e)
            return None

    async def _filament_deficit(self, db: AsyncSession, item: PrintQueueItem) -> list[FilamentDeficit]:
        """Read-only: the slots whose spool cannot finish ``item``, [] when nothing to say (#3587)."""
        return await self._filament_deficit_verdict(db, item) or []

    def _wake_declined_for_filament(self, item: PrintQueueItem) -> tuple[str, list[NotificationFilament]] | None:
        """What a pinned job lacks on its switched-off printer, None to switch it on (#3587).

        Worded for the queue row, and as data for the notification (#3641).

        Declines only on positive evidence: the trays this printer last
        reported (#2876) cannot run this job as it is now. Never for a job the
        user said to print anyway. Nothing is carried over from an earlier pass,
        so moving the job, editing its overrides or loading the spool lifts the
        decision at once. With no tray reading the printer is woken, and what it
        then reports lets a later pass decide. The inventory-based deficit is
        not used: it pools spools on the printer's live backup setting and may
        ask Spoolman, neither of which is available while it is off.
        """
        if item.printer_id is None or item.skip_filament_check:
            return None
        candidates = _candidates_for(item)
        if not candidates:
            return None
        required_types, overrides = _filament_constraints(candidates[0])
        # Only forced colours: a pinned job's unforced override is a preference
        # the live mapping meets with a similar tray or any tray of the type.
        # The cached check treats zero exact matches as missing (that rule is
        # the model matcher's), which would keep the printer off for a job it
        # would print, and its trays would never refresh while it is off.
        forced = [o for o in overrides or [] if o.get("force_color_match")]
        external_only = candidates[0].external_spool_only
        shortfall = self._cached_filament_shortfall(
            item.printer_id, required_types, forced or None, external_only=external_only
        )
        if not shortfall:
            return None
        # Structured next to the text it backs, from the same inputs (#3615, #3641).
        behind: list[dict] = []
        entries = self._cached_filament_shortfall_entries(
            item.printer_id, required_types, forced or None, overrides_out=behind, external_only=external_only
        )
        self._record_hold(item.id, item.printer_id, item.target_model, [todo for _, todo in entries])
        return ", ".join(shortfall), _override_filaments(behind)

    async def _short_on_taken_printer(
        self, db: AsyncSession, item: PrintQueueItem
    ) -> tuple[str, list[NotificationFilament]] | None:
        """What a pinned job lacks on its printer while that printer is taken, for the row (#3964).

        The requirements without a tray, then the short spools, as on an idle
        printer (``_filament_wait_wanted``, #3966): named alone, the short spool
        made the row offer "Print Anyway" and left the filament to load out of
        the "To do" list (#4020). A missing filament is named without a short
        spool too, and when the mapping resolves nothing: "Busy" alone lost
        the job's filament wait and its "To do" entry (#4077).

        Worded for the queue row, and as data for the notification (#3641).

        Asked before the job's mapping is settled, so it uses the mapping the
        job would print with there (``_mapping_on_own_printer``: its stored one
        while that fits), and writes nothing to the item: settling it here
        could fail or rewrite a job that is not about to start. Records the
        filaments for the "To do" list. None for "Print Anyway", when the job
        lacks nothing or it cannot be told.
        """
        if item.printer_id is None or item.skip_filament_check:
            return None
        try:
            mapping = await self._mapping_on_own_printer(db, item.printer_id, item)
            unmatched = await self._unmatched_requirements(db, item, item.printer_id, mapping)
            # Without a mapping the deficit check would read the job's own
            # columns, not the trays it would get here.
            deficit = await compute_deficit_for_queue_item(db, item, ams_mapping=mapping) if mapping else []
            if not unmatched and not deficit:
                return None
            self._record_hold(
                item.id,
                item.printer_id,
                item.target_model,
                [todo_filament_from_requirement(r) for r in unmatched]
                + (await self._deficit_todo_filaments(db, item, deficit) if deficit else []),
            )
            short = await self._describe_deficit_on(db, item, deficit, item.printer_id)
        except Exception as e:
            logger.debug("Queue item %s: filament on taken printer %s not read: %s", item.id, item.printer_id, e)
            return None
        wanted = ", ".join(text for text in (_describe_unmatched(unmatched), short) if text)
        filaments = (_override_filaments(unmatched) if unmatched else []) + self._deficit_filaments(
            item.printer_id, deficit
        )
        return wanted, filaments

    async def _filament_wait_wanted(
        self, db: AsyncSession, item: PrintQueueItem, *, printer_name: str = ""
    ) -> tuple[str | None, list[NotificationFilament]]:
        """What ``item`` waits for on its printer: worded for the queue row, and as data (#3587, #3641).

        The requirements without a tray, then the short spools, in the same
        order in both; ``(None, [])`` when it lacks nothing. ``printer_name`` is
        for a job about to be given back to its model: a short spool's slot is
        that printer's, so it goes first (#4033).
        """
        deficit = await self._filament_deficit(db, item)
        unmatched = await self._unmatched_filament(db, item)
        # Both, the missing ones first (#3966): naming only a short spool made
        # the row offer "Print Anyway", which would print without a filament
        # nobody was asked about. Structured for the "To do" list (#3615).
        self._record_hold(
            item.id,
            item.printer_id,
            item.target_model,
            [todo_filament_from_requirement(r) for r in unmatched]
            + (await self._deficit_todo_filaments(db, item, deficit) if deficit else []),
        )
        short = await self._describe_deficit_on(db, item, deficit, item.printer_id) if item.printer_id else ""
        wanted = ", ".join(text for text in (_describe_unmatched(unmatched), short) if text)
        if short and printer_name:
            wanted = f"{printer_name}: {wanted}"
        filaments = (_override_filaments(unmatched) if unmatched else []) + (
            self._deficit_filaments(item.printer_id, deficit) if deficit else []
        )
        return wanted or None, filaments

    def _deficit_filaments(self, printer_id: int | None, deficits: list[FilamentDeficit]) -> list[NotificationFilament]:
        """The short slots as notification filaments: type, slot label, and the colour of the spool in it.

        A deficit has no colour of its own; the loaded tray it names has one when
        the printer reports it. Taken as reported, with its alpha: a clear spool
        (``00000000``) cut to six digits would read as black.

        Looked up by global tray id, as the deficit check reads the trays: the
        deficit stores an external spool as ``(255, n)``, which no AMS-keyed
        lookup finds.
        """
        trays: dict[int, dict] = {}
        layout = None
        if printer_id is not None:
            layout = printer_tray_layout(printer_id, printer_manager)
            trays = _live_trays(printer_id)
        filaments = []
        for d in deficits:
            slot = None
            color = None
            if d.ams_id is not None and d.tray_id is not None:
                slot = _ams_slot_label(d.ams_id, d.tray_id, layout)
                tray = trays.get(_global_tray_from_assignment(d.ams_id, d.tray_id, layout))
                if tray and tray.get("tray_color"):
                    color = str(tray["tray_color"])
            filaments.append(
                NotificationFilament(
                    type=d.filament_type or None, color_hex=color, color_name=d.color_name or None, slot=slot
                )
            )
        return filaments

    def _tray_filaments(self, printer_id: int, tray_ids: Sequence[int]) -> list[NotificationFilament]:
        """The filaments in the given global trays as notification filaments: type, colour and slot (#3641)."""
        layout = printer_tray_layout(printer_id, printer_manager)
        trays = _live_trays(printer_id)
        return [
            NotificationFilament(
                type=trays.get(t, {}).get("tray_type") or None,
                color_hex=trays.get(t, {}).get("tray_color") or None,
                slot=_slot_label_from_global_tray(t, layout),
            )
            for t in tray_ids
        ]

    def _short_notice_filaments(self, printer_id: int, short: list[TodoFilament]) -> list[NotificationFilament]:
        """What ``_short_filaments_on`` found short on a printer, as the pinned short wait names it (#3641).

        Each short tray by type, slot and the colour of its spool; a filament
        with no tray on record by what the job asks for.
        """
        filaments: list[NotificationFilament] = []
        for f in short:
            if f.short_trays:
                filaments.extend(
                    self._deficit_filaments(
                        printer_id,
                        [
                            FilamentDeficit(
                                0, t.ams_id, t.tray_id, f.type, f.required_grams or 0.0, t.remaining_grams, t.color_name
                            )
                            for t in f.short_trays
                        ],
                    )
                )
            else:
                names = [name or color for color, name in ((f.color, f.color_name), *f.alt_colors)]
                filaments.append(
                    NotificationFilament(
                        type=f.type or None,
                        color_hex=f.color or None,
                        color_name=(" or ".join(names) if f.alt_colors else f.color_name) or None,
                    )
                )
        return filaments

    async def _block_on_filament_deficit(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
    ) -> bool:
        """Promote the item to manual_start when the assigned spool is short (#1496).

        Returns True when this dispatch attempt was blocked, False when the
        item is clear to start. A previously-flagged item whose spool has
        since been swapped to one with enough material clears the flag here
        so the next scheduler tick dispatches it.
        """
        deficit = await self._filament_deficit_verdict(db, item)
        if deficit is None:
            return False

        if deficit:
            item.filament_short = True
            item.manual_start = True
            await db.commit()
            self._record_hold(
                item.id, item.printer_id, item.target_model, await self._deficit_todo_filaments(db, item, deficit)
            )
            await self._note_hold_state(db, item)
            job_name = await self._get_job_name(db, item)
            printer = await self._get_printer(db, item.printer_id) if item.printer_id else None
            logger.info(
                "Queue item %s blocked on filament deficit (%d slot(s)) — promoted to manual_start",
                item.id,
                len(deficit),
            )
            try:
                await notification_service.on_queue_job_waiting(
                    job_name=job_name,
                    target_model=(printer.model if printer else "") or "",
                    waiting_reason=_describe_deficit_for_notification(
                        deficit,
                        printer.name if printer else None,
                        printer_tray_layout(item.printer_id, printer_manager) if item.printer_id else None,
                        await self._deficit_color_names(db, item, deficit),
                    ),
                    db=db,
                    printer_id=item.printer_id,
                    filaments=self._deficit_filaments(item.printer_id, deficit),
                )
            except Exception as e:
                logger.debug("filament_short notification failed for item %s: %s", item.id, e)
            return True

        # No deficit — clear any stale flag from a previous tick.
        if item.filament_short:
            item.filament_short = False
            await db.commit()
        return False

    async def _deficit_todo_filaments(
        self, db: AsyncSession, item: PrintQueueItem, deficit: list, printer_id: int | None = None
    ) -> list[TodoFilament]:
        """The short slots as structured filaments, coloured from the job's requirements (#3615).

        ``printer_id`` is the printer the deficit was judged on, for a job that
        is not assigned to one yet.

        Each is marked ``short`` and names its tray, what the spool has left and
        what the job needs, so the "To do" list does not read as a filament that
        is missing (#3137).
        """
        by_slot: dict[int, dict] = {}
        try:
            required = await self._get_filament_requirements(db, item)
            if required:
                self._apply_filament_overrides(item, required)
                by_slot = {r["slot_id"]: r for r in required if isinstance(r.get("slot_id"), int)}
        except Exception as e:
            logger.debug("Queue item %s: deficit colours unavailable: %s", item.id, e)
        judged_on = printer_id or item.printer_id
        status = printer_manager.get_status(judged_on) if judged_on and _has_alternatives(by_slot.values()) else None
        loaded = self._build_loaded_filaments(status) if status else []
        layout = TrayLayout.from_state(status) if loaded else None

        def short_requirement(d) -> dict:
            req = by_slot.get(d.slot_id, {})
            # Of several approved colours, the one of the spool that runs short (#3721).
            trays = []
            if layout and d.ams_id is not None and d.tray_id is not None:
                tray_id = layout.tray_from_slot_key(d.ams_id, d.tray_id)
                trays = [t for t in loaded if t["global_tray_id"] == tray_id]
            for c in accepted_colors(req) if trays else ():
                if forced_trays({**req, **c, "alt_colors": None}, trays):
                    return {**req, **c, "alt_colors": None, "type": d.filament_type}
            return {**req, "type": d.filament_type}

        def named_requirement(d) -> dict:
            req = short_requirement(d)
            # The spool in the slot is named as the user named it in the inventory (#4178).
            return {**req, "color_name": d.color_name, "alt_colors": None} if d.color_name else req

        return [
            replace(
                todo_filament_from_requirement(named_requirement(d)),
                short=True,
                short_trays=(ShortTray(d.ams_id, d.tray_id, d.remaining_grams, d.color_name),)
                if d.ams_id is not None and d.tray_id is not None
                else (),
                required_grams=d.required_grams,
            )
            for d in deficit
        ]

    async def _deficit_color_names(
        self, db: AsyncSession, item: PrintQueueItem, deficit: list[FilamentDeficit]
    ) -> dict[int, str]:
        """The colour name of each short 3MF slot of ``item``, to name its spool by (#4033).

        The colour name of the spool in the slot, built-in or Spoolman, as the
        user knows it (#4178). Else as the job's card on the queue page names
        it: the name its override was picked by, else the catalogue's for the
        sliced colour. A slot with none, or with several approved colours
        (#3721), is left out. Wording only, so a failed read costs the names.
        """
        names: dict[int, str] = {d.slot_id: d.color_name for d in deficit if d.color_name}
        short_slots = {d.slot_id for d in deficit} - names.keys()
        try:
            required = await self._get_filament_requirements(db, item) or []
            self._apply_filament_overrides(item, required)
            for req in required:
                if req.get("slot_id") not in short_slots:
                    continue
                if _has_alternatives([req]):
                    # The short spool can have any of the approved colours (#3721).
                    continue
                name = req.get("color_name")
                if not name:
                    # The job and slot decide the filament; its file and overrides
                    # are in the key for a version of it or an edit between passes.
                    key = (*self._unmatched_key(item, 0), req["slot_id"])
                    if key not in self._catalog_name_memo:
                        self._catalog_name_memo[key] = await catalog_color_name(
                            db, req.get("color"), req.get("type"), req.get("tray_info_idx")
                        )
                    name = self._catalog_name_memo[key]
                if name:
                    names[req["slot_id"]] = str(name)
        except Exception as e:
            logger.debug("Queue item %s: colour names unavailable: %s", item.id, e)
        return names

    def _find_color_substitutions(self, required: list[dict], mapping: list, loaded: list[dict]) -> list[dict]:
        """The slots ``mapping`` gives a spool of another colour than they ask for (#3279).

        Compared the way the matcher compares, so the same hex or a similar one
        is a match. Only slots the plate prints, mapped to a tray the printer
        reports, with a colour on both sides: anything else is not a colour the
        job printed in.
        """
        by_tray = {f["global_tray_id"]: f for f in loaded}
        found = []
        for req in required:
            slot_id = req.get("slot_id") or 0
            if slot_id <= 0 or slot_id > len(mapping):
                continue
            tray_id = mapping[slot_id - 1]
            tray = by_tray.get(tray_id) if _is_tray_id(tray_id) else None
            if tray is not None and tray.get("color_known") is False:
                # A spool without a colour set is not a different colour.
                continue
            wanted = self._normalize_color_for_compare(req.get("color"))
            got = self._normalize_color_for_compare(tray.get("color")) if tray else ""
            if not wanted or not got or wanted == got or self._colors_are_similar(wanted, got):
                continue
            if _has_alternatives([req]):
                # A colour the job approves is one it asks for (#3721).
                colors = [self._normalize_color_for_compare(c["color"]) for c in accepted_colors(req)]
                if any(self._colors_are_similar(c, got) or forced_colors_match(c, got) for c in colors):
                    continue
                wanted = self._normalize_color_for_compare(
                    min(accepted_colors(req), key=lambda c: self._distance_to_accepted(tray, c))["color"]
                )
            found.append(
                {
                    "slot_id": slot_id,
                    "type": req.get("type") or "",
                    "wanted": f"#{wanted.upper()}",
                    "got": f"#{got.upper()}",
                    "tray": tray_id,
                }
            )
        return found

    async def _color_substitutions_for(self, db: AsyncSession, item: PrintQueueItem) -> str | None:
        """``item``'s colour substitutions as stored on the row, or None (#3279).

        Read from the mapping the job is about to be sent with, whoever made
        it: the matcher's same-material fallback, a preset match in another
        colour, or a slot picked by hand. The file's colour is the one after
        overrides, so a colour swapped on purpose is not one. None whenever
        there is nothing to compare, and on any failure: a missing note must
        never stop a print.
        """
        try:
            mapping = json.loads(item.ams_mapping) if item.ams_mapping else None
            if not isinstance(mapping, list) or not item.printer_id:
                return None
            status = printer_manager.get_status(item.printer_id)
            if status is None:
                return None
            required = await self._get_filament_requirements(db, item)
            if not required:
                return None
            self._apply_filament_overrides(item, required)
            found = self._find_color_substitutions(required, mapping, self._build_loaded_filaments(status))
        except Exception as e:
            logger.debug("Queue item %s: colour comparison failed: %s", item.id, e)
            return None
        if found:
            logger.info("Queue item %s: sent with another colour than the file asks for: %s", item.id, found)
        return json.dumps(found) if found else None

    async def _unmatched_requirements(
        self, db: AsyncSession, item: PrintQueueItem, printer_id: int, mapping: list | None
    ) -> list[dict]:
        """The requirements ``mapping`` leaves without a tray on ``printer_id`` (#2799).

        ``None`` is a mapping that resolved nothing. Only a printer that reported
        loaded trays makes that a finding — see ``_block_on_unmatched_filament``
        on why an empty list is not one.
        """
        if mapping is None:
            status = printer_manager.get_status(printer_id)
            if status is None or not self._trays_judgeable(status, item):
                return []
            # Every required slot reads unresolved against an empty mapping.
            mapping = []

        required = await self._get_filament_requirements(db, item)
        if required:
            self._apply_filament_overrides(item, required)
        else:
            # An unreadable 3MF still has its forced colours to go by: they are
            # what the mapping was built from (#3280).
            required = _forced_override_requirements(item)
        return _unresolved_required(required, mapping) if required else []

    async def _unmatched_on(self, db: AsyncSession, item: PrintQueueItem, printer_id: int) -> list[str]:
        """What ``item`` would be held for on ``printer_id``, as the queue row names it.

        Asks the matcher and the unmatched-filament hold, but changes nothing.
        Choosing a printer for an "any model" job only checked that each type
        and forced colour was loaded somewhere, which a dual-nozzle printer with
        the spool on the other nozzle, or one spool asked for twice, passes. The
        hold then gave the printer back, and the next pass chose it again.

        Empty when the hold would let the item through, including "Print
        Anyway" and a match that fails: the printer is then chosen as before.
        Not "Print Anyway" for a creator whose filaments are restricted, on a
        printer holding a filament they may not use (#3522): dispatch holds
        that job where it can't map it (``_dispatch_scope_violation``), so the
        printer must not be chosen.
        """
        if item.skip_filament_check:
            scope = await self._creator_filament_scope(db, item.created_by_id)
            if scope.is_unrestricted:
                return []
            status = printer_manager.get_status(printer_id)
            if status is None or not scope.blocked_tray_ids(self._build_loaded_filaments(status)):
                return []
        key = self._unmatched_key(item, printer_id)
        if key in self._unmatched_memo:
            return list(self._unmatched_memo[key])
        try:
            mapping = await self._compute_ams_mapping_for_printer(db, printer_id, item)
            unmatched = await self._unmatched_requirements(db, item, printer_id, mapping)
        except Exception as e:
            logger.warning("Filament match check failed for item %s on printer %s: %s", item.id, printer_id, e)
            return []
        described = [_describe_filament(req, "nozzle_id") for req in unmatched]
        self._unmatched_memo[key] = described
        self._unmatched_todo_memo[key] = [todo_filament_from_requirement(r) for r in unmatched]
        self._unmatched_req_memo[key] = list(unmatched)
        return list(described)

    async def _not_loaded_on(
        self, db: AsyncSession, item: PrintQueueItem, candidate: _ModelCandidate, printer_id: int
    ) -> bool:
        """Whether ``item`` on ``printer_id`` would wait for filament to be loaded into a hotend (#4051).

        Lets the matcher prefer a P3C where it is loaded already. False for a
        printer without an AMS 3P, and when the mapping cannot be worked out.
        """
        status = printer_manager.get_status(printer_id)
        if status is None or not any(kind == AmsType.ZMULTI_B for _, kind in TrayLayout.from_state(status).rack_units):
            return False
        try:
            self._resolve_variant(item, candidate)
            mapping = await self._compute_ams_mapping_for_printer(db, printer_id, item)
        except Exception as e:
            logger.debug("Hotend load check failed for item %s on printer %s: %s", item.id, printer_id, e)
            return False
        if not isinstance(mapping, list):
            return False
        used = {t for t in mapping if isinstance(t, int) and not isinstance(t, bool) and t >= 0}
        return bool(used) and bool(_unloaded_rack_trays(status, used))

    @staticmethod
    def _unmatched_key(item: PrintQueueItem, printer_id: int) -> tuple:
        """The memo key of ``_unmatched_on`` (shared with the structured memo, #3615)."""
        return (
            item.id,
            item.archive_id,
            item.library_file_id,
            item.plate_id,
            item.filament_overrides,
            _external_only(item),
            printer_id,
        )

    async def _unmatched_filament(self, db: AsyncSession, item: PrintQueueItem) -> list[dict]:
        """Read-only: the requirements ``item``'s mapping leaves without a tray (#2799).

        [] when there is nothing to say: nothing unmatched, "Print Anyway", no
        printer, or a mapping that cannot be read.
        """
        if item.skip_filament_check or not item.printer_id:
            return []

        mapping: list | None = None
        if item.ams_mapping:
            try:
                mapping = json.loads(item.ams_mapping)
            except (json.JSONDecodeError, TypeError):
                return []
            if not isinstance(mapping, list):
                return []

        return await self._unmatched_requirements(db, item, item.printer_id, mapping)

    async def _block_on_unmatched_filament(
        self,
        db: AsyncSession,
        item: PrintQueueItem,
        release_assignment: bool = False,
        previous_reason: str | None = None,
    ) -> bool:
        """Promote to manual_start when a slot the plate prints has no tray (#2799).

        The matcher leaves a requirement it cannot satisfy at ``-1`` and dispatch
        goes ahead, letting the printer choose — which is how a job prints in the
        wrong material without anyone being asked. Holding is the same answer the
        deficit gate already gives for "the spool is too light", so it reuses the
        same promote-and-notify machinery.

        Keyed off unresolved slots in the *computed* mapping intersected with the
        plate's own requirement list. Intersecting is what makes ``-1`` safe to
        read: on its own it also pads slots this plate does not print, so the
        array alone would hold perfectly good jobs. Reading the mapping rather
        than the printer's loaded filament types also inherits the matcher's
        per-nozzle restriction for free — a dual-nozzle printer carrying the
        filament on the other nozzle's AMS has it "loaded" but unusable, and a
        type-only scan would wave that through.

        A mapping that resolved *nothing* is the same finding arriving as an
        absence. ``_ensure_ams_mapping`` clears a rejected mapping its recompute
        could not replace, and dispatch then goes out as ``use_ams`` with no
        table at all — several megabytes uploaded for an 0700_8012 rejection.
        That is held too, but only once live status positively reports loaded
        trays: #2589's mapping is bogus precisely because the AMS was not known
        yet, and its empty loaded list is that ignorance rather than a miss.

        ``release_assignment`` is for the model-based path, which commits its
        printer choice before the gates run. Holding an "any P2S" job would
        otherwise pin it to the one P2S that could not run it.

        ``previous_reason`` is the reason the item carried before this pass touched
        it (the model path clears it on assignment); the out-of-stock event fires
        only when it did not already name the shortage (#3590).

        Returns True when this dispatch attempt was blocked.
        """
        unmatched = await self._unmatched_filament(db, item)
        if not unmatched:
            # No cleanup needed here: once start is pressed the item is no
            # longer staged, and whichever exit runs next overwrites the reason
            # (`hold_item` on the fixed-printer branch, the assignment on the
            # model-based one), as does dispatch.
            return False

        # A forced colour the inventory has none left of says so (#3590).
        out_of_stock: list[str] = []
        parts: list[str] = []
        # The same filaments, structured, with the same mark (#3615).
        todo: list[TodoFilament] = []
        for r in unmatched:
            text = _describe_filament(r, "nozzle_id")
            no_stock = False
            if await self._forced_and_out_of_stock(db, r):
                out_of_stock.append(text)
                text = f"{text}{_NO_STOCK_SUFFIX}"
                no_stock = True
            parts.append(text)
            todo.append(replace(todo_filament_from_requirement(r), no_stock=no_stock))
        wanted = ", ".join(parts)
        held_by = item.printer_id  # set: _unmatched_filament returns [] without one
        # Structured next to the text; a released model job is no printer's (#3615).
        self._record_hold(
            item.id,
            None if release_assignment else held_by,
            item.target_model,
            todo,
        )
        if previous_reason is None:
            previous_reason = item.waiting_reason
        item.manual_start = True
        # Human-readable: this renders on the queue row.
        # It names the printer to load the filament on, unless the job goes back
        # to the pool below and no printer holds it any more (#3590).
        printer = await self._get_printer(db, held_by) if held_by is not None else None
        name = None if release_assignment or printer is None else printer.name
        item.waiting_reason = _unmatched_hold_reason(name if isinstance(name, str) else "", wanted)
        if release_assignment:
            # "Any P2S" means any, so the job returns to the pool rather than
            # waiting on the printer that could not take it. The mapping goes
            # with the assignment: its tray IDs were resolved against the
            # printer being released and mean nothing on the next one (#2799),
            # and keeping them would hold the job again even on a printer that
            # has the filament, since an unresolved slot is deliberately not a
            # conflict worth recomputing over.
            item.printer_id = None
            drop_printer_resolved(item)
        await db.commit()
        await self._note_hold_state(db, item)

        logger.info(
            "Queue item %s blocked — printer %s has nothing loaded for %s; promoted to manual_start",
            item.id,
            held_by,
            wanted,
        )
        # Copies staged for the same filament on the same printer (or, released,
        # for the same models) are told once (#3967).
        await self._tell_waiting(
            db,
            item,
            item.waiting_reason or "",
            target_model=(printer.model if printer else "") or "",
            # Released to the pool: no printer holds it any more.
            printer_id=None if release_assignment else held_by,
            text=f"needs {wanted}",
            filaments=_override_filaments(unmatched),
        )
        if out_of_stock and _NO_STOCK_SUFFIX not in (previous_reason or ""):
            await self._tell_out_of_stock(
                db,
                item,
                item.waiting_reason or "",
                filament=", ".join(out_of_stock),
                target_model=(printer.model if printer else "") or "",
                printer_id=None if release_assignment else held_by,
                out_of_stock=out_of_stock,
            )
        return True

    @staticmethod
    async def _queue_owner_id(db: AsyncSession, item: PrintQueueItem) -> int | None:
        """The queue item's owner as the row has it now.

        item.created_by_id was read before preheat and upload, which can take
        minutes; deleting the user clears the row, not this session's copy.
        """
        return await db.scalar(select(PrintQueueItem.created_by_id).where(PrintQueueItem.id == item.id))

    async def _propagate_owner_to_printer_manager(self, db: AsyncSession, item: PrintQueueItem) -> None:
        """Hand the queue item's owner to printer_manager so the
        print-complete callback can credit the user in PrintLogEntry (#1670).

        No-ops when the item has no `created_by_id` or the referenced user
        row is missing (e.g. user deleted between queue-add and dispatch —
        in that case the print log row falls back to the existing un-credited
        behaviour rather than crashing the dispatch).
        """
        from backend.app.models.user import User

        # Read from the row, not item.created_by_id or db.get: both can still
        # hold a user deleted during the upload, after delete_user forgot them
        # (on SQLite the id may be someone new's by the time the print ends).
        # Joined with the printer too: one deleted during the upload was
        # forgotten as well, and this would write the owner back under its id.
        owner = (
            await db.execute(
                select(User.id, User.username)
                .join(PrintQueueItem, PrintQueueItem.created_by_id == User.id)
                .join(Printer, Printer.id == PrintQueueItem.printer_id)
                .where(PrintQueueItem.id == item.id)
            )
        ).first()
        if owner:
            printer_manager.set_current_print_user(item.printer_id, owner.id, owner.username, queue_item_id=item.id)
            if item.printer_id is not None:
                self._unconfirmed_print_user[item.id] = item.printer_id

    async def _fail_dispatch(self, db: AsyncSession, item: PrintQueueItem, message: str) -> bool:
        """Mark a dispatching item failed, unless the user cancelled it meanwhile.

        A cancel lands in another session while the upload runs (the edit route
        even tells users to cancel a job that is being sent). An unconditional
        write here would turn that cancellation into a failure, with a failure
        notification, and block the next job that needs the previous print to
        have succeeded. Returns whether the item was marked failed.
        """
        result = cast(
            CursorResult,
            await db.execute(
                update(PrintQueueItem)
                .where(PrintQueueItem.id == item.id)
                .where(PrintQueueItem.status.in_(("pending", "printing")))
                # Failed before the print started: no slot printed in any colour (#3279).
                .values(
                    status="failed",
                    error_message=message,
                    completed_at=datetime.now(timezone.utc),
                    color_substitutions=None,
                )
                .execution_options(synchronize_session=False)
            ),
        )
        await db.commit()
        if result.rowcount == 0:
            # Cancelled, or deleted, meanwhile: the row is not refreshed, it may be gone.
            logger.info("Queue item %s: not marked failed (%s), it was cancelled meanwhile", item.id, message)
            return False
        await db.refresh(item)
        from backend.app.services.print_batch import refresh_batches_after

        await refresh_batches_after([item.id])
        return True

    @staticmethod
    async def _defer_until_printer_idle(db: AsyncSession, item: PrintQueueItem) -> None:
        """Put a job whose printer turned busy before the start back in the queue.

        Only if it is still printing: a stop that landed meanwhile stands.
        """
        await db.execute(
            update(PrintQueueItem)
            .where(PrintQueueItem.id == item.id)
            .where(PrintQueueItem.status == "printing")
            .values(status="pending", started_at=None, color_substitutions=None)
            .execution_options(synchronize_session=False)
        )
        await db.commit()

    @staticmethod
    async def _close_cancelled_dispatch_toast(item: PrintQueueItem, toast_uid: int | None) -> None:
        """Close the dispatch toast of an item the user cancelled while it was sent."""
        try:
            await ws_manager.send_queue_item_failed(
                user_id=toast_uid,
                queue_item_id=item.id,
                printer_id=item.printer_id,
                reason="cancelled_mid_dispatch",
            )
        except Exception:
            pass  # toast is best-effort

    async def _start_print(self, db: AsyncSession, item: PrintQueueItem):
        """Upload file and start print for a queue item.

        Supports two sources:
        - archive_id: Print from an existing archive
        - library_file_id: Print from a library file (file manager)
        """
        logger.info("Starting queue item %s", item.id)

        # Also covers a reservation left active by a process interruption
        # during an earlier attempt. `_dispatch_one` releases this marker on
        # every exit unless start_print() confirms that the command was sent.
        self._unconfirmed_budget_reservations.add(item.id)
        try:
            from backend.app.models.user import User

            queue_user = await db.get(User, item.created_by_id) if item.created_by_id is not None else None
            # Recompute at the final authorization boundary as well as enqueue
            # time. This covers rows created before the server-side estimate
            # migration and prevents any alternate write path from weakening
            # the budget reservation.
            archive = await db.get(PrintArchive, item.archive_id) if item.archive_id is not None else None
            library_file = await db.get(LibraryFile, item.library_file_id) if item.library_file_id is not None else None
            # Only with billing on: nothing reads it otherwise, and pricing it
            # can mean asking Spoolman (#3580).
            item.estimated_cost = (
                await estimate_queue_source_cost(
                    db,
                    archive=archive,
                    library_file=library_file,
                    plate_id=item.plate_id,
                    ams_mapping=item.ams_mapping,
                    printer_id=item.printer_id,
                )
                if await is_billing_enabled(db)
                else None
            )
            await validate_print_budget(
                db,
                cost_center_id=item.cost_center_id,
                estimated_cost=item.estimated_cost,
                current_user=queue_user,
                exclude_queue_item_id=item.id,
                exclude_reservation_source_type="print_queue",
                exclude_reservation_source_id=item.id,
            )
            budget_reservation = await create_budget_reservation(
                db,
                cost_center_id=item.cost_center_id,
                estimated_cost=item.estimated_cost,
                current_user=queue_user,
                source_type="print_queue",
                source_id=item.id,
                print_archive_id=item.archive_id,
                exclude_queue_item_id=item.id,
            )
            await db.commit()
        except HTTPException as exc:
            if not await self._fail_dispatch(db, item, str(exc.detail)):
                return
            logger.error("Queue item %s: Budget check failed: %s", item.id, item.error_message)
            await self._power_off_if_needed(db, item)
            return

        # Get printer first (needed for both paths)
        result = await db.execute(select(Printer).where(Printer.id == item.printer_id))
        printer = result.scalar_one_or_none()
        if not printer:
            if not await self._fail_dispatch(db, item, "Printer not found"):
                return
            logger.error("Queue item %s: Printer %s not found", item.id, item.printer_id)
            await self._power_off_if_needed(db, item)
            return

        # Check printer is connected
        if not printer_manager.is_connected(item.printer_id):
            if not await self._fail_dispatch(db, item, "Printer not connected"):
                return
            logger.error("Queue item %s: Printer %s not connected", item.id, item.printer_id)
            await self._power_off_if_needed(db, item)
            return

        # Cancel-while-dispatching race (#1853): the scheduler's snapshot of
        # `items` was taken at the top of check_queue, but the user can /cancel
        # any pending row in the gap before we reach this point. Re-read the
        # row and bail out cleanly instead of starting an FTP upload for a row
        # that's already cancelled. The atomic CAS at the pending→printing
        # transition (below, before start_print) is the load-bearing guard;
        # this is the early-exit optimisation that avoids wasted FTP I/O.
        await db.refresh(item)
        if item.status != "pending":
            logger.info(
                "Queue item %s no longer pending (status=%s) — aborting dispatch",
                item.id,
                item.status,
            )
            return

        # Busy-printer guard (#2598). check_queue gates dispatch on
        # _is_printer_idle(), but that treats FINISH as idle and a printer can
        # keep reporting FINISH for tens of seconds *after* it accepted a
        # project_file (see the watchdog's phase-B note). A watchdog revert
        # (#2555) also releases the dispatch hold, so a re-selected item can
        # reach here while its printer has actually started printing. Uploading
        # and dispatching then collides with the live job — the firmware answers
        # 0500_4004 and, on an A1 mini, cancels the running print. Re-check the
        # live state right before the expensive FTP upload: if the printer is
        # busy, leave the item pending and let a later tick dispatch it once the
        # printer is genuinely idle. No wasted upload, no collision.
        pre_dispatch_state = getattr(printer_manager.get_status(item.printer_id), "state", None)
        if pre_dispatch_state in _ACTIVE_PRINT_STATES:
            logger.info(
                "Queue item %s: printer %s is busy (state=%s) — deferring dispatch, "
                "leaving item pending for a later tick (#2598)",
                item.id,
                item.printer_id,
                pre_dispatch_state,
            )
            return

        # Plate changer guard (#3575). The queue pass already keeps an empty
        # plate changer out, but its count is read once per pass and the upload
        # below is slow: read it again before committing to the dispatch. Leaves
        # the item pending, like the guard above.
        if item.printer_id in self._plate_changer_ids and await self._plate_changer_blocks_dispatch(
            db, item.printer_id
        ):
            logger.info(
                "Queue item %s: printer %s has no plate left in its plate changer — "
                "deferring dispatch, leaving item pending (#3575)",
                item.id,
                item.printer_id,
            )
            if item.target_model:
                await self._release_model_assignment(db, item, item.printer_id)
            return

        # Determine source: archive or library file
        archive = None
        library_file = None
        file_path = None
        filename = None
        cleanup_disk_paths: list[Path] = []
        # Set when a dispatch consumes its library file, so the photos can be
        # carried over after the commit that removes the row (#3077).
        consumed_library_file_id: int | None = None
        consumed_photos: list[str] = []

        if item.archive_id:
            # Print from archive
            result = await db.execute(select(PrintArchive).where(PrintArchive.id == item.archive_id))
            archive = result.scalar_one_or_none()
            if archive is not None and archive.deleted_at is not None:
                # Merged into another archive since it was queued (archive
                # redesign P2): print that one, whose file it now holds.
                from backend.app.services.archive_merge import resolve_alias

                if (into := await resolve_alias(db, archive.id)) is not None:
                    archive = await db.get(PrintArchive, into)
                    if archive is not None:
                        item.archive_id = archive.id
            if not archive:
                if not await self._fail_dispatch(db, item, "Archive not found"):
                    return
                logger.error("Queue item %s: Archive %s not found", item.id, item.archive_id)
                await self._power_off_if_needed(db, item)
                return

            # Persist the queue item's selected plate onto the archive so Print
            # History can show the actual plate after cancel/fail/complete (#2603).
            # The archive shows its latest run's plate; each run keeps its own
            # on its print log entry.
            if item.plate_id is not None:
                archive.plate_id = item.plate_id

            # Ask-for-outcome opt-in rides from the queue item to the archive
            # the same way (#1898); never cleared here so a reprint of an
            # archive that already asked keeps asking.
            if item.confirm_outcome:
                archive.confirm_requested = True
            archive.clears_plate = item.clears_plate  # the job's own plate clearing rides along (#3576)
            archive.external_spool_only = item.external_spool_only  # likewise (#4128)

            file_path = settings.base_dir / archive.file_path
            filename = archive.filename

        elif item.library_file_id:
            # Print from library file (file manager)
            result = await db.execute(LibraryFile.active().where(LibraryFile.id == item.library_file_id))
            library_file = result.scalar_one_or_none()
            if not library_file:
                # "Not found" covers two different situations and only one of
                # them is recoverable, so say which. A trashed file is still
                # there and restoring it makes a re-queued job work; a file that
                # is really gone needs a different one. Neither is knowable from
                # the queue, which is the whole complaint about this message.
                trashed = (
                    await db.execute(select(LibraryFile.filename).where(LibraryFile.id == item.library_file_id))
                ).scalar_one_or_none()
                if not await self._fail_dispatch(
                    db,
                    item,
                    (
                        f"'{trashed}' is in the library trash — restore it and queue the print again"
                        if trashed
                        else "Library file not found — it was deleted after this job was queued"
                    ),
                ):
                    return
                logger.error(
                    "Queue item %s: library file %s is %s",
                    item.id,
                    item.library_file_id,
                    "in the trash" if trashed else "gone",
                )
                await self._power_off_if_needed(db, item)
                return
            # Library files store absolute paths
            lib_path = Path(library_file.file_path)
            file_path = lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path
            filename = library_file.filename

            # Create archive from library file so usage tracking has access to the 3MF
            queue_item_id = item.id
            # Held separately: a cleanup dispatch clears item.library_file_id
            # below, and the log line at the end of this block reported that
            # cleared field -- so every consumed print logged "from library
            # file None", which is the one case worth being able to trace.
            source_library_file_id = item.library_file_id
            reused_archive = False
            try:
                from backend.app.services.archive import ArchiveService

                # The file printed before: this run joins its archive rather
                # than archiving the same file a second time.
                archive = await self._claim_reusable_archive(db, item, file_path)
                if archive is not None:
                    reused_archive = True
                    if archive.library_file_id is None:
                        archive.library_file_id = item.library_file_id
                    # This run's, as a new archive would have them: the
                    # archive shows its latest run's plate, and a print
                    # without a queue item falls back to the archive's plate
                    # and cost centre. Not while another print of it runs: they
                    # are that print's (this one's run has its own, from the
                    # dispatch), and the archive takes the latest run's plate
                    # once none prints (print_log.mirror_latest_run).
                    if not await self._printing_elsewhere(db, archive.id):
                        if item.plate_id is not None:
                            archive.plate_id = item.plate_id
                        archive.cost_center_id = item.cost_center_id
                    if (slicer_pick := slicer_ams_pick.unpack(item.slicer_ams_mapping)) is not None:
                        archive.extra_data = {
                            **(archive.extra_data or {}),
                            "slicer_ams_mapping": {"mapping": slicer_pick[0], "printer_id": slicer_pick[1]},
                        }
                else:
                    # A virtual printer's upload: its name setting, and the
                    # slicer's AMS pick kept for reprints (#2700). Passed only
                    # when set, as for every other file nothing changes.
                    vp_extras: dict = {}
                    if await self._vp_prefers_filename(db, library_file):
                        vp_extras["prefer_filename_for_name"] = True
                    if (slicer_pick := slicer_ams_pick.unpack(item.slicer_ams_mapping)) is not None:
                        # The printer the slicer resolved it on, not the
                        # job's: the job may have been moved since.
                        vp_extras["slicer_ams_mapping"], vp_extras["slicer_ams_mapping_printer_id"] = slicer_pick
                    archive_service = ArchiveService(db)
                    archive = await archive_service.archive_print(
                        printer_id=item.printer_id,
                        source_file=file_path,
                        original_filename=filename,
                        created_by_id=item.created_by_id,
                        project_id=item.project_id,
                        cost_center_id=item.cost_center_id,
                        library_file_id=item.library_file_id,  # per-file project progress (#1897)
                        plate_id=item.plate_id,  # selected plate → Print History (#2603)
                        **vp_extras,
                    )
                if archive:
                    self._hold_archive(item.id, archive.id)
                    item.archive_id = archive.id
                    if item.confirm_outcome:
                        archive.confirm_requested = True  # ask-for-outcome opt-in (#1898)
                    archive.clears_plate = item.clears_plate  # the job's own plate clearing rides along (#3576)
                    archive.external_spool_only = item.external_spool_only  # likewise (#4128)
                    if budget_reservation is not None:
                        budget_reservation.print_archive_id = archive.id
                    if item.cleanup_library_after_dispatch and not library_file.is_external:
                        consumed_library_file_id = library_file.id
                        item.library_file_id = None
                        cleanup_disk_paths.append(file_path)
                        if library_file.thumbnail_path:
                            thumb_path = Path(library_file.thumbnail_path)
                            if not thumb_path.is_absolute():
                                thumb_path = settings.base_dir / library_file.thumbnail_path
                            cleanup_disk_paths.append(thumb_path)
                        # Before the delete, not after: on PostgreSQL the FK
                        # cascade would already have taken these rows (#2819).
                        await self._repoint_siblings_at_archive(
                            db,
                            consumed_library_file_id=consumed_library_file_id,
                            archive_id=archive.id,
                            dispatched_item_id=item.id,
                        )
                        # Read while the row is still here; the photos move
                        # below, once the delete has actually committed.
                        consumed_photos = list(library_file.photos or [])
                        # The delete clears the link on the earlier archives of
                        # this file (ON DELETE SET NULL; core/sqlite_fk on
                        # SQLite). This one is loaded, so set it here too, or it
                        # keeps the stale id in the session.
                        archive.library_file_id = None
                        await db.delete(library_file)
                        file_path = settings.base_dir / archive.file_path
                        filename = archive.filename
                    # Commit, not flush — flush opens the SQLite write
                    # transaction (item.archive_id update + library_file
                    # delete) and would hold the WAL writer lock through the
                    # FTP upload below, causing "database is locked" cascades
                    # for sensor history + concurrent cancels (#1853).
                    await db.commit()
                    # A new archive: if this dispatch sends nothing, it is
                    # removed again (#4110). A reused one has its own runs.
                    if not reused_archive:
                        self._unsent_new_archives[item.id] = archive.id
                    logger.info(
                        "Queue item %s: %s archive %s from library file %s",
                        item.id,
                        "Reused" if reused_archive else "Created",
                        archive.id,
                        source_library_file_id,
                    )
            except Exception as e:
                logger.warning(
                    "Queue item %s: Failed to create archive from library file: %s",
                    queue_item_id,
                    e,
                    exc_info=True,
                )
                await db.rollback()
                item = await db.get(PrintQueueItem, queue_item_id)
                if item:
                    if not await self._fail_dispatch(db, item, "Failed to create archive from library file"):
                        return
                    await self._power_off_if_needed(db, item)
                return

            if not archive:
                if not await self._fail_dispatch(db, item, "Failed to create archive from library file"):
                    return
                logger.error("Queue item %s: Archive creation from library file returned no archive", item.id)
                await self._power_off_if_needed(db, item)
                return

            # The photos follow the file into the archive that replaces it, for
            # the same reason the siblings do (#3077). After the commit above,
            # never before it: that commit can fail ("database is locked",
            # #1853) and roll the library row back, and photos already moved
            # would leave it naming a directory that no longer exists. The
            # file and thumbnail unlinks are deferred for the same reason.
            if consumed_library_file_id is not None and consumed_photos:
                # Held as a plain int, read here while the session is still
                # healthy, because the handler below may not touch an ORM
                # instance at all. The commit it exists for fails inside the
                # FLUSH, not at COMMIT: SQLite takes the write lock at the
                # first DML statement, so a busy writer surfaces as "database
                # is locked" on the UPDATE (#1853). SQLAlchemy rolls that back
                # internally through safe_reraise before re-raising, which
                # expires every loaded instance and leaves the session in
                # pending-rollback state -- so `archive.id` inside the except
                # would itself raise PendingRollbackError and the rollback
                # below would never be reached.
                archive_id = archive.id
                try:
                    carried_photos = move_library_photos(
                        consumed_library_file_id,
                        consumed_photos,
                        archive_photos_dir(archive),
                    )
                    if carried_photos:
                        archive.photos = list(archive.photos or []) + carried_photos
                        await db.commit()
                except Exception as e:
                    # The archive and the delete are already committed; the
                    # print goes ahead either way. Worst case the pictures sit
                    # unnamed in the archive's own directory.
                    #
                    # Ints only until the rollback has run, per the note above,
                    # which is why this logs queue_item_id and not item.id --
                    # the sibling handler forty lines up does the same.
                    logger.warning(
                        "Queue item %s: failed to carry library photos into archive %s: %s",
                        queue_item_id,
                        archive_id,
                        e,
                    )
                    await db.rollback()
                    # rollback() expires every loaded instance, and in async
                    # SQLAlchemy the next plain attribute read is lazy IO
                    # outside the greenlet -- MissingGreenlet, which would turn
                    # this cosmetic failure into a dispatch crash in exactly the
                    # "database is locked" case the block exists for (#1853).
                    # The nozzle guard, the upload and the start all keep
                    # reading item, archive and printer, so all three go back
                    # into the session before falling through.
                    item = await db.get(PrintQueueItem, queue_item_id)
                    archive = await db.get(PrintArchive, archive_id)
                    printer = await db.get(Printer, item.printer_id) if item else None
                    if not item or not archive or not printer:
                        logger.error(
                            "Queue item %s: item, archive %s or printer gone after the photo rollback",
                            queue_item_id,
                            archive_id,
                        )
                        return

        else:
            # Neither archive nor library file specified
            if not await self._fail_dispatch(db, item, "No source file specified"):
                return
            logger.error("Queue item %s: No archive_id or library_file_id specified", item.id)
            await self._power_off_if_needed(db, item)
            return

        # Check file exists on disk
        if not file_path.exists():
            if not await self._fail_dispatch(db, item, "Source file not found on disk"):
                return
            logger.error("Queue item %s: File not found: %s", item.id, file_path)
            await self._power_off_if_needed(db, item)
            return

        # Nozzle-diameter mismatch guard (#1899). A file sliced for one nozzle
        # size dispatched to a printer with a different nozzle installed is
        # rejected by the firmware with a cryptic HMS ("Failed to get AMS mapping
        # table" 0700_8012, or "nozzle diameter … not consistent" 0500_4038) that
        # gives the user no idea what went wrong. Catch it here, before we spend
        # time preheating and uploading, and fail with an actionable message.
        # Fail-safe by construction: only a POSITIVE mismatch blocks — when the
        # slice carries no nozzle diameter (archive.nozzle_diameter is None) or
        # the printer hasn't reported its nozzles yet, we fall through and let the
        # print proceed exactly as before. On dual-nozzle printers (H2D) a match
        # against EITHER installed nozzle passes, so a 0.6 slice is fine as long
        # as one of the two hotends is a 0.6.
        #
        # On a tool-changer model (H2C) the nozzles parked in the rack count too
        # (#2885): the printer fetches one as part of starting the print, so the
        # set to test against is "reachable", not "currently mounted". This runs
        # well before the rack picker at the bottom of this method, so without
        # the rack in scope here that picker never got the chance to run.
        #
        # A dual-nozzle printer is also checked per side (#3814): the file's
        # plate prints from given extruders, and a 0.4 file printing on the
        # left of an H2D with 0.2 left and 0.4 right passed the either-nozzle
        # check above. Same fail-safe: only sides the file and the printer
        # both state a size for are compared.
        sliced_nozzle = archive.nozzle_diameter if archive else None
        nozzle_status = printer_manager.get_status(printer.id)
        mismatch_msg = None
        if sliced_nozzle:
            installed = _installed_nozzle_diameters(nozzle_status)
            rack = _rack_nozzle_diameters(nozzle_status)
            mismatch_msg = _nozzle_mismatch_message(sliced_nozzle, installed, rack)
        extruder_nozzles = None
        if nozzle_status is not None and reports_two_nozzles(nozzle_status):
            extruder_nozzles = extract_extruder_nozzles_from_3mf(
                file_path, plate_id=_effective_plate_id(item.plate_id, file_path)
            )
            if not mismatch_msg:
                mismatch_msg = _extruder_mismatch_message(nozzle_status, extruder_nozzles)
        # The nozzle's flow too (#4152): a 0.4 High Flow file passed the size
        # check onto a 0.4 Standard nozzle, and the printer then warned that
        # the nozzle does not match the file (HMS 0500-803C). Same fail-safe:
        # compared only where the file and the printer both name a flow.
        if not mismatch_msg and nozzle_status is not None:
            mismatch_msg = _flow_mismatch_message(
                nozzle_status,
                extract_extruder_flows_from_3mf(file_path, plate_id=_effective_plate_id(item.plate_id, file_path)),
                sliced_nozzle,
                extruder_nozzles,
            )
        if mismatch_msg:
            if not await self._fail_dispatch(db, item, mismatch_msg):
                return
            logger.warning("Queue item %s: nozzle mismatch — %s", item.id, mismatch_msg)
            await notification_service.on_queue_job_failed(
                job_name=filename.replace(".gcode.3mf", "").replace(".3mf", ""),
                printer_id=printer.id,
                printer_name=printer.name,
                reason=mismatch_msg,
                db=db,
            )
            try:
                await ws_manager.send_queue_item_failed(
                    user_id=item.created_by_id,
                    queue_item_id=item.id,
                    printer_id=item.printer_id,
                    reason="nozzle_mismatch",
                )
            except Exception:
                pass
            await self._power_off_if_needed(db, item)
            return

        # Preheat / heat-soak (#1468) — fires before upload so the printer's
        # bed (and chamber, if applicable) is at temperature when the firmware
        # starts the actual print routine. Best-effort: any failure logs and
        # falls through to the normal upload+start path rather than turning a
        # configuration issue into a failed queue item.
        # Returns False only when the item was cancelled or deleted while the
        # stage was holding at temperature. Uploading and starting it anyway
        # would print a job the user has already called off, so abandon the
        # dispatch here; `_dispatch_one`'s finally clause unwinds the heaters.
        if not await self._preheat_and_soak(db, item, printer, archive):
            logger.info("Queue item %s: dispatch abandoned — cancelled during preheat", item.id)
            return

        # See `_effective_plate_id` for why this is resolved once here rather
        # than each site below repeating `item.plate_id or 1`.
        effective_plate_id = _effective_plate_id(item.plate_id, file_path)

        # Mixed filament slots (#3901), read now: G-code injection below may swap
        # `file_path` for a copy that is deleted after the upload. Injection only
        # changes G-code, so the mixes are the same in both.
        mixed_slot_count = _mixed_project_slot_count(file_path)

        # G-code injection for auto-print systems (#422)
        injected_path = None
        # #2547: tracked separately from `injected_path`, which is also set when
        # only a START snippet was injected. Only an END snippet changes what the
        # camera sees at print completion.
        end_gcode_injected = False
        if item.gcode_injection:
            try:
                snippets_raw = await self._get_setting(db, "gcode_snippets")
                if snippets_raw:
                    snippets = json.loads(snippets_raw)
                    model_snippets = snippets.get(printer.model, {})
                    start_gc = (model_snippets.get("start_gcode") or "").strip()
                    end_gc = (model_snippets.get("end_gcode") or "").strip()
                    if start_gc or end_gc:
                        from backend.app.utils.threemf_tools import inject_gcode_into_3mf

                        injected_path = inject_gcode_into_3mf(
                            file_path, effective_plate_id, start_gc or None, end_gc or None
                        )
                        if injected_path:
                            file_path = injected_path
                            end_gcode_injected = bool(end_gc)
                            logger.info("Queue item %s: G-code injected for model %s", item.id, printer.model)
                        else:
                            logger.warning(
                                "Queue item %s: G-code injection returned no result, using original", item.id
                            )
            except Exception as e:
                logger.warning("Queue item %s: G-code injection failed, using original: %s", item.id, e)

        # #2547: the finish-photo path can't learn from telemetry that this print
        # ends with user End G-code — which means the plate may be gone by the
        # time FINISH arrives (#1867). Flag it here; `on_print_start` binds it to
        # the print once the printer confirms it running.
        if end_gcode_injected:
            print_dispatch_context.mark_pending(printer.id)

        # Upload to root directory (not /cache/) - the start_print command references
        # files by name only (ftp://{filename}), so they must be in the root
        remote_filename = derive_remote_filename(filename)
        remote_path = f"/{remote_filename}"

        # Get FTP retry settings
        ftp_retry_enabled, ftp_retry_count, ftp_retry_delay, ftp_timeout = await get_ftp_retry_settings()

        logger.info(
            f"Queue item {item.id}: FTP upload starting - printer={printer.name} ({printer.model}), "
            f"ip={printer.ip_address}, file={remote_filename}, local_path={file_path}, "
            f"retry_enabled={ftp_retry_enabled}, retry_count={ftp_retry_count}, timeout={ftp_timeout}"
        )

        # Release the pooled DB connection before the FTP delete/upload (#2572).
        # Every read this method needs (printer, archive/library, preheat) is
        # done, and the library-file branch already committed its archive
        # creation. Without this the transaction opened by the first SELECT above
        # stays "idle in transaction" for the entire upload — multiple seconds
        # for a large 3MF — pinning one pooled connection per in-flight dispatch;
        # a farm dispatching many jobs at once then exhausts the pool. This was
        # correlated to an exact idle-in-transaction session on a 93-printer farm
        # (reporter @Jostxxl). expire_on_commit=False keeps item/printer/archive
        # readable; the status writes below (upload-failure path and the
        # pending->printing CAS) transparently open a fresh transaction.
        # The owner is read here, after preheat, so the commit releases this read too.
        toast_uid = await self._queue_owner_id(db, item)
        await db.commit()

        # Delete existing file if present (avoids 553 error on overwrite)
        try:
            logger.debug("Queue item %s: Deleting existing file %s if present...", item.id, remote_path)
            delete_result = await delete_file_async(
                printer.ip_address,
                printer.access_code,
                remote_path,
                socket_timeout=ftp_timeout,
                printer_model=printer.model,
                # This delete and the upload below are one bounded, user-initiated
                # unit -- at most nine connections -- so neither skips on the
                # handshake cool-off the opportunistic sweeps rely on. In #2898's
                # trace this delete took the TLS failure and armed the cool-off,
                # and the upload's four attempts were then spent against it
                # without a socket being opened.
                respect_handshake_cooloff=False,
            )
            logger.debug("Queue item %s: Delete result: %s", item.id, delete_result)
        except Exception as e:
            logger.debug("Queue item %s: Delete failed (may not exist): %s", item.id, e)

        # Dispatch toast — announce the upload start with the total byte
        # count so the frontend can render an honest progress bar.
        toast_file_name = filename.replace(".gcode.3mf", "").replace(".3mf", "")
        try:
            total_bytes = file_path.stat().st_size
        except OSError:
            total_bytes = 0
        try:
            await ws_manager.send_queue_item_uploading(
                user_id=toast_uid,
                queue_item_id=item.id,
                printer_id=item.printer_id,
                printer_name=printer.name,
                file_name=toast_file_name,
                total_bytes=total_bytes,
            )
        except Exception:
            pass  # toast is best-effort

        progress_bridge = _UploadProgressBridge(toast_uid, item.id)

        # A deadline expiry gets its own message: "check your SD card" is the
        # wrong advice for a link that was simply too slow to finish (#2529).
        upload_error: str | None = None

        # Why the upload failed, straight from the client rather than inferred.
        # Owned here, so a background fetch for another print cannot overwrite
        # it between the failure and the sentence built from it (#2899).
        upload_failure = FtpFailureReport()

        try:
            # The printer's MQTT goes quiet while it receives the file; the
            # stale check must not reconnect it under the print command (#3538).
            with printer_manager.uploading(item.printer_id):
                if ftp_retry_enabled:
                    uploaded = await with_ftp_retry(
                        upload_file_async,
                        printer.ip_address,
                        printer.access_code,
                        file_path,
                        remote_path,
                        socket_timeout=ftp_timeout,
                        printer_model=printer.model,
                        progress_callback=progress_bridge,
                        respect_handshake_cooloff=False,
                        failure=upload_failure,
                        max_retries=ftp_retry_count,
                        retry_delay=ftp_retry_delay,
                        operation_name=f"Upload print to {printer.name}",
                        # The scheduler tries again after its backoff, so a
                        # hung file service gets one attempt a round (#3790).
                        stall_ip=printer.ip_address,
                    )
                else:
                    uploaded = await upload_file_async(
                        printer.ip_address,
                        printer.access_code,
                        file_path,
                        remote_path,
                        socket_timeout=ftp_timeout,
                        printer_model=printer.model,
                        progress_callback=progress_bridge,
                        respect_handshake_cooloff=False,
                        failure=upload_failure,
                    )
        except UploadCancelled as e:
            uploaded = False
            upload_error = (
                "Upload was too slow to finish and was cancelled. The printer's connection could not sustain "
                "the transfer — check its Wi-Fi signal, or move it closer to the access point."
            )
            logger.error("Queue item %s: upload deadline exceeded: %s", item.id, e)
        except Exception as e:
            uploaded = False
            logger.error("Queue item %s: FTP error: %s (type: %s)", item.id, e, type(e).__name__)

        # Clean up injected temp file after upload attempt
        if injected_path and injected_path.exists():
            injected_path.unlink(missing_ok=True)

        # Again after the upload, which can take minutes: an owner deleted
        # meanwhile gets no more toasts, and neither does whoever has their id.
        toast_uid = await self._queue_owner_id(db, item)

        # The printer's copy at this path was replaced (or deleted above): the
        # file browser's previews must not show the old one.
        from backend.app.services.printer_file_cache import printer_file_cache

        printer_file_cache.forget(printer.id, remote_path)

        if not uploaded:
            # This used to be one string for every upload failure, telling
            # everyone to check the SD card. The client knows which of seven
            # things went wrong and logs each one differently; it just had no
            # way to say so here, so the card got named even for a TLS
            # handshake that never reached the printer's filesystem (#2899).
            from backend.app.services.print_storage import reports_no_card

            error_msg = upload_error or describe_upload_failure(
                upload_failure.failure,
                no_card=reports_no_card(printer_manager.get_status(printer.id), printer.model),
            )
            failure = upload_failure.failure
            if failure is not None and failure.kind is FtpFailureKind.STORAGE:
                try:
                    validate_print_filename(remote_filename)
                except InvalidFilenameError as e:
                    # This 553 is the file's name, which no card can hold, not
                    # the printer's storage: it would be refused on every retry
                    # and every printer, so this item fails and the queue goes on.
                    upload_error = f"The printer could not create the file {remote_filename!r}: {e}. Rename the file."
                    error_msg = upload_error
            if upload_error is None and failure is not None and failure.kind in _UPLOAD_REQUEUE_KINDS:
                await self._requeue_after_upload_refused(db, item, printer, error_msg, toast_uid, failure.kind)
                return
            if not await self._fail_dispatch(db, item, error_msg):
                await self._close_cancelled_dispatch_toast(item, toast_uid)
                return
            logger.error(
                f"Queue item {item.id}: FTP upload failed - printer={printer.name}, model={printer.model}, "
                f"ip={printer.ip_address}. Check logs above for storage diagnostics and specific error codes."
            )

            # Send failure notification
            await notification_service.on_queue_job_failed(
                job_name=filename.replace(".gcode.3mf", "").replace(".3mf", ""),
                printer_id=printer.id,
                printer_name=printer.name,
                # The same sentence the queue shows. A push notification saying
                # something different from the UI is its own small bug (#2899).
                reason=error_msg,
                db=db,
            )
            try:
                await ws_manager.send_queue_item_failed(
                    user_id=toast_uid,
                    queue_item_id=item.id,
                    printer_id=item.printer_id,
                    reason="upload_failed",
                )
            except Exception:
                pass
            await self._power_off_if_needed(db, item)
            return

        # The printer took a file, so any run of refused uploads is over: the
        # next refusal starts again at the shortest backoff, and notifies (#3210).
        self._upload_refusals.pop(printer.id, None)
        self._upload_refusal_kind.pop(printer.id, None)
        self._upload_refusal_notified.pop(printer.id, None)

        # Plate changer guard again (#3575): the upload took a while, and the
        # count may have run out meanwhile. Leave the item pending and take the
        # file off the printer again.
        if item.printer_id in self._plate_changer_ids and await self._plate_changer_blocks_dispatch(
            db, item.printer_id
        ):
            logger.info(
                "Queue item %s: printer %s ran out of plates during the upload — "
                "deferring dispatch, leaving item pending (#3575)",
                item.id,
                item.printer_id,
            )
            try:
                await delete_file_async(
                    printer.ip_address,
                    printer.access_code,
                    remote_path,
                    socket_timeout=ftp_timeout,
                    printer_model=printer.model,
                )
            except Exception as cleanup_err:
                logger.debug(
                    "Queue item %s: best-effort cleanup of uploaded file failed: %s",
                    item.id,
                    cleanup_err,
                )
            if item.target_model:
                await self._release_model_assignment(db, item, printer.id)
            try:
                # Closes the upload toast; the frontend shows
                # dispatchToast.failed.plate_changer_empty ("Plate changer
                # empty, the job stays in the queue").
                await ws_manager.send_queue_item_failed(
                    user_id=toast_uid,
                    queue_item_id=item.id,
                    printer_id=printer.id,
                    reason="plate_changer_empty",
                )
            except Exception:
                pass  # toast is best-effort
            return

        # Parse AMS mapping if stored
        ams_mapping = None
        if item.ams_mapping:
            try:
                ams_mapping = json.loads(item.ams_mapping)
            except json.JSONDecodeError:
                logger.warning("Queue item %s: Invalid AMS mapping JSON, ignoring", item.id)

        # Register as expected print so we don't create a duplicate archive
        # Only applicable for archive-based prints
        if archive:
            from backend.app.main import register_expected_print

            register_expected_print(
                item.printer_id,
                remote_filename,
                archive.id,
                ams_mapping=ams_mapping,
                # Read after the upload (toast_uid): a user deleted meanwhile gets
                # no print-start email, and neither does whoever has their id.
                created_by_id=toast_uid,
                cost_center_id=item.cost_center_id,
                # The plate actually dispatched, not the queue item's raw
                # column: on None, `register_expected_print` stores nothing,
                # and `extract_filament_usage_from_3mf` then books every
                # filament in the file rather than the one plate that printed.
                plate_id=effective_plate_id,
            )
            # Registration happens before the print command by necessity (the
            # printer can report the print before the send returns), so record
            # what to undo if we never get as far as sending. `_dispatch_one`
            # rolls back anything still pending here on every exit — exception,
            # early return, or cancel winning the CAS below.
            self._unconfirmed_expected_print[item.id] = (item.printer_id, remote_filename, archive.id)

        # Propagate the queue item's owner into printer_manager so the
        # print-complete callback can credit the user in the PrintLogEntry
        # (#1670). `created_by_id` is set either at queue-add time (UI-added
        # items) or when the user clicks the manual-start button.
        await self._propagate_owner_to_printer_manager(db, item)

        # IMPORTANT: Set status to "printing" BEFORE sending the print command.
        # This prevents phantom reprints if the backend crashes/restarts after the
        # print command is sent but before the status update is committed.
        # If we crash after this commit but before start_print(), the item will be
        # in "printing" status without actually printing - but that's safer than
        # accidentally reprinting the same file hours later.
        #
        # Atomic CAS (#1853): a user pressing /cancel mid-dispatch (between the
        # initial pending read at the top of check_queue and this point) flips
        # the row to "cancelled" in a separate session. Without the WHERE
        # status='pending' clause, the unconditional update here would silently
        # overwrite that cancellation and we'd ship the MQTT start_print below
        # — printer obeys, user sees "I pressed cancel and the print started".
        # rowcount==0 means the user won the race; bail out, best-effort delete
        # the file we just uploaded, do NOT send start_print.
        now_utc = datetime.now(timezone.utc)
        billing_run_id = str(uuid.uuid4())
        # Written with the move to printing, so a retried send replaces the
        # last answer and a cancelled one leaves the row alone (#3279).
        color_substitutions = await self._color_substitutions_for(db, item)
        cas = await db.execute(
            update(PrintQueueItem)
            .where(PrintQueueItem.id == item.id)
            .where(PrintQueueItem.status == "pending")
            .values(
                status="printing",
                started_at=now_utc,
                billing_run_id=billing_run_id,
                color_substitutions=color_substitutions,
                # Only a job that is sent keeps its preheat's shortfall, and a
                # send without one clears an earlier attempt's (#3839).
                preheat_note=self._preheat_notes.pop(item.id, None),
            )
        )
        await db.commit()
        if cas.rowcount == 0:
            logger.info(
                "Queue item %s no longer pending at print-command time "
                "(cancelled or removed mid-dispatch) — aborting before MQTT send (#1853)",
                item.id,
            )
            try:
                await delete_file_async(
                    printer.ip_address,
                    printer.access_code,
                    remote_path,
                    socket_timeout=ftp_timeout,
                    printer_model=printer.model,
                )
            except Exception as cleanup_err:
                logger.debug(
                    "Queue item %s: best-effort cleanup of uploaded file failed: %s",
                    item.id,
                    cleanup_err,
                )
            try:
                await ws_manager.send_queue_item_failed(
                    user_id=toast_uid,
                    queue_item_id=item.id,
                    printer_id=item.printer_id,
                    reason="cancelled_mid_dispatch",
                )
            except Exception:
                pass
            return
        # Sync the in-memory item so subsequent code that reads item.status /
        # item.started_at sees the values we just persisted.
        item.status = "printing"
        item.started_at = now_utc
        item.billing_run_id = billing_run_id
        if archive is not None:
            archive.billing_run_id = billing_run_id
            # Legacy transaction deletion used an archive-wide skip flag.
            # A newly dispatched run has its own UUID/tombstone, so it must be
            # billable independently of any older deleted run on this archive.
            archive.wallet_charge_skipped = False
            # Persist before MQTT send so completion and restart recovery can
            # always recover the internal billing identity.
            await db.commit()

        for cleanup_path in cleanup_disk_paths:
            try:
                if cleanup_path.exists():
                    cleanup_path.unlink()
            except OSError as cleanup_err:
                logger.warning(
                    "TRANSIENT_LIBRARY_FILE_ORPHAN %s",
                    json.dumps(
                        {
                            "queue_item_id": item.id,
                            "path": str(cleanup_path),
                            "error": str(cleanup_err),
                        },
                        sort_keys=True,
                    ),
                )

        # Clear the awaiting-plate-clear flag now that we're starting a new print
        printer_manager.set_awaiting_plate_clear(item.printer_id, False)

        # #1898: with the opt-in default-good setting, moving on to the next
        # print resolves the previous print's unanswered outcome prompt as
        # "good" — this path also covers the camera-based plate detection,
        # which releases the gate by allowing dispatch rather than by an
        # explicit acknowledgment. Rides on the dispatch transaction.
        if await self._get_bool_setting(db, "confirm_default_good_on_plate_clear", default=False):
            from backend.app.services.print_confirmation import resolve_pending_confirmation_as_good

            await resolve_pending_confirmation_as_good(db, item.printer_id)
        logger.info("Queue item %s: Status set to 'printing', sending print command...", item.id)

        # Capture state before dispatch so the watchdog can detect whether the
        # printer actually transitioned (#967). Also capture subtask_id so the
        # watchdog can recognise "command landed but state hasn't flipped yet"
        # on slow H2D transitions (#1078).
        pre_status = printer_manager.get_status(item.printer_id)
        pre_state = getattr(pre_status, "state", None) if pre_status else None
        pre_subtask_id = getattr(pre_status, "subtask_id", None) if pre_status else None
        pre_gcode_file = getattr(pre_status, "gcode_file", None) if pre_status else None
        # The faults held before the send: the watchdog prefers new ones when it
        # quotes why the printer refused the job (#3886).
        pre_fault_codes = _fault_codes(pre_status)

        # #1721: respect the user's explicit timelapse choice. The #1397
        # force-on at dispatch was removed because it caused per-layer nozzle
        # parking on slicer profiles with Timelapse Type = Smooth. Finish-photo
        # capture is now driven by the stg_cur=22 transition in bambu_mqtt.py
        # ("Filament unloading", toolhead parked, bed not yet dropped) with a
        # FINISH-state fallback — no need to force a video.
        effective_timelapse = bool(item.timelapse)

        # Nozzle-rack fallback (#2800). A job that never passed through the
        # Virtual Printer carries no Bambu Studio nozzle pick, and an H2C then
        # dispatches with no nozzle field at all and chooses for itself — which
        # is how a print levelled on one hotend and then printed on another,
        # millimetres above the plate. Derive the per-slot extruder assignment
        # from the file being dispatched.
        #
        # Done here rather than at queue time because this is the first point
        # that knows both the actual printer and the actual file: an item can
        # be created without a printer (model-based assignment), reassigned
        # afterwards, or have its file swapped for a G-code-injected copy just
        # above. Every queue-creation path — the print dialog, a bulk library
        # add, the webhook, a pipeline run — is covered by the one call.
        # Skipped when the item already carries a Bambu Studio capture: that
        # one wins downstream anyway, so reading the 3MF again would be work
        # thrown away on every dispatch.
        # Rack position resolution (#1784), tried before the #2800 fallback
        # below because it can express what that one cannot: a plate wanting a
        # *different* hotend off the rack per filament group. The position per
        # group is the operator's pick — the 3MF states it nowhere, proven by
        # sending one plate twice with different picks and finding the two
        # files identical bar float noise — so it is resolved here against the
        # rack as it stands right now, after the upload, not at queue time.
        resolved_nozzle_mapping = None
        if not item.nozzle_mapping and file_path is not None and is_nozzle_rack_model(printer.model):
            rack_plan = extract_rack_plan_from_3mf(file_path, plate_id=effective_plate_id)
            if rack_plan is not None:
                try:
                    stored_choice = json.loads(item.nozzle_rack_choice) if item.nozzle_rack_choice else {}
                except (json.JSONDecodeError, TypeError):
                    stored_choice = {}
                    logger.warning(
                        "Queue item %s: unreadable nozzle_rack_choice %r, assigning rack positions instead",
                        item.id,
                        item.nozzle_rack_choice,
                    )
                # JSON object keys are strings; the groups are ints.
                choice: dict[int, int] = {}
                for key, value in (stored_choice or {}).items():
                    try:
                        choice[int(key)] = int(value)
                    except (TypeError, ValueError):
                        continue

                live_rack = getattr(printer_manager.get_status(item.printer_id), "nozzle_rack", None) or []
                resolved_nozzle_mapping, rack_error = resolve_rack_plan_mapping(
                    rack_plan.slot_groups, rack_plan.group_dicts(), choice, live_rack
                )
                if resolved_nozzle_mapping is None and choice:
                    # An explicit pick that no longer holds stops the print. The
                    # operator named a hotend; printing from a different one is
                    # how a plate gets levelled on one nozzle and drawn with
                    # another, millimetres above the bed. Nothing has been sent
                    # to the printer yet, so failing here costs only the upload.
                    # The file is already on the SD card by this point, and a
                    # 3MF left there is a phantom print waiting to be started
                    # from the touchscreen. Same cleanup the start_print
                    # failure path below does, for the same reason.
                    try:
                        await delete_file_async(
                            printer.ip_address,
                            printer.access_code,
                            remote_path,
                            printer_model=printer.model,
                        )
                    except Exception:
                        pass  # Best-effort — don't fail the error handler
                    if not await self._fail_dispatch(
                        db,
                        item,
                        (
                            f"Nozzle rack pick no longer fits the printer: {rack_error}. "
                            "Edit the item to choose another position."
                        ),
                    ):
                        await self._close_cancelled_dispatch_toast(item, toast_uid)
                        return
                    logger.warning(
                        "Queue item %s: refusing to dispatch to %s — %s (chose %s, rack %s)",
                        item.id,
                        printer.name,
                        rack_error,
                        choice,
                        [slot.get("id") for slot in live_rack],
                    )
                    await notification_service.on_queue_job_failed(
                        job_name=filename.replace(".gcode.3mf", "").replace(".3mf", ""),
                        printer_id=printer.id,
                        printer_name=printer.name,
                        reason=item.error_message,
                        db=db,
                    )
                    try:
                        await ws_manager.send_queue_item_failed(
                            user_id=toast_uid,
                            queue_item_id=item.id,
                            printer_id=item.printer_id,
                            reason="nozzle_rack_pick_stale",
                        )
                    except Exception:
                        pass  # Best-effort — don't fail the error handler
                    return
                if resolved_nozzle_mapping is None:
                    # Nothing was picked and nothing could be assigned. Falls
                    # through to the #2800 path, which is what ran before this
                    # existed — strictly not worse than today.
                    logger.info(
                        "Queue item %s: no rack positions assignable (%s); falling back",
                        item.id,
                        rack_error,
                    )
                else:
                    logger.info(
                        "Queue item %s: rack mapping %s (groups %s, chosen %s)",
                        item.id,
                        resolved_nozzle_mapping,
                        rack_plan.slot_groups,
                        choice or "auto",
                    )

        nozzle_slot_extruders = None
        if (
            not item.nozzle_mapping
            and resolved_nozzle_mapping is None
            and file_path is not None
            and is_nozzle_rack_model(printer.model)
        ):
            slot_extruders = extract_slot_extruders_from_3mf(file_path, plate_id=effective_plate_id)
            if slot_extruders:
                nozzle_slot_extruders = json.dumps(slot_extruders)

        # Every filament this plate prints is on the external spool -> the print
        # must go out with use_ams=False. The firmware answers use_ams=true plus
        # a mapping it cannot resolve with 07FF_8012 "Failed to get AMS mapping
        # table", which is what held the reporter's P1S at Heatbed preheating
        # for ten minutes before it gave up (#3087). The MQTT command builder
        # already downgrades a mapping that is *only* external ([254]), but a
        # multi-filament project pads the slots this plate does not print with
        # -1 — BambuStudio's own convention — and down there a -1 is
        # indistinguishable from a slot that never resolved, which must never be
        # sent to the spool holder (#2589). Here the plate's filament list says
        # which is which, so the answer is exact rather than a guess.
        #
        # Deliberately narrow: this fires only when every consumed slot is an
        # explicit 254/255. A consumed slot that did not resolve leaves use_ams
        # alone and the firmware still rejects the print, exactly as today. And
        # only for single-nozzle printers, mirroring the builder's own reconcile
        # — on a dual-nozzle machine use_ams is which extruder to feed, not
        # whether to use the AMS, so it is not ours to rewrite.
        effective_use_ams = item.use_ams
        plate_uses_only_external = False
        if (
            ams_mapping
            and file_path is not None
            # Cheap gate before opening the file: with nothing on the spool
            # holder anywhere in the mapping, no subset of it can be all
            # external, so most dispatches never pay for the parse. The
            # isinstance also keeps a malformed stored mapping (a bare number
            # from a hand-edited row) failing where it always failed, in the
            # command builder, rather than here.
            and isinstance(ams_mapping, list)
            and any(_is_external_tray(t, TrayLayout.from_state(pre_status).rack) for t in ams_mapping)
            and not _might_be_dual_nozzle(printer.model, pre_status)
        ):
            from backend.app.services.filament_requirements import extract_filament_requirements

            # Exact for this plate: the command builder must not turn the AMS
            # back on for a real tray another plate of the file uses, whether
            # the job asked for the AMS or already had it off.
            plate_uses_only_external = _plate_uses_only_external(
                ams_mapping,
                extract_filament_requirements(file_path, plate_id=effective_plate_id),
                TrayLayout.from_state(pre_status).rack,
            )
            if plate_uses_only_external and effective_use_ams:
                effective_use_ams = False
                logger.info(
                    "Queue item %s: every filament plate %s prints is on the external spool "
                    "(mapping %s) — dispatching with use_ams=False (#3087)",
                    item.id,
                    effective_plate_id,
                    ams_mapping,
                )

        # A slot that lost its K-profile selection (a power cycle resets every
        # slot to the default K) would print on the default. The idle check in
        # the status handler normally restores it first, but nothing guarantees
        # it ran before this dispatch (#3219). Unthrottled: once per job.
        # Never allowed to stop the print it is protecting.
        try:
            await kprofile_drift.reapply_lost_kprofiles(item.printer_id, _used_global_tray_ids(item), throttle=False)
        except Exception:
            logger.exception("Queue item %s: K-profile check before dispatch failed", item.id)

        # A file with mixed filament slots gets an entry per project slot, up to 32,
        # -1 for each mix, as Bambu Studio sends it (#3901). No-op for every other file.
        ams_mapping = _pad_ams_mapping_for_mixed_slots(ams_mapping, mixed_slot_count, item.id)

        # Start the print with AMS mapping, plate_id and print options.
        # nozzle_mapping rides through verbatim — JSON string captured from
        # Bambu Studio's project_file on VP intake (#1780); the MQTT layer
        # parses + injects it only for dual-nozzle models so a null on every
        # other model is a transparent pass-through. The rack fallback is
        # resolved down there too, where the live rack position is known.
        # Read for the start watchdog just before the send, as nothing the
        # printer reports in answer can have changed them yet (#3886).
        sent_at = time.monotonic()
        completion_pending = getattr(printer_manager.get_client(printer.id), "_completion_triggered", None) is False
        started = printer_manager.start_print(
            item.printer_id,
            remote_filename,
            plate_id=effective_plate_id,
            ams_mapping=ams_mapping,
            bed_levelling=item.bed_levelling,
            flow_cali=item.flow_cali,
            vibration_cali=item.vibration_cali,
            layer_inspect=item.layer_inspect,
            timelapse=effective_timelapse,
            use_ams=effective_use_ams,
            plate_uses_only_external=plate_uses_only_external,
            nozzle_offset_cali=item.nozzle_offset_cali,
            nozzle_mapping=item.nozzle_mapping
            or (json.dumps(resolved_nozzle_mapping) if resolved_nozzle_mapping else None),
            nozzle_slot_extruders=nozzle_slot_extruders,
        )

        if started:
            # The command is away, so the expectation is now legitimate and must
            # survive. Anything still in this dict when _dispatch_one exits gets
            # rolled back.
            self._unconfirmed_expected_print.pop(item.id, None)
            self._unsent_new_archives.pop(item.id, None)
            self._unconfirmed_budget_reservations.discard(item.id)
            self._unconfirmed_print_user.pop(item.id, None)
            if item.printer_id is not None:
                self._sent_unstarted_print[item.id] = (
                    item.printer_id,
                    remote_filename if archive else None,
                    archive.id if archive else None,
                )
            # Handoff to the print's own gcode: keep whatever preheat set (bed
            # target, chamber target, airduct heating) — the gcode owns
            # heater/flap control from here. Clearing the pin prevents
            # `_dispatch_one`'s finally from unwinding a live print.
            self._preheat_pin.pop(item.printer_id, None)
            self._preheat_pin_bed.pop(item.printer_id, None)
            logger.info("Queue item %s: Print started successfully - %s", item.id, filename)
            # No dispatch-toast event here: the legacy bg-dispatch path kept
            # status='processing' from upload start until the printer acked
            # (or timed out). The frontend derives "Awaiting printer…" purely
            # from upload_progress_pct >= 99.9; an explicit 'dispatched' WS
            # event would push the status chip out of 'PROCESSING' prematurely
            # — which is exactly what the screenshot at #1625-followup
            # complained about.

            # Register the local 3MF in the cover-cache so /cover skips FTP
            # (#1166 follow-up). file_path was resolved earlier from either the
            # archive or the library file row.
            if file_path is not None:
                cache_3mf_download(item.printer_id, remote_filename, file_path)

            # Hold the printer against further dispatches until the watchdog
            # confirms the printer transitioned (or until the hard timeout).
            # Prevents multi-plate batches from triple-dispatching onto the
            # same H2D Pro while it digests the first project_file (#1157).
            self._mark_printer_dispatched(item.printer_id, pre_state, pre_subtask_id)

            # Watchdog: if the printer never transitions out of pre_state AND
            # never advances subtask_id, the MQTT publish was accepted locally but
            # didn't reach the printer (half-broken session — same shape as
            # #887/#936). Revert the queue item so the next dispatch can pick it
            # up instead of leaving it stuck in "printing" (#967). subtask_id
            # check avoids false reverts on slow H2D FINISH→PREPARE transitions
            # that would otherwise cause the item to re-dispatch as a reprint
            # of the just-finished job (#1078).
            if pre_state:
                spawn_background_task(
                    self._watchdog_print_start(
                        item.id,
                        item.printer_id,
                        pre_state,
                        pre_subtask_id,
                        pre_gcode_file,
                        created_by_id=toast_uid,
                        pre_fault_codes=pre_fault_codes,
                        sent_at=sent_at,
                        completion_pending=completion_pending,
                    ),
                    name=f"watchdog-print-start-{item.id}",
                )

            # Get estimated time for notification.
            #
            # This used to fall back to `library_file.print_time_seconds`, a column
            # LibraryFile does not have — the print time it knows about lives in
            # `file_metadata`. So a library print whose archive carried no parseable
            # print time (a plain .gcode, or a 3MF the parser could not read) raised
            # AttributeError right here, *after* the printer had already been sent
            # the job: the started-notification never fired, and the exception
            # unwound the whole queue pass, so every other printer still waiting to
            # be dispatched on that tick silently missed its turn.
            #
            # The queue item caches the print time at creation ("Cached from
            # archive/library"), which is the value this was reaching for.
            # The item's is its plate's; the archive's adds every plate of the
            # file up (#3375).
            estimated_time = None
            if item.print_time_seconds:
                estimated_time = item.print_time_seconds
            elif archive and archive.print_time_seconds:
                estimated_time = archive.print_time_seconds

            # Send job started notification
            await notification_service.on_queue_job_started(
                job_name=filename.replace(".gcode.3mf", "").replace(".3mf", ""),
                printer_id=printer.id,
                printer_name=printer.name,
                db=db,
                estimated_time=estimated_time,
            )

            # MQTT relay - publish queue job started
            try:
                await mqtt_relay.on_queue_job_started(
                    job_id=item.id,
                    filename=filename,
                    printer_id=printer.id,
                    printer_name=printer.name,
                    printer_serial=printer.serial_number,
                )
            except Exception:
                pass  # Don't fail if MQTT fails
        else:
            # Clean up uploaded file from SD card to prevent phantom prints
            try:
                await delete_file_async(
                    printer.ip_address,
                    printer.access_code,
                    remote_path,
                    printer_model=printer.model,
                )
            except Exception:
                pass  # Best-effort — don't fail the error handler

            # Busy-refusal is a deferral, not a failure (#2598). The printer's
            # state can flip from idle to active in the window between the
            # pre-dispatch check above and this publish (the FTP upload takes
            # seconds); start_print() then refuses to send project_file to the
            # now-busy printer and returns False. Failing the item here would be
            # wrong — the printer is fine, it is simply busy — so revert to
            # pending and let a later tick dispatch it once the printer is idle,
            # exactly like the pre-dispatch guard. Only a start_print() False on
            # an idle/unknown printer is a genuine command failure.
            post_dispatch_state = getattr(printer_manager.get_status(item.printer_id), "state", None)
            if post_dispatch_state in _ACTIVE_PRINT_STATES:
                logger.info(
                    "Queue item %s: printer %s became busy (state=%s) before the start "
                    "command was sent — deferring, reverting item to pending (#2598)",
                    item.id,
                    item.printer_id,
                    post_dispatch_state,
                )
                await self._defer_until_printer_idle(db, item)
                return

            # Print command failed - revert status
            if not await self._fail_dispatch(db, item, "Failed to send print command to printer"):
                await self._close_cancelled_dispatch_toast(item, toast_uid)
                return
            logger.error(
                f"Queue item {item.id}: Failed to start print on {printer.name} ({printer.model}) - "
                f"printer_manager.start_print() returned False. "
                f"This may indicate: printer not connected, MQTT error, unsupported model configuration, or firmware issue. "
                f"Check printer status and backend logs for details."
            )

            # Send failure notification
            await notification_service.on_queue_job_failed(
                job_name=filename.replace(".gcode.3mf", "").replace(".3mf", ""),
                printer_id=printer.id,
                printer_name=printer.name,
                reason="Failed to send print command to printer - check printer connection and status",
                db=db,
            )
            try:
                await ws_manager.send_queue_item_failed(
                    user_id=toast_uid,
                    queue_item_id=item.id,
                    printer_id=item.printer_id,
                    reason="start_command_failed",
                )
            except Exception:
                pass

            await self._power_off_if_needed(db, item)

    @staticmethod
    async def _watchdog_print_start(
        queue_item_id: int,
        printer_id: int,
        pre_state: str,
        pre_subtask_id: str | None = None,
        pre_gcode_file: str | None = None,
        timeout: float = 90.0,
        phase_b_timeout: float = 180.0,
        poll_interval: float = 3.0,
        created_by_id: int | None = None,
        pre_fault_codes: frozenset[str] = frozenset(),
        sent_at: float | None = None,
        completion_pending: bool | None = None,
    ) -> None:
        """Revert a queue item if the printer never acknowledges the start command.

        Bambuddy optimistically marks the queue item as "printing" right after the
        MQTT project_file publish succeeds locally. The watchdog runs in two phases:

        Phase A (up to ``timeout``): wait for either an active-state transition
        or a ``subtask_id`` advance past ``pre_subtask_id``. State alone is the
        primary signal; subtask_id advance handles the H2D case where state can
        sit at FINISH for ~50 s after the printer accepted ``project_file``
        before flipping to PREPARE (#1078). If neither happens, the MQTT publish
        was lost on a half-broken session (#887/#936) — revert and force
        reconnect (the #967 recovery path).

        Phase B (up to ``phase_b_timeout``, only if Phase A exited on subtask_id
        alone): keep watching for the active-state transition. subtask_id alone
        proves the file landed but not that the printer started — and a printer
        that accepts the command but stays at IDLE/FINISH indefinitely (e.g.
        cloud+LAN re-auth dance after a power cycle on old firmware, #1678)
        used to leave the queue item stuck in 'printing' forever because the
        old watchdog returned success as soon as subtask_id advanced. If Phase
        B times out, revert the queue item so the user can retry without
        restarting Bambuddy. Skip ``force_reconnect`` here: the file landed and
        a forced reconnect mid-parse triggers 0500_4003 (#1150).

        Phase A timeout raised from 45 s → 90 s as belt-and-braces for slow
        transitions that also don't emit an early subtask_id tick.

        Both phases also watch for ``HMS_MQTT_VERIFY_FAILED``. A printer that
        refuses to verify our commands will never start this job or any other,
        so waiting out the full 270 s and re-uploading the 3MF twice more only
        burns an upload slot the rest of the farm is queued behind — that path
        is for a printer that might still come good, which this one cannot
        (#2732). It fails the item on the spot with the actual reason instead.

        Both phases also watch for the printer answering the start with
        ``FAILED``. A printer that refuses the file itself (HMS 0502-4014, "the
        slice file is incomplete") can go PREPARE -> FAILED between two polls,
        so the active state is never seen; the item then waited out the full
        window and went back to pending to be sent again (#3886). It is failed
        at once with the printer's own fault text. A FAILED left over from an
        earlier print does not count: when the printer was already FAILED
        before the send, it must show another state first.

        PREPARE and SLICING are acked (dispatch hold released, toast sent) but
        not taken as the start: an H3C refuses a file a few seconds into
        PREPARE, so the watchdog keeps watching until RUNNING/PAUSE or FAILED.
        A job still preparing when the window closes is left 'printing'
        (heating and calibration can take minutes). The MQTT client's
        ``states_since_start`` shows a PREPARE that fell between two polls, and
        a FAILED after the user stopped the print from Bambuddy during setup
        (a stop sent after this send) is not a refusal (#3886).

        Each PREPARE -> FAILED has one owner. The MQTT client's completion
        (#1111) closes one when its ``_completion_triggered`` is False as the
        print command is sent (``completion_pending``), as after a restart:
        the watchdog then leaves the row to it (auto-off, queue notification)
        and only withdraws the expected print. Otherwise, as after a finished
        print, completion does not fire and the watchdog fails the row.
        """
        last_status = None
        # The printer answered this send with FAILED (#3886). Latched like
        # command_rejected; the status it was seen in carries the fault text.
        start_failed_status = None
        # Whether the printer has been out of FAILED since the send: a FAILED
        # from the previous print sits there until the printer takes the new
        # file, and must not be read as this one failing.
        left_failed = pre_state != "FAILED"
        landed_on_subtask = False
        # Latched, not level-tested: state.hms_errors is rebuilt from scratch on
        # every push carrying an `hms` key, so the fault can come and go between
        # 3-second polls. Seeing it once inside the dispatch window is enough.
        command_rejected = False
        # Latched for the same reason as command_rejected: drying can finish, or
        # be stopped by the user, part-way through the dispatch window. Seeing it
        # once is what matters — it is the state the printer was in when it
        # declined to start (#2758).
        drying_ams_ids: list[int] = []
        # The printer answered the start with a refusal: nothing will start,
        # and the command was not lost, so no reconnect either.
        start_refusal: tuple[str, str | None] | None = None
        # The printer is preparing this job (#3886). Acked and the dispatch hold
        # released as before, but the watchdog keeps going until the print runs
        # or fails: a refusal during setup comes a few seconds into PREPARE.
        preparing = False

        async def _ack() -> None:
            # Not the start yet: the expected print and print user stay
            # registered as this send's (_sent_unstarted_print), so a refusal
            # that follows can still withdraw them.
            nonlocal preparing
            if preparing:
                return
            preparing = True
            scheduler._release_dispatch_hold(printer_id)
            try:
                await ws_manager.send_queue_item_acked(
                    user_id=created_by_id,
                    queue_item_id=queue_item_id,
                    printer_id=printer_id,
                )
            except Exception:
                pass

        def _states_since_send() -> list[str]:
            # Every state the printer reported since the send, from the MQTT
            # client: a PREPARE that fell between two polls still counts.
            seen = getattr(printer_manager.get_client(printer_id), "states_since_start", None)
            return list(seen) if isinstance(seen, list) else []

        async def _done_watching() -> None:
            # The job is the printer's now (it runs, or setup outlasted the
            # window): nothing left for a refusal to withdraw.
            await _ack()
            scheduler._sent_unstarted_print.pop(queue_item_id, None)

        # A stop from Bambuddy sent since the print command is about this job;
        # an older one is not. Without the send time, now: the send is just
        # before this watchdog starts.
        if sent_at is None:
            sent_at = time.monotonic()
        # Read when the FAILED is first seen: a Stop pressed after the refusal
        # (the HMS dialog offers one for 0502-4014) must not turn it into a
        # cancel, which would leave the job 'printing'.
        stopped_by_user = False

        def _cancelled_by_user() -> bool:
            # Stopping a print from Bambuddy during setup can also end in
            # FAILED. When the stop was sent tells it apart: a timestamp, not
            # the stop mark, which completion discards before it has cancelled
            # the row. The printer's print_error does not: an H3C refusing a
            # file right after a stop reports 0300_400C ("The task was canceled").
            try:
                from backend.app.main import user_stop_sent_at

                stopped_at = user_stop_sent_at(printer_id)
            except Exception:
                return False
            return stopped_at is not None and stopped_at >= sent_at

        # Whether the client's completion will close a PREPARE -> FAILED of this
        # job (#1111): it does while _completion_triggered is False, as after a
        # restart. Read before the send, as a FAILED in answer sets it; without
        # it, now. Not a plain bool (no such client, a test double): the
        # watchdog keeps it, as before.
        if completion_pending is None:
            completion_pending = getattr(printer_manager.get_client(printer_id), "_completion_triggered", None) is False
        # Whether the FAILED came straight from PREPARE/SLICING, read when it is
        # first seen: the printer may leave FAILED while its fault is awaited,
        # before the stop check below reads it.
        failed_from_setup = False

        def _failed_from_setup() -> bool:
            # The state before the FAILED was PREPARE/SLICING, the transition
            # completion fires on (_previous_gcode_state).
            seen = _states_since_send()
            if len(seen) >= 2 and seen[-1] == "FAILED":
                return seen[-2] in _PREPARING_STATES
            return preparing

        async def _started_or_preparing(status) -> str | None:
            """'started' once the print runs, 'preparing' while it sets up, else None."""
            nonlocal left_failed
            if status.state in _PREPARING_STATES:
                await _ack()
                left_failed = True
                return "preparing"
            if status.state in _ACTIVE_PRINT_STATES:
                await _done_watching()
                return "started"
            if status.state == "FAILED":
                seen = _states_since_send()
                if any(s in ("RUNNING", "PAUSE") for s in seen):
                    # It ran and then failed: an ordinary failed print, which
                    # the completion handler closes. Not a refused start.
                    await _done_watching()
                    return "started"
                if any(s != "FAILED" for s in seen):
                    # The printer left FAILED after the send even though no
                    # poll saw it (PREPARE -> FAILED inside one interval).
                    left_failed = True
            return None

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(poll_interval)
            status = printer_manager.get_status(printer_id)
            if not status:
                # Printer disconnected — don't mess with the DB. Drop the
                # in-memory dispatch hold too so a fresh dispatch can retry
                # once the printer comes back; the hard timeout would
                # otherwise hold the printer unnecessarily.
                scheduler._release_dispatch_hold(printer_id)
                return
            last_status = status
            # A print that runs is done with; one that prepares is acked but
            # watched until it runs or fails (#3886). Arbitrary state changes
            # do not count: a printer going FINISH -> IDLE (user dismissed the
            # post-print prompt without accepting our project_file) would
            # otherwise look like "command landed" and leave the queue item
            # stuck in 'printing' forever (#1370).
            progress = await _started_or_preparing(status)
            if progress == "started":
                return
            if progress == "preparing":
                continue
            drying_ams_ids = drying_ams_ids or _drying_ams_ids(status)
            # Checked only after the active-state exit above: a stale HMS left
            # over from an earlier job must never abort a print that is visibly
            # running. An actually-refused command leaves the printer idle, so
            # this ordering costs the detection nothing.
            # A job the printer already took (PREPARE seen) was not rejected:
            # a lingering 0500-0500-0001-0007 must not fail it now.
            if not preparing and _mqtt_commands_rejected(status):
                command_rejected = True
                break
            if status.state != "FAILED":
                left_failed = True
            elif left_failed:
                start_failed_status = status
                stopped_by_user = _cancelled_by_user()
                failed_from_setup = _failed_from_setup()
                break
            refusal = getattr(printer_manager.get_client(printer_id), "last_start_refusal", None)
            if isinstance(refusal, tuple):
                start_refusal = refusal
                break
            if pre_subtask_id is not None and status.subtask_id is not None and status.subtask_id != pre_subtask_id:
                # Phase A exit — printer accepted the file (subtask_id flipped
                # to our submission id). Don't return yet: the printer may
                # have accepted the command but never actually start (e.g.
                # cloud+LAN re-auth dance after a power cycle, #1678). Phase
                # B watches for the active-state transition.
                landed_on_subtask = True
                break

        if landed_on_subtask and not command_rejected:
            phase_b_deadline = time.monotonic() + phase_b_timeout
            while time.monotonic() < phase_b_deadline:
                await asyncio.sleep(poll_interval)
                status = printer_manager.get_status(printer_id)
                if not status:
                    scheduler._release_dispatch_hold(printer_id)
                    return
                last_status = status
                progress = await _started_or_preparing(status)
                if progress == "started":
                    return
                if progress == "preparing":
                    continue
                drying_ams_ids = drying_ams_ids or _drying_ams_ids(status)
                # Same ordering rule as Phase A: a running print wins over a
                # lingering HMS.
                if not preparing and _mqtt_commands_rejected(status):
                    command_rejected = True
                    break
                if status.state != "FAILED":
                    left_failed = True
                elif left_failed:
                    start_failed_status = status
                    stopped_by_user = _cancelled_by_user()
                    failed_from_setup = _failed_from_setup()
                    break

        if preparing and start_failed_status is None and start_refusal is None and not command_rejected:
            # Still setting up when the window closed: heating, levelling and
            # calibration can take minutes. The job was acked; nothing to undo.
            await _done_watching()
            return

        if start_failed_status is not None and completion_pending and failed_from_setup:
            # Completion closes this one (#1111): the row with auto-off and the
            # queue notification, the print user too. Failing the row here as
            # well would leave completion no printing row and send two alerts.
            # The expected print is the watchdog's to withdraw: only a print
            # that starts takes it.
            scheduler._release_dispatch_hold(printer_id)
            scheduler._forget_unstarted_print(queue_item_id, unless_printing=True, keep_print_user=True)
            logger.info(
                "Queue item %s: printer %d failed during setup, left to print completion to close",
                queue_item_id,
                printer_id,
            )
            return

        if start_failed_status is not None and not [
            err for err in _start_failure_faults(start_failed_status) if err.full_code not in pre_fault_codes
        ]:
            # The fault can arrive in a later push than the FAILED state. Give it
            # a few polls, so the job's error names the printer's reason.
            for _ in range(3):
                await asyncio.sleep(poll_interval)
                status = printer_manager.get_status(printer_id)
                if status is None:
                    continue
                if status.state in _ACTIVE_PRINT_STATES:
                    # It moved on to the job after all (the FAILED was the old
                    # one's): it wins, and the job is acked as in the phases above.
                    await _done_watching()
                    return
                if status.state == "FAILED" and _fault_codes(status) - pre_fault_codes:
                    start_failed_status = status
                    break

        if start_failed_status is not None and stopped_by_user:
            # Stopped from Bambuddy during setup, not refused: left to the
            # stop's own handling, as before this watchdog watched PREPARE.
            # The job will not start, so its expected print and print user go.
            # A stop that completion closes (completion pending, FAILED straight
            # from setup) never gets here: the branch above leaves it, and the
            # print user it reads for the log, to completion.
            scheduler._release_dispatch_hold(printer_id)
            scheduler._forget_unstarted_print(queue_item_id, unless_printing=True)
            logger.info(
                "Queue item %s: printer %d was stopped by the user during setup, not a refusal",
                queue_item_id,
                printer_id,
            )
            return

        # No active-state transition. Revert the item so the scheduler can retry.
        # Drop the in-memory hold so the retry isn't blocked by it.
        scheduler._release_dispatch_hold(printer_id)

        # Logged on every failed dispatch window, not just the last one, so a
        # support bundle shows the correlation from the first attempt rather than
        # only after the retry budget is spent (#2758).
        if drying_ams_ids:
            logger.info(
                "Queue item %s: printer %d never started while AMS %s drying — this may be why, see #2758",
                queue_item_id,
                printer_id,
                ", ".join(str(i) for i in drying_ams_ids),
            )

        # The outcomes of the revert attempt, each routed differently:
        #   "reverted":          row flipped from printing -> pending, run recovery
        #   "gave_up":           same, but the retry budget is spent — row failed
        #                        rather than pending, so it stops going round again
        #   "command_rejected":  HMS 0500-0500-0001-0007, failed at once (#2732)
        #   "start_failed":      the printer answered with FAILED, failed at once
        #                        with its fault text (#3886)
        #   "already_moved_on":  item.status != 'printing' (completed/cancelled by
        #                        on_print_complete or user). Skip recovery entirely
        #                        — the print clearly landed somewhere even if the
        #                        watchdog didn't see the active-state transition.
        #   "revert_failed":     SQLite contention exhausted retries. Still run
        #                        recovery so the MQTT session gets a fresh client_id
        #                        on the half-broken-session path.
        #
        # The retry budget (#2555): reverting to 'pending' hands the item straight
        # back to the next queue pass, which re-uploads the whole 3MF and waits out
        # the watchdog again. For a printer that is genuinely wedged that loop never
        # ends — the reporter had one printer "since this morning still not launch"
        # — and each lap also consumes an upload slot that the other printers in the
        # farm are waiting on. Retrying is right; retrying forever is not.
        async def _do_revert(db):
            item = await db.get(PrintQueueItem, queue_item_id)
            if not item or item.status != "printing":
                return "already_moved_on"
            item.dispatch_attempts = (item.dispatch_attempts or 0) + 1
            item.started_at = None
            # The print never started: no slot printed in any colour (#3279).
            item.color_substitutions = None
            # Charge the attempt to the candidate that was actually dispatched, so
            # a cross-model item (#671) reaches for its other file next lap instead
            # of retrying the printer that just failed to start. Matched by file
            # because that is what the resolver copied onto the row.
            if item.library_file_id is not None:
                await db.execute(
                    update(PrintQueueVariant)
                    .where(PrintQueueVariant.queue_item_id == item.id)
                    .where(PrintQueueVariant.library_file_id == item.library_file_id)
                    .values(attempt_count=PrintQueueVariant.attempt_count + 1)
                )
            if command_rejected:
                # No retry budget for this one: the printer refused to verify the
                # command, and re-uploading the same 3MF to the same printer will
                # be refused the same way. Fail now with the fix rather than after
                # three laps of a message about SD cards (#2732).
                item.status = "failed"
                item.error_message = (
                    "The printer rejected the print command: MQTT command verification failed "
                    "(HMS 0500-0500-0001-0007). Enable Developer Mode on the printer, restart it, "
                    "then start the job again."
                )
                item.completed_at = datetime.now(timezone.utc)
                await db.commit()
                return "command_rejected"
            if start_failed_status is not None:
                # No retry budget either: the printer looked at this file and
                # refused it, and it will refuse the same upload again (#3886).
                item.status = "failed"
                item.error_message = _start_failure_message(start_failed_status, pre_fault_codes)
                item.completed_at = datetime.now(timezone.utc)
                await release_budget_reservation(
                    db,
                    source_type="print_queue",
                    source_id=item.id,
                    status="released",
                )
                await db.commit()
                return "start_failed"
            if item.dispatch_attempts >= DISPATCH_MAX_ATTEMPTS:
                item.status = "failed"
                if drying_ams_ids:
                    # #2758: the generic message below sent the reporter looking
                    # at the SD card while the actual obstacle — AMS units in a
                    # drying cycle — was on screen the whole time. Name what we
                    # observed and let the user judge it; Bambuddy does not stop
                    # the cycle itself, because on this hardware drying can run
                    # alongside a print and stopping it may not be the fix.
                    units = ", ".join(f"AMS {i}" for i in drying_ams_ids)
                    item.error_message = (
                        f"The printer accepted the file but never started printing, after "
                        f"{item.dispatch_attempts} attempts. {units} "
                        f"{'was' if len(drying_ams_ids) == 1 else 'were'} drying throughout — "
                        f"some printers refuse to begin a print while an AMS is in a drying "
                        f"cycle, and an AMS drying without its external power supply can also "
                        f"leave too little power for the start-of-print calibration. Stop the "
                        f"drying, or connect the AMS power supply, and start the job again."
                    )
                else:
                    item.error_message = (
                        f"The printer accepted the file but never started printing, after "
                        f"{item.dispatch_attempts} attempts. Check the printer's screen for a "
                        f"prompt or error, confirm its SD card is readable, and start the job again."
                    )
                item.completed_at = datetime.now(timezone.utc)
                await release_budget_reservation(
                    db,
                    source_type="print_queue",
                    source_id=item.id,
                    status="released",
                )
                await db.commit()
                return "gave_up"
            item.status = "pending"
            await db.commit()
            return "reverted"

        try:
            revert_outcome = await run_with_retry(_do_revert, label=f"watchdog revert item={queue_item_id}")
        except Exception as e:
            logger.warning(
                "Queue item %s: failed to revert to 'pending' (printer %d): %s — "
                "scheduler may keep treating this item as in-flight",
                queue_item_id,
                printer_id,
                e,
            )
            revert_outcome = "revert_failed"

        if revert_outcome in ("command_rejected", "start_failed", "gave_up"):
            # The item is failed: its print user and expected print must not
            # pass the printer's next print off as Bambuddy's.
            scheduler._forget_unstarted_print(queue_item_id, unless_printing=True)
            from backend.app.services.print_batch import refresh_batches_after

            await refresh_batches_after([queue_item_id])
        elif revert_outcome == "reverted":
            # Another try claims the printer again. Until then no print on it
            # is vouched for as this item's, except a late start of its file.
            scheduler._forget_unstarted_print(queue_item_id, unless_printing=True, keep_expected=True)
        elif revert_outcome == "already_moved_on":
            scheduler._sent_unstarted_print.pop(queue_item_id, None)

        if revert_outcome == "already_moved_on":
            # Preserves the pre-#1370 early-return: if on_print_complete (or any
            # other path) already moved the item past 'printing', don't run the
            # MQTT session-recovery logic below — a forced reconnect on a healthy
            # session breaks ongoing prints on the same printer.
            return

        total_timeout = timeout + (phase_b_timeout if landed_on_subtask else 0.0)
        if revert_outcome == "command_rejected":
            logger.error(
                "Queue item %s: printer %d reported HMS %s (MQTT command verification "
                "failed) — the print command was rejected, not lost. Failing the item "
                "without retrying; enable Developer Mode on the printer and restart it (#2732)",
                queue_item_id,
                printer_id,
                HMS_MQTT_VERIFY_FAILED,
            )
            await scheduler._notify_dispatch_gave_up(
                queue_item_id,
                printer_id,
                created_by_id,
                reason="Printer rejected the print command (MQTT command verification failed)",
            )
            # Same reasoning as the landed_on_subtask path below: the file is on
            # the printer and a forced reconnect would only add 0500_4003 to a
            # problem that has nothing to do with the MQTT session (#1150).
            return
        if revert_outcome == "start_failed":
            logger.error(
                "Queue item %s: printer %d answered the print command with FAILED (%s) — "
                "failing the item without retrying, the same file would be refused again (#3886)",
                queue_item_id,
                printer_id,
                ", ".join(
                    _format_fault_code(err.full_code)
                    for err in getattr(start_failed_status, "hms_errors", None) or []
                    if getattr(err, "full_code", "")
                )
                or "no fault code",
            )
            await scheduler._notify_dispatch_gave_up(
                queue_item_id,
                printer_id,
                created_by_id,
                reason="Printer refused to start the print",
            )
            # The file landed and the printer has already answered: a forced
            # reconnect would only add 0500_4003 (#1150).
            return
        if revert_outcome == "gave_up":
            logger.error(
                "Queue item %s: printer %d never started the print after %d dispatch "
                "attempts (last one waited %.0fs) — marking the item failed instead of "
                "re-uploading it again (#2555)",
                queue_item_id,
                printer_id,
                DISPATCH_MAX_ATTEMPTS,
                total_timeout,
            )
            await scheduler._notify_dispatch_gave_up(queue_item_id, printer_id, created_by_id)
        elif revert_outcome == "reverted":
            if start_refusal is not None:
                logger.warning(
                    "Queue item %s: printer %d refused the print start (result=%s, reason=%s) — "
                    "reverted to 'pending' for retry",
                    queue_item_id,
                    printer_id,
                    start_refusal[0],
                    start_refusal[1],
                )
            elif landed_on_subtask:
                logger.warning(
                    "Queue item %s: printer %d accepted project_file (subtask_id "
                    "advanced) but never transitioned to an active state within "
                    "%.0fs — printer wedged post-acceptance; reverted to 'pending' "
                    "for retry (#1678)",
                    queue_item_id,
                    printer_id,
                    total_timeout,
                )
            else:
                logger.warning(
                    "Queue item %s: printer %d did not respond to print command within "
                    "%.0fs (state still %s, subtask_id still %s) — reverted to 'pending' "
                    "for retry (#967)",
                    queue_item_id,
                    printer_id,
                    timeout,
                    pre_state,
                    pre_subtask_id,
                )

        # Phase B was entered iff subtask_id advanced, which means the
        # project_file landed on the printer. A forced reconnect at this point
        # would interrupt the printer's parse and trigger 0500_4003 (#1150) —
        # skip the recovery entirely.
        if landed_on_subtask or start_refusal is not None:
            return

        # Phase A timeout path: if the printer's gcode_file changed since
        # pre-dispatch, the project_file command landed and the printer is
        # parsing — a forced reconnect mid-parse triggers 0500_4003 (#1150).
        # If gcode_file is unchanged, the publish was silently swallowed
        # (#887/#936) and force_reconnect recovery is what we want.
        client = printer_manager.get_client(printer_id)
        current_gcode_file = getattr(last_status, "gcode_file", None) if last_status else None
        publish_landed = current_gcode_file is not None and current_gcode_file != pre_gcode_file
        if publish_landed:
            logger.warning(
                "Queue item %s: gcode_file changed to %r (was %r) — printer "
                "received the command and is parsing slowly. Skipping forced "
                "MQTT reconnect to avoid 0500_4003 mid-parse (#1150).",
                queue_item_id,
                current_gcode_file,
                pre_gcode_file,
            )
        elif client and hasattr(client, "force_reconnect_stale_session"):
            client.force_reconnect_stale_session(
                f"queue print command unacknowledged after {timeout:.0f}s "
                f"(state still {pre_state}, gcode_file {current_gcode_file!r})"
            )


# Global scheduler instance
scheduler = PrintScheduler()
