"""Print scheduler service - processes the print queue."""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.core.config import settings
from backend.app.core.database import async_session, run_with_retry
from backend.app.core.tasks import spawn_background_task
from backend.app.core.websocket import ws_manager
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_batch import PrintBatch
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.smart_plug import SmartPlug
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services import plate_clear
from backend.app.services.archive_plate_estimates import archive_run_estimate
from backend.app.services.archive_plate_metadata import refresh_archive_plate_metadata
from backend.app.services.automatic_drying_dispatch import check_auto_drying
from backend.app.services.automatic_drying_presets import plan_automatic_drying, reject_duplicate_preset_keys
from backend.app.services.automatic_drying_state import init_drying_state, start_drying, stop_drying, sync_drying_state
from backend.app.services.bambu_ftp import (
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
from backend.app.services.bambu_print_identity import print_start_rejection
from backend.app.services.batch_sequence import batch_dispatch_candidates
from backend.app.services.drying_ownership import claim_queue_item, reserved_printers
from backend.app.services.filament_deficit import compute_deficit_for_queue_item, describe_filament_shortage
from backend.app.services.filament_low_monitor import FilamentLowMonitor
from backend.app.services.ha_sensor_manager import ha_sensor_manager
from backend.app.services.library_dispatch_archive import archive_library_dispatch, cleanup_consumed_library_files
from backend.app.services.library_queue_references import (
    consume_transient_library_source,
    fail_missing_library_source,
)
from backend.app.services.notification_service import notification_service
from backend.app.services.preheat_chamber import derive_chamber_target, normalize_filament_type
from backend.app.services.preheat_config import DEFAULT_PREHEAT_FILAMENT_TARGETS, parse_preheat_filament_targets
from backend.app.services.preheat_ownership import current_preheat_lease, preheat_ownership
from backend.app.services.preheat_stage import preheat_and_soak
from backend.app.services.print_completion_identity import StrandedPrintRecovery, clear_stale_dispatch_claims
from backend.app.services.printer_manager import (
    printer_manager,
    supports_drying,
    supports_drying_while_printing,
)
from backend.app.services.queue_color_substitutions import find_color_substitutions
from backend.app.services.queue_dispatch_state import (
    MODEL_GATE_WAIT_REASON,
    defer_dispatch,
    discard_aborted_upload,
    edited_since_loaded,
    fail_dispatch,
    find_ungated_printer,
    inactive_pinned_printer_ids,
    mark_printing_for_dispatch,
    previous_print_succeeded,
    skip_after_previous_failure,
)
from backend.app.services.queue_drying import drying_holds, stop_drying_before_print
from backend.app.services.queue_external_feed import external_feed_options
from backend.app.services.queue_filament_mapping import (
    QueueFilamentMapping,
    creator_printer_ids,
    filament_constraints,
    fresh_forced_ams_color_hold,
)
from backend.app.services.queue_item_printer import drop_printer_resolved
from backend.app.services.queue_keep_warm import QueueKeepWarm
from backend.app.services.queue_loaded_filament import order_loaded_filament
from backend.app.services.queue_material_policy import (
    MATERIAL_HOLDS,
    final_material_hold,
    preflight_print_material,
    set_material_hold,
)
from backend.app.services.queue_mixed_filament import pad_p3c_mixed_ams_mapping
from backend.app.services.queue_model_candidates import (
    LibraryRowClaims as LibraryRowClaims,
    _candidates_for as _candidates_for,
    _ModelCandidate as _ModelCandidate,
    dispatch_mapping,
    h3c_mapping_nozzle_error,
    h3c_preflight_nozzle_error,
    known_nozzle_mismatch,
    scoped_model_printer_query,
)
from backend.app.services.queue_model_compat import sliced_model_conflict
from backend.app.services.queue_print_attribution import QueuePrintAttribution
from backend.app.services.queue_printer_power import power_on_and_wait
from backend.app.services.queue_source_metadata import effective_dispatch_plate_id
from backend.app.services.queue_spool_selection import (
    PINNED_SPOOL_UNAVAILABLE,
    has_selected_spools,
    identify_queue_spools,
    queue_spool_ids,
)
from backend.app.services.queue_upload_refusal import (
    active_upload_holds,
    asks_nothing_new,
    hold_reason,
    requeue_refused_upload,
)
from backend.app.services.scheduled_drying import scheduled_drying
from backend.app.services.smart_plug_manager import smart_plug_manager
from backend.app.services.smart_plug_selection import (
    can_be_switched,
    pick_power_plug as select_power_plug,
    plugs_for_printer,
)
from backend.app.services.spoolman_sku_reconciliation import SpoolmanSkuReconciler
from backend.app.services.stock_alert_monitor import StockAlertMonitor
from backend.app.utils.color_utils import forced_colors_match, perceptual_color_distance
from backend.app.utils.filename import InvalidFilenameError, derive_remote_filename, validate_print_filename
from backend.app.utils.printer_models import is_gcode_compatible, normalize_printer_model, normalize_printer_model_id

logger = logging.getLogger(__name__)

# Dispatch-toast progress throttling (#1625 follow-up). Mirrors the legacy
# background_dispatch.py upload_progress_callback (200 ms time gate + 256 KB
# byte gate) from before the scheduler unification. Time gate keeps small
# files from going silent (a single 8 KB chunk fires once and that's it);
# byte gate caps the broadcast rate on slow LAN where 200 ms covers many
# chunks. uploaded >= total always emits so the bar closes cleanly even on
# sub-200 ms files.
_DISPATCH_PROGRESS_BYTE_STEP = 256 * 1024
_DISPATCH_PROGRESS_MIN_INTERVAL_SECS = 0.2

_UPLOAD_REQUEUE_KINDS = frozenset(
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
UPLOAD_FAILURE_BACKOFF_SECONDS = 300
UPLOAD_FAILURE_BACKOFF_MAX_SECONDS = 3600


def _upload_backoff_seconds(refusals: int) -> int:
    # Clamp the exponent before computing it, even during very long outages.
    return min(UPLOAD_FAILURE_BACKOFF_SECONDS * 2 ** min(max(refusals - 1, 0), 4), UPLOAD_FAILURE_BACKOFF_MAX_SECONDS)


def _wear_order(printer: Printer) -> tuple[float, int]:
    """Sort key for printers a model job could run on: fewest print hours, then id (#3480).

    The same hours as maintenance's ``get_printer_total_hours``: the runtime
    counter plus the baseline offset a user set for a second-hand or reset
    machine.
    """
    hours = (printer.runtime_seconds or 0) / 3600.0 + (printer.print_hours_offset or 0.0)
    return hours, printer.id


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

# Bound retries for printers that accept a project_file but never transition
# into an active print state. Each retry costs a full 3MF upload plus watchdog
# wait, so unbounded retries can starve the rest of a farm.
DISPATCH_MAX_ATTEMPTS = 3

# Filament type equivalence groups — types within the same group are
# interchangeable on the printer side (Bambu Lab firmware treats them as compatible).
_FILAMENT_TYPE_GROUPS: list[list[str]] = [
    ["PA-CF", "PA12-CF", "PAHT-CF"],
]
_FILAMENT_EQUIV_MAP: dict[str, str] = {}
for _group in _FILAMENT_TYPE_GROUPS:
    _canonical = _group[0].upper()
    for _t in _group:
        _FILAMENT_EQUIV_MAP[_t.upper()] = _canonical


def _canonical_filament_type(ftype: str) -> str:
    """Return canonical type for equivalence matching."""
    upper = ftype.upper()
    return _FILAMENT_EQUIV_MAP.get(upper, upper)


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


def _could_take_printer(item: PrintQueueItem, printer_id: int, printer_model: str | None) -> bool:
    if item.printer_id is not None:
        return item.printer_id == printer_id
    if not printer_model:
        return False
    wanted = (normalize_printer_model(printer_model) or printer_model).lower()
    models = [v.target_model for v in item.variants] if item.variants else [item.target_model]
    return any(model and (normalize_printer_model(model) or model).lower() == wanted for model in models)


class PrintScheduler(QueueFilamentMapping, QueuePrintAttribution):
    """Background scheduler that processes the print queue."""

    _canonical_filament_type = staticmethod(_canonical_filament_type)
    _queue_model_candidates = staticmethod(_candidates_for)

    # Built-in drying presets per filament type (from BambuStudio filament profiles)
    # Format: { n3f_temp, n3s_temp, n3f_hours, n3s_hours }
    DEFAULT_DRYING_PRESETS: dict[str, dict[str, int]] = {
        "PLA": {"n3f": 45, "n3s": 45, "n3f_hours": 12, "n3s_hours": 12},
        "PETG": {"n3f": 65, "n3s": 65, "n3f_hours": 12, "n3s_hours": 12},
        "TPU": {"n3f": 65, "n3s": 75, "n3f_hours": 12, "n3s_hours": 18},
        "ABS": {"n3f": 65, "n3s": 80, "n3f_hours": 12, "n3s_hours": 8},
        "ASA": {"n3f": 65, "n3s": 80, "n3f_hours": 12, "n3s_hours": 8},
        "PA": {"n3f": 65, "n3s": 85, "n3f_hours": 12, "n3s_hours": 12},
        "PC": {"n3f": 65, "n3s": 80, "n3f_hours": 12, "n3s_hours": 8},
        "PVA": {"n3f": 65, "n3s": 85, "n3f_hours": 12, "n3s_hours": 18},
    }

    def __init__(self):
        self._init_print_attribution()
        self._running = False
        self._check_interval = 30  # seconds
        self._fast_check_interval = 3  # seconds after productive queue passes
        self._power_on_wait_time = 180  # seconds to wait for printer after power on (3 min)
        self._power_on_check_interval = 10  # seconds between connection checks
        self._upload_backoff: dict[int, float] = {}
        self._upload_refusals: dict[int, int] = {}
        self._upload_refusal_notified: dict[int, str] = {}
        self._upload_refusal_kind: dict[int, FtpFailureKind] = {}
        init_drying_state(self)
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
        self._model_wake_retry_at: dict[int, float] = {}
        # Hard timeout — drop the hold even if we never observed a transition,
        # so a lost MQTT session can't lock a printer out of the queue forever.
        # Matches the watchdog timeout (90 s) plus a safety margin so the
        # watchdog runs first on the unhappy path.
        self._dispatch_max_hold = 180.0
        # item_id -> (upload task, printer_id). Uploads stay pending until the
        # FTP transfer completes, so each queue tick excludes these reservations
        # from re-selection and launches only free pool slots.
        self._inflight: dict[int, tuple[asyncio.Task, int | None]] = {}
        self._stranded_print_recovery = StrandedPrintRecovery(
            on_close=lambda item_id: self._forget_unstarted_print(item_id, unless_printing=True)
        )
        self._keep_warm = QueueKeepWarm()
        self._external_skus = SpoolmanSkuReconciler()
        self._stock_alerts = StockAlertMonitor()
        self._filament_low = FilamentLowMonitor()
        self._inventory_alert_task: asyncio.Task | None = None
        self._filament_req_memo: dict[tuple, list[dict] | None] = {}
        self._unmatched_memo: dict[tuple, list[str]] = {}
        self._short_hold_checked_at: dict[int, float] = {}
        self._inventory_alerts_stopped = False

    @staticmethod
    def _filament_printer_status(printer_id: int):
        return printer_manager.get_status(printer_id)

    async def run(self):
        """Main loop - check queue every interval."""
        self._running = True
        self._inventory_alerts_stopped = False
        logger.info("Print scheduler started")

        await preheat_ownership.recover(printer_manager)
        await self._clear_stale_dispatch_claims()

        try:
            while self._running:
                dispatched = False
                try:
                    await self._stranded_print_recovery.tick()
                    await scheduled_drying.tick()
                    dispatched = await self.check_queue()
                except Exception as e:
                    logger.error("Scheduler error: %s", e)

                await asyncio.sleep(self._fast_check_interval if dispatched else self._check_interval)
        finally:
            await self.close_inventory_alerts()

    def stop(self):
        """Stop the scheduler."""
        self._running = False
        init_drying_state(self, reset=True)
        self._inventory_alerts_stopped = True
        if self._inventory_alert_task is not None:
            self._inventory_alert_task.cancel()
        preheat_ownership.stop()
        logger.info("Print scheduler stopped")

    def _schedule_inventory_alerts(self) -> None:
        if self._inventory_alerts_stopped:
            return
        if self._inventory_alert_task is not None and not self._inventory_alert_task.done():
            return
        self._inventory_alert_task = spawn_background_task(
            self._check_inventory_alerts(async_session), name="inventory-alerts"
        )

    async def _check_inventory_alerts(self, session_factory) -> None:
        async with session_factory() as db:
            await self._external_skus.tick(db)
            await self._stock_alerts.tick(db)
            await self._filament_low.tick(db)

    async def close_inventory_alerts(self) -> None:
        """Cancel and drain the owned alert pass before closing database/HTTP clients."""
        self._inventory_alerts_stopped = True
        task = self._inventory_alert_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._inventory_alert_task = None

    async def _clear_stale_dispatch_claims(self) -> None:
        await clear_stale_dispatch_claims(async_session)

    async def _dispatch_with_claim(
        self, db: AsyncSession, item: PrintQueueItem, selected_printer_id: int | None = None
    ) -> bool:
        item_id = item.id
        if not await self._claim_for_dispatch(db, item.id, selected_printer_id or item.printer_id):
            preheat_ownership.release_undispatched(item.id)
            logger.info("Queue item %s is no longer claimable for dispatch", item.id)
            return False
        try:
            await db.refresh(item)
            await self._start_print(db, item)
            return True
        finally:
            self._rollback_unconfirmed_expected_print(item_id)
            self._rollback_unconfirmed_print_user(item_id)
            await self._clear_dispatch_claim(item_id)

    async def _claim_for_dispatch(self, db: AsyncSession, item_id: int, printer_id: int | None = None) -> bool:
        return await claim_queue_item(db, item_id, printer_id)

    async def _clear_dispatch_claim(self, item_id: int) -> None:
        try:
            async with async_session() as db:
                await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(dispatching_at=None))
                await db.commit()
        except Exception as exc:
            logger.warning("Queue item %s: failed to clear dispatch claim: %s", item_id, exc)

    async def _pending_queue_items(self, db):
        # Check if shortest-job-first scheduling is enabled
        sjf_enabled = await self._get_bool_setting(db, "queue_shortest_first")

        pending = (
            select(PrintQueueItem)
            .options(
                selectinload(PrintQueueItem.archive),
                selectinload(PrintQueueItem.library_file),
                selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
            )
            .where(
                PrintQueueItem.status == "pending",
                PrintQueueItem.raw_gcode_binding.is_(None),
                PrintQueueItem.dispatching_at.is_(None),
                ~PrintQueueItem.batch.has(PrintBatch.status == "cancelled"),
            )
        )
        if sjf_enabled:
            # Previously jumped items retain priority to prevent starvation.
            pending = pending.order_by(
                PrintQueueItem.been_jumped.desc(),
                PrintQueueItem.print_time_seconds.asc().nullslast(),
            )
        result = await db.execute(pending.order_by(PrintQueueItem.position, PrintQueueItem.id))
        items = list(result.scalars().all())

        if self._inflight:
            inflight_ids = set(self._inflight)
            items = [item for item in items if item.id not in inflight_ids]
        return items, sjf_enabled

    async def _refresh_keep_warm(self, db, items, dispatch_ids, interlocked, require_plate_clear):
        try:
            await self._keep_warm.refresh(
                self, db, items, dispatch_ids, interlocked, require_plate_clear, printer_manager
            )
        except Exception as exc:
            logger.warning("Keep-warm pass failed, continuing queue dispatch: %s", exc)

    async def _busy_printers_for_pass(self, db) -> set[int]:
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

        busy_printers.update(await reserved_printers(db))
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
                busy_printers.add(held_printer_id)

        for _task, inflight_printer_id in self._inflight.values():
            if inflight_printer_id is not None:
                busy_printers.add(inflight_printer_id)

        return busy_printers

    async def _home_assistant_interlocks(self, db: AsyncSession) -> dict[int, str]:
        # Hold only printers whose configured Home Assistant sensors reported
        # an alert. If Home Assistant is down, allow dispatch (#1148).
        try:
            return await ha_sensor_manager.blocked_printers(db)
        except Exception as exc:
            logger.warning("Home Assistant interlock check failed: %s", exc)
            return {}

    async def check_queue(self) -> bool:
        """Check for prints ready to start.

        Returns True while this pass launched or is still tracking uploads so
        the run loop can refill the upload pool promptly.
        """
        self._schedule_inventory_alerts()
        async with async_session() as db:
            items, sjf_enabled = await self._pending_queue_items(db)
            self._reset_filament_pass(items)

            # Match the schema and UI when no global plate-clear setting is stored (#1865).
            require_plate_clear = await self._get_bool_setting(db, "require_plate_clear", default=False)

            if not items:
                await self._refresh_keep_warm(db, [], [], {}, require_plate_clear)
                # No dispatchable pending items — still check auto-drying, but
                # hold printers with uploads in flight out of it because their
                # print is imminent.
                inflight_printers = {pid for (_task, pid) in self._inflight.values() if pid is not None}
                await self._check_auto_drying(db, [], inflight_printers, require_plate_clear=require_plate_clear)
                return bool(self._inflight)

            logger.info(
                "Queue check: found %d pending items: %s",
                len(items),
                [(i.id, i.printer_id, i.archive_id, i.library_file_id) for i in items],
            )

            busy_printers = await self._busy_printers_for_pass(db)

            upload_held = await active_upload_holds(self, db)

            # Keep sensor holds separate from busy printers because auto-drying
            # uses busy_printers to determine whether a printer is printing.
            interlocked = await self._home_assistant_interlocks(db)
            drying_held = await drying_holds(self, db, printer_manager)
            skip_reasons: dict[str, int] = {}
            dispatch_ids: list[int] = []
            library_rows = LibraryRowClaims()

            inactive_pinned = await inactive_pinned_printer_ids(db, items)
            unavailable = busy_printers | interlocked.keys() | upload_held.keys() | drying_held | inactive_pinned
            items = await order_loaded_filament(
                self, db, printer_manager, items, unavailable, require_plate_clear, shortest_first=sjf_enabled
            )

            model_wake_attempted = False
            for item in await batch_dispatch_candidates(db, items):
                if item.printer_id in inactive_pinned:
                    skip_reasons["maintenance"] = skip_reasons.get("maintenance", 0) + 1
                    continue

                # Check scheduled time first (scheduled_time is stored in UTC from ISO string)
                if item.scheduled_time:
                    sched = item.scheduled_time
                    if sched.tzinfo is None:
                        sched = sched.replace(tzinfo=timezone.utc)
                    if sched > datetime.now(timezone.utc):
                        skip_reasons["scheduled_future"] = skip_reasons.get("scheduled_future", 0) + 1
                        continue

                # Skip items that require manual start
                if await self._waiting_for_manual_start(
                    db, item, busy_printers | interlocked.keys() | upload_held.keys() | drying_held, require_plate_clear
                ):
                    skip_reasons["manual_start"] = skip_reasons.get("manual_start", 0) + 1
                    continue

                if item.printer_id:
                    if item.printer_id in drying_held:
                        busy_printers.add(item.printer_id)
                        continue
                    upload_reason = upload_held.get(item.printer_id)
                    if upload_reason:
                        if item.waiting_reason != upload_reason:
                            item.waiting_reason = upload_reason
                            await db.commit()
                        skip_reasons["upload_backoff"] = skip_reasons.get("upload_backoff", 0) + 1
                        continue
                    # Expose sensor holds before the busy check and clear them when lifted.
                    interlock_reason = interlocked.get(item.printer_id)
                    reason = (
                        f"Waiting on {interlock_reason}"
                        if interlock_reason
                        else (item.waiting_reason if item.waiting_reason in MATERIAL_HOLDS else None)
                    )
                    if item.waiting_reason != reason:
                        item.waiting_reason = reason
                        await db.commit()
                    if interlock_reason:
                        skip_reasons["sensor_interlock"] = skip_reasons.get("sensor_interlock", 0) + 1
                        continue

                    if item.printer_id in busy_printers:
                        continue

                    # Check if printer is idle
                    printer_idle = self._is_printer_idle(item.printer_id, require_plate_clear)
                    printer_connected = printer_manager.is_connected(item.printer_id)

                    # If printer not connected, try to power on via smart plug
                    if not printer_connected:
                        plugs = await plugs_for_printer(db, item.printer_id)
                        auto_on_plugs = [p for p in plugs if p.auto_on and p.enabled and p.plug_type != "mqtt"]
                        if auto_on_plugs:
                            logger.info("Printer %s offline, attempting to power on via smart plug(s)", item.printer_id)
                            primary_plug = select_power_plug(auto_on_plugs) or auto_on_plugs[0]
                            powered_on = await self._power_on_and_wait(primary_plug, item.printer_id, db)
                            if powered_on:
                                # Also turn on any remaining auto_on plugs (e.g., filter)
                                for extra_plug in [p for p in auto_on_plugs if p.id != primary_plug.id]:
                                    try:
                                        if await smart_plug_manager.turn_on_plug(extra_plug, db):
                                            logger.info(
                                                "Also powered on plug '%s' for printer %s",
                                                extra_plug.name,
                                                item.printer_id,
                                            )
                                    except Exception as e:
                                        logger.warning("Failed to power on extra plug '%s': %s", extra_plug.name, e)
                                printer_connected = True
                                printer_idle = self._is_printer_idle(item.printer_id, require_plate_clear)
                            else:
                                logger.warning("Could not power on printer %s via smart plug", item.printer_id)
                                busy_printers.add(item.printer_id)
                                continue
                        else:
                            # No plug or auto_on disabled
                            busy_printers.add(item.printer_id)
                            continue

                    # Check if printer is idle (busy with another print)
                    if not printer_idle:
                        # If printer is drying (not truly busy), handle based on queue_drying_block
                        if self._drying_in_progress.get(item.printer_id):
                            block_for_drying = await self._get_bool_setting(db, "queue_drying_block")
                            if block_for_drying:
                                # Drying blocks queue — skip this printer
                                busy_printers.add(item.printer_id)
                                continue
                            else:
                                # Print takes priority — stop drying
                                await self._stop_drying(item.printer_id)
                                # Re-check idle after stopping drying
                                printer_idle = self._is_printer_idle(item.printer_id, require_plate_clear)
                                if not printer_idle:
                                    busy_printers.add(item.printer_id)
                                    continue
                        else:
                            busy_printers.add(item.printer_id)
                            continue

                    if await self._skip_after_previous_failure(db, item, item.printer_id):
                        continue

                    if await edited_since_loaded(db, item):
                        continue

                    # Resolve AMS mapping when missing or when a status-load race
                    # persisted an all-unresolved [-1] mapping (#2589).
                    await self._ensure_ams_mapping(db, item.printer_id, item)

                    # Filament-deficit pre-dispatch check (#1496). If the
                    # assigned spool can't satisfy any required slot grams,
                    # promote the item to manual_start so the user must
                    # acknowledge via the ▶ button (which re-checks live).
                    if await self._block_on_filament_deficit(db, item):
                        continue

                    if await self._block_on_unmatched_filament(db, item):
                        continue

                    if library_rows.conflicts(item):
                        skip_reasons["library_row_in_use"] = skip_reasons.get("library_row_in_use", 0) + 1
                        busy_printers.add(item.printer_id)
                        continue

                    library_rows.claim(item)
                    dispatch_ids.append(item.id)
                    busy_printers.add(item.printer_id)

                    # SJF starvation guard: mark items that were jumped
                    if sjf_enabled and item.print_time_seconds is not None:
                        printer = await self._get_printer(db, item.printer_id)
                        for other in items:
                            if (
                                other.id != item.id
                                and other.id not in dispatch_ids
                                and other.status == "pending"
                                and _could_take_printer(other, item.printer_id, printer.model if printer else None)
                                and not other.been_jumped
                                and other.position < item.position
                                and (
                                    other.print_time_seconds is None
                                    or other.print_time_seconds > item.print_time_seconds
                                )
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
                    printer_id = None
                    chosen: _ModelCandidate | None = None
                    gate_blocked: set[int] = set()
                    per_model_reasons: list[tuple[str | None, str]] = []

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

                    scope = await creator_printer_ids(db, item.created_by_id)
                    for candidate in candidates:
                        effective_types, filament_overrides = filament_constraints(candidate)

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

                        unmatched_on, is_short = self._candidate_filament_checks(db, item, candidate)

                        match_id, match_reason = await find_ungated_printer(
                            self,
                            db,
                            item,
                            gate_blocked,
                            candidate.target_model,
                            # Keep sensor holds out of busy_printers (#1148).
                            # The matcher still excludes them here.
                            busy_printers | interlocked.keys() | upload_held.keys() | drying_held,
                            effective_types,
                            item.target_location,
                            filament_overrides=filament_overrides,
                            require_plate_clear=require_plate_clear,
                            refused_uploads={pid: self._upload_refusal_kind.get(pid) for pid in upload_held},
                            drying_ids=drying_held,
                            unmatched_on=unmatched_on,
                            is_short=is_short,
                            allowed_printer_ids=scope,
                            nozzle_diameter=candidate.nozzle_diameter,
                        )
                        if match_id:
                            printer_id = match_id
                            chosen = candidate
                            break
                        per_model_reasons.append((candidate.target_model, match_reason or ""))

                    if printer_id is None and not model_wake_attempted:
                        model_wake_attempted = await self._wake_printer_for_model(
                            db,
                            item,
                            candidates,
                            busy_printers | interlocked.keys() | upload_held.keys() | drying_held | gate_blocked,
                            scope,
                            require_plate_clear,
                        )
                    if printer_id is None and gate_blocked:
                        per_model_reasons = [(item.target_model, MODEL_GATE_WAIT_REASON)]
                    waiting_reason = None if printer_id else _collapse_waiting_reasons(per_model_reasons)

                    if await edited_since_loaded(db, item):
                        continue

                    # Fold the winning variant's file and settings onto the item
                    # before anything else looks at them — the guards below and
                    # every step of the dispatch read the item's own columns.
                    if chosen is not None:
                        self._resolve_variant(item, chosen)

                    # Update waiting_reason if changed and send notification when first waiting
                    if item.waiting_reason != waiting_reason:
                        previous_reason = item.waiting_reason
                        was_waiting = previous_reason is not None
                        item.waiting_reason = waiting_reason
                        await db.commit()

                        # Send waiting notification only when transitioning to waiting state
                        # and the reason requires user action (not just "all printers busy")
                        if (
                            waiting_reason
                            and (not was_waiting or self._is_busy_only(previous_reason or ""))
                            and not asks_nothing_new(waiting_reason)
                        ):
                            job_name = await self._get_job_name(db, item)
                            await notification_service.on_queue_job_waiting(
                                job_name=job_name,
                                target_model=_candidate_model_label(candidates) or item.target_model or "",
                                waiting_reason=waiting_reason,
                                db=db,
                            )

                    if printer_id:
                        if library_rows.conflicts(item):
                            skip_reasons["library_row_in_use"] = skip_reasons.get("library_row_in_use", 0) + 1
                            continue

                        if await edited_since_loaded(db, item):
                            continue

                        # Assign printer and start - clear waiting reason
                        item.printer_id = printer_id
                        if item.waiting_reason not in MATERIAL_HOLDS:
                            item.waiting_reason = None
                        logger.info("Model-based assignment: queue item %s assigned to printer %s", item.id, printer_id)

                        # Send assignment notification
                        job_name = await self._get_job_name(db, item)
                        printer = await self._get_printer(db, printer_id)
                        await notification_service.on_queue_job_assigned(
                            job_name=job_name,
                            printer_id=printer_id,
                            printer_name=printer.name if printer else "Unknown",
                            target_model=item.target_model or (printer.model if printer else "") or "",
                            db=db,
                        )

                        # Tray IDs belong to the previous printer. H2C rack
                        # positions supplied with a specific variant stay with it.
                        keep = {"skip_filament_check", "nozzle_mapping"}
                        if (
                            printer is not None
                            and (chosen is None or chosen.variant is None)
                            and normalize_printer_model_id(normalize_printer_model(printer.model)) == "H2C"
                        ):
                            keep.remove("nozzle_mapping")
                        drop_printer_resolved(item, keep=keep)

                        await self._ensure_ams_mapping(db, printer_id, item)

                        # Filament-deficit pre-dispatch check (#1496).
                        if await self._block_on_filament_deficit(db, item):
                            continue

                        if await self._block_on_unmatched_filament(db, item, release_assignment=True):
                            continue

                        library_rows.claim(item)
                        dispatch_ids.append(item.id)
                        busy_printers.add(printer_id)

                        # SJF starvation guard: mark model-based items that were jumped
                        if sjf_enabled and item.print_time_seconds is not None:
                            for other in items:
                                if (
                                    other.id != item.id
                                    and other.id not in dispatch_ids
                                    and other.status == "pending"
                                    and _could_take_printer(other, printer_id, printer.model if printer else None)
                                    and not other.been_jumped
                                    and other.position < item.position
                                    and (
                                        other.print_time_seconds is None
                                        or other.print_time_seconds > item.print_time_seconds
                                    )
                                ):
                                    other.been_jumped = True
                            await db.commit()

            # Log summary of skip reasons (helps diagnose why queue items aren't starting)
            if skip_reasons:
                logger.info("Queue skip summary: %s", skip_reasons)
            if busy_printers:
                # Log why each printer was busy (first time it was checked)
                for pid in busy_printers:
                    state = printer_manager.get_status(pid)
                    connected = printer_manager.is_connected(pid)
                    awaiting = printer_manager.is_awaiting_plate_clear(pid)
                    state_name = state.state if state else "NO_STATUS"
                    logger.info(
                        "Queue: printer %d not available — connected=%s, state=%s, awaiting_plate_clear=%s",
                        pid,
                        connected,
                        state_name,
                        awaiting,
                    )

            await self._refresh_keep_warm(db, items, dispatch_ids, {**interlocked, **upload_held}, require_plate_clear)
            upload_limit = max(1, await self._get_int_setting(db, "queue_max_concurrent_uploads", default=4))
            await db.commit()

            if dispatch_ids:
                item_printers = {item.id: item.printer_id for item in items}
                self._launch_uploads(dispatch_ids, item_printers, upload_limit)

            # Auto-drying: start drying on idle printers that have no pending queue items
            await self._check_auto_drying(db, items, busy_printers, require_plate_clear=require_plate_clear)

            return bool(dispatch_ids) or bool(self._inflight)

    def _launch_uploads(self, item_ids: list[int], item_printers: dict[int, int | None], limit: int) -> None:
        free = limit - len(self._inflight)
        if free <= 0:
            logger.info(
                "Upload pool full (%d/%d in flight) — deferring %d item(s): %s",
                len(self._inflight),
                limit,
                len(item_ids),
                item_ids,
            )
            return

        to_launch = item_ids[:free]
        deferred = item_ids[free:]
        logger.info(
            "Launching %d queue upload(s) (pool %d/%d in flight)%s",
            len(to_launch),
            len(self._inflight),
            limit,
            f" — deferring {deferred}" if deferred else "",
        )

        for item_id in to_launch:
            task = spawn_background_task(self._dispatch_one(item_id), name=f"queue-upload-{item_id}")
            self._inflight[item_id] = (task, item_printers.get(item_id))
            task.add_done_callback(lambda _task, iid=item_id: self._inflight.pop(iid, None))

    async def _dispatch_one(self, item_id: int) -> None:
        async with async_session() as item_db:
            item = await item_db.get(PrintQueueItem, item_id)
            if not item:
                preheat_ownership.release_undispatched(item_id)
                logger.info("Queue item %s vanished before dispatch — skipping", item_id)
                return
            selected_printer = self._inflight.get(item_id, (None, item.printer_id))[1]
            await self._dispatch_with_claim(item_db, item, selected_printer)

    async def _wake_printer_for_model(self, db, item, candidates, excluded, scope, require_plate_clear) -> bool:
        """Wake at most one eligible printer. Cached nozzle mismatches only affect order."""
        now = time.monotonic()
        self._model_wake_retry_at = {pid: at for pid, at in self._model_wake_retry_at.items() if at > now}
        available_plugs = select(SmartPlug.printer_id).where(
            SmartPlug.enabled.is_(True), SmartPlug.auto_on.is_(True), SmartPlug.controls_printer_power.is_(True)
        )
        for candidate in candidates:
            if not candidate.target_model or not is_gcode_compatible(candidate.sliced_for, candidate.target_model):
                continue
            model = normalize_printer_model(candidate.target_model) or candidate.target_model
            query = select(Printer).where(
                Printer.is_active.is_(True),
                func.lower(Printer.model) == model.lower(),
                Printer.id.in_(available_plugs),
                Printer.id.not_in(excluded | self._model_wake_retry_at.keys()),
            )
            if scope is not None:
                query = query.where(Printer.id.in_(scope))
            if item.target_location:
                query = query.where(Printer.location == item.target_location)
            printers = sorted((await db.scalars(query)).all(), key=_wear_order)
            required = candidate.nozzle_diameter
            if required is not None:
                printers.sort(key=lambda p: known_nozzle_mismatch(required, printer_manager.get_status(p.id), model))
            for printer in printers:
                if printer_manager.is_connected(printer.id) or (
                    plate_clear.applies(printer.id, require_plate_clear) and printer.awaiting_plate_clear
                ):
                    continue
                # Only the next, connected match can verify the loaded filament, colour and quantity.
                if item.require_previous_success and not await self._check_previous_success(
                    db, item, printer_id=printer.id
                ):
                    continue
                if await edited_since_loaded(db, item):
                    continue
                plugs = await plugs_for_printer(db, printer.id)
                plug = select_power_plug(
                    [p for p in plugs if p.auto_on and p.enabled and p.controls_printer_power and can_be_switched(p)]
                )
                if plug is not None:
                    if not await self._power_on_and_wait(plug, printer.id, db):
                        self._model_wake_retry_at[printer.id] = time.monotonic() + 300
                    return True
        return False

    async def _find_idle_printer_for_model(
        self,
        db: AsyncSession,
        model: str,
        exclude_ids: set[int],
        required_filament_types: list[str] | None = None,
        target_location: str | None = None,
        filament_overrides: list[dict] | None = None,
        require_plate_clear: bool = True,
        refused_uploads: dict[int, FtpFailureKind | None] | None = None,
        is_short: Callable[[int], Awaitable[bool]] | None = None,
        allowed_printer_ids: set[int] | None = None,
        unmatched_on: Callable[[int], Awaitable[list[str]]] | None = None,
        drying_ids: set[int] | None = None,
        nozzle_diameter: float | None = None,
    ) -> tuple[int | None, str | None]:
        """Find an eligible idle printer of this model or explain why it waits.

        Known nozzle mismatches exclude a printer before filament checks.
        Missing file or printer nozzle data preserves the existing eligibility.
        """
        # Normalize model name and use case-insensitive matching
        normalized_model = normalize_printer_model(model) or model
        query = scoped_model_printer_query(normalized_model, target_location, allowed_printer_ids)
        result = await db.execute(query)
        printers = sorted(result.scalars().all(), key=_wear_order)

        location_suffix = f" in {target_location}" if target_location else ""
        if not printers:
            return None, f"No active {normalized_model} printers{location_suffix} configured"

        # Separate force-matched overrides from preference-only overrides
        force_overrides = [o for o in (filament_overrides or []) if o.get("force_color_match")]
        pref_overrides = [o for o in (filament_overrides or []) if not o.get("force_color_match")]

        # Track reasons for skipping printers
        printers_busy = []
        printers_refused = []
        printers_offline = []
        wrong_nozzle: list[str] = []
        printers_missing_filament: list[tuple[str, list[str]]] = []
        candidates: list[tuple[int, int]] = []  # (printer_id, color_match_count)

        short_fallback: int | None = None

        for printer in printers:
            status = printer_manager.get_status(printer.id) if nozzle_diameter is not None else None
            if known_nozzle_mismatch(nozzle_diameter, status, normalized_model):
                wrong_nozzle.append(printer.name)
                continue
            if printer.id in exclude_ids and refused_uploads and printer.id in refused_uploads:
                printers_refused.append(hold_reason(printer.name, refused_uploads[printer.id]))
                continue
            if printer.id in exclude_ids:
                # Printer is already claimed by another job in this scheduling run.
                # For force-color jobs, still check if the color would match — if not,
                # report it as a color mismatch rather than plain "Busy" so the user
                # knows the job needs a filament change, not just to wait for availability.
                if force_overrides and not pref_overrides:
                    missing_colors = self._get_missing_force_color_slots(printer.id, force_overrides)
                    if missing_colors:
                        printers_missing_filament.append((printer.name, missing_colors))
                        continue
                printers_busy.append(f"{printer.name} (drying)" if printer.id in (drying_ids or ()) else printer.name)
                continue

            is_connected = printer_manager.is_connected(printer.id)
            is_idle = self._is_printer_idle(printer.id, require_plate_clear) if is_connected else False

            if not is_connected:
                printers_offline.append(printer.name)
                continue

            if not is_idle:
                # Printer is currently printing.  For force-color jobs, check whether the
                # loaded color would satisfy the requirement — if not, surface it as a
                # color-mismatch reason rather than plain "Busy" so the user understands
                # that the job is waiting for a filament change, not just printer availability.
                if force_overrides and not pref_overrides:
                    missing_colors = self._get_missing_force_color_slots(printer.id, force_overrides)
                    if missing_colors:
                        printers_missing_filament.append((printer.name, missing_colors))
                        logger.debug(
                            "Printer %s (%s) is busy but also has wrong force-color: %s",
                            printer.id,
                            printer.name,
                            missing_colors,
                        )
                        continue
                printers_busy.append(printer.name)
                continue

            # Validate filament compatibility if required types are specified
            if required_filament_types:
                missing = self._get_missing_filament_types(printer.id, required_filament_types)
                if missing:
                    # When force_overrides are present, enrich missing entries with color info
                    # so the "Waiting on" message includes "TYPE (color)" instead of just "TYPE"
                    if force_overrides:
                        force_color_map = {
                            (o.get("type") or "").upper(): o.get("color_name") or o.get("color", "?")
                            for o in force_overrides
                        }
                        missing_enriched = [
                            f"{t} ({force_color_map[t_upper]})" if (t_upper := t.upper()) in force_color_map else t
                            for t in missing
                        ]
                        printers_missing_filament.append((printer.name, missing_enriched))
                    else:
                        printers_missing_filament.append((printer.name, missing))
                    logger.debug("Skipping printer %s (%s) - missing filaments: %s", printer.id, printer.name, missing)
                    continue

            # Force color match: ALL flagged slots must have an exact type+color match
            if force_overrides:
                missing_colors = self._get_missing_force_color_slots(printer.id, force_overrides)
                if missing_colors:
                    printers_missing_filament.append((printer.name, missing_colors))
                    logger.debug(
                        "Skipping printer %s (%s) - missing force-matched colors: %s",
                        printer.id,
                        printer.name,
                        missing_colors,
                    )
                    continue

            if unmatched_on is not None:
                unmatched = await unmatched_on(printer.id)
                if unmatched:
                    printers_missing_filament.append((printer.name, unmatched))
                    continue

            # If preference-only overrides exist, rank by color matches (existing behaviour)
            if pref_overrides:
                color_matches = self._count_override_color_matches(printer.id, pref_overrides)
                if color_matches > 0:
                    candidates.append((printer.id, color_matches))
                else:
                    override_colors = [f"{o.get('type', '?')} ({o.get('color', '?')})" for o in pref_overrides]
                    printers_missing_filament.append((printer.name, override_colors))
                    logger.debug("Skipping printer %s (%s) - no matching override colors", printer.id, printer.name)
                    continue
            else:
                if is_short is not None and await is_short(printer.id):
                    if short_fallback is None:
                        short_fallback = printer.id
                    continue
                return printer.id, None

        # If we have candidates from preference override matching, pick the one with most color matches
        if candidates:
            candidates.sort(key=lambda c: c[1], reverse=True)
            if is_short is not None:
                for candidate_id, _ in candidates:
                    if not await is_short(candidate_id):
                        return candidate_id, None
            return candidates[0][0], None

        if short_fallback is not None:
            return short_fallback, None

        # Build waiting reason from what we found
        reasons = []
        if printers_missing_filament:
            # Filament/color mismatch is most actionable - show first
            if force_overrides and not pref_overrides:
                # All mismatches are force-color failures — use descriptive message only;
                # but only if there are no busy printers that DO have the matching color.
                # If a printer has the right color but is busy, surface "Busy" instead so
                # the user knows the job will start automatically once that printer is free.
                if not printers_busy and not printers_refused:
                    all_missing = sorted({c for _, cols in printers_missing_filament for c in cols})
                    return None, f"No matching material/color. Waiting on {', '.join(all_missing)}"
                # else: fall through — printers_busy will be appended below
            else:
                names_and_missing = [
                    f"{name} (needs {', '.join(missing)})" for name, missing in printers_missing_filament
                ]
                reasons.append(f"Waiting for filament: {'; '.join(names_and_missing)}")
        reasons.extend(printers_refused)
        if printers_busy:
            reasons.append(f"Busy: {', '.join(printers_busy)}")
        if printers_offline:
            reasons.append(f"Offline: {', '.join(printers_offline)}")

        if not reasons and wrong_nozzle and nozzle_diameter is not None:
            detail = f"No {normalized_model}{location_suffix} has a {nozzle_diameter:g} mm nozzle: "
            return None, detail + ", ".join(wrong_nozzle)
        return None, " | ".join(reasons) if reasons else f"No available {model} printers{location_suffix}"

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
        """Return descriptive strings for force_color_match slots not satisfied by the printer.

        Each entry in ``force_overrides`` must have ``type`` and ``color`` fields and is expected
        to carry ``force_color_match: True``.  The printer must have **every** such slot loaded
        with the requested type and a perceptually equivalent color.

        When both the override and a candidate tray carry a ``tray_info_idx``, they must also
        match on it: Bambu reports every PLA variant as ``tray_type == "PLA"``, so the
        Basic/Matte/Silk distinction lives only in ``tray_info_idx`` (GFA00/GFA01/GFA06/...).
        Without this, a job sliced for PLA Matte matched every white PLA regardless of variant
        (#2650). If either side lacks an idx (custom/third-party spools report a blank one, and
        older 3MFs carry none) we fall back to the historical type+colour behaviour so those
        setups are unaffected.

        Returns:
            List of ``"TYPE (color)"`` strings for unmatched slots (empty list means all match).
        """
        if raw_data is None:
            status = printer_manager.get_status(printer_id)
            if not status:
                return [f"{o.get('type', '?')} ({o.get('color_name') or o.get('color', '?')})" for o in force_overrides]
            raw_data = status.raw_data

        # Build loaded (type, colour, tray_info_idx) triples from AMS and external spool.
        loaded: list[tuple[str, str, str]] = []
        for ams_unit in raw_data.get("ams", []):
            for tray in ams_unit.get("tray", []):
                tray_type = tray.get("tray_type")
                if tray_type:
                    color_norm = self._normalize_color_for_compare(self._normalize_color(tray.get("tray_color")))
                    loaded.append(
                        (_canonical_filament_type(tray_type), color_norm, tray.get("tray_info_idx", "") or "")
                    )
        for vt in raw_data.get("vt_tray") or []:
            vt_type = vt.get("tray_type")
            if vt_type:
                color_norm = self._normalize_color_for_compare(self._normalize_color(vt.get("tray_color")))
                loaded.append((_canonical_filament_type(vt_type), color_norm, vt.get("tray_info_idx", "") or ""))

        # One spool per slot, the way the matcher assigns them: two slots asking
        # for the same filament need two spools of it (#3280). Slots naming a
        # variant go first and take that variant before a spool naming none, so
        # a slot open to any variant cannot use up the one a later slot needs.
        missing = []
        taken: set[int] = set()
        for o in sorted(force_overrides, key=lambda o: not o.get("tray_info_idx")):
            o_type = _canonical_filament_type(o.get("type") or "")
            o_color = (o.get("color") or "").replace("#", "").lower()[:6]
            o_idx = o.get("tray_info_idx") or ""
            fits = [
                i
                for i, (t_type, t_color, t_idx) in enumerate(loaded)
                if i not in taken
                and t_type == o_type
                and forced_colors_match(t_color, o_color)
                and (not o_idx or not t_idx or o_idx == t_idx)
            ]
            pick = next((i for i in fits if o_idx and loaded[i][2] == o_idx), fits[0] if fits else None)
            if pick is not None:
                taken.add(pick)
            else:
                color_label = o.get("color_name") or o.get("color", "?")
                missing.append(f"{o_type} ({color_label})")
        return missing

    def _get_missing_filament_types(self, printer_id: int, required_types: list[str]) -> list[str]:
        """Get the list of required filament types that are not loaded on the printer.

        Args:
            printer_id: The printer ID
            required_types: List of filament types needed (e.g., ["PLA", "PETG"])

        Returns:
            List of missing filament types (empty if all are loaded)
        """
        status = printer_manager.get_status(printer_id)
        if not status:
            return required_types  # Can't determine, assume all missing

        # Collect all filament types loaded on this printer (AMS units + external spool)
        # Use canonical types so equivalence groups (e.g. PA-CF/PA12-CF/PAHT-CF) match.
        loaded_types: set[str] = set()

        # Check AMS units (stored in raw_data["ams"])
        ams_data = status.raw_data.get("ams", [])
        if ams_data:
            for ams_unit in ams_data:
                for tray in ams_unit.get("tray", []):
                    tray_type = tray.get("tray_type")
                    if tray_type:
                        loaded_types.add(_canonical_filament_type(tray_type))

        # Check external spool(s) (virtual tray, stored in raw_data["vt_tray"] as list)
        for vt in status.raw_data.get("vt_tray") or []:
            vt_type = vt.get("tray_type")
            if vt_type:
                loaded_types.add(_canonical_filament_type(vt_type))

        # Find which required types are missing (using canonical type for equivalence)
        missing = []
        for req_type in required_types:
            if _canonical_filament_type(req_type) not in loaded_types:
                missing.append(req_type)

        return missing

    def _count_override_color_matches(self, printer_id: int, overrides: list[dict]) -> int:
        """Count how many filament overrides have an exact color match on the printer.

        Used to prefer printers that already have the desired override colors loaded.
        """
        status = printer_manager.get_status(printer_id)
        if not status:
            return 0

        # Collect loaded filaments' type+color pairs
        loaded: set[tuple[str, str]] = set()
        for ams_unit in status.raw_data.get("ams", []):
            for tray in ams_unit.get("tray", []):
                tray_type = tray.get("tray_type")
                tray_color = tray.get("tray_color") or ""
                if tray_type:
                    color_norm = tray_color.replace("#", "").lower()[:6]
                    loaded.add((_canonical_filament_type(tray_type), color_norm))
        for vt in status.raw_data.get("vt_tray") or []:
            vt_type = vt.get("tray_type")
            if vt_type:
                color_norm = (vt.get("tray_color", "") or "").replace("#", "").lower()[:6]
                loaded.add((_canonical_filament_type(vt_type), color_norm))

        matches = 0
        for o in overrides:
            o_type = _canonical_filament_type(o.get("type") or "")
            o_color = (o.get("color") or "").replace("#", "").lower()[:6]
            if (o_type, o_color) in loaded:
                matches += 1
        return matches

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
        item.filament_overrides = variant.filament_overrides
        item.required_filament_types = variant.required_filament_types
        # Each candidate is its own slice, so an inherited plate-clear declaration
        # follows the file that actually runs. A value the client set itself
        # stays, in both directions (#630). Both sides are read with a default:
        # the pick is exercised with lightweight stubs that model neither flag.
        variant_clears_plate = getattr(variant, "clears_plate", None)
        if variant_clears_plate is not None and not getattr(item, "clears_plate_explicit", False):
            item.clears_plate = variant_clears_plate
        if variant.print_time_seconds is not None:
            # The row carried the shortest candidate's estimate so SJF could order
            # it before a printer was known; now that one is chosen, record what is
            # actually going to run so history and the ETA agree with reality.
            item.print_time_seconds = variant.print_time_seconds

    async def _compute_ams_mapping_for_printer(
        self,
        db: AsyncSession,
        printer_id: int,
        item: PrintQueueItem,
        *,
        only_slots: set[int] | None = None,
        reserved_trays: set[int] | None = None,
    ) -> list[int] | None:
        """Compute AMS mapping for a printer based on filament requirements.

        Called when a queue item has no ams_mapping set — either for model-based
        items after printer assignment, or printer-specific items (e.g. from VP).

        Args:
            db: Database session
            printer_id: The assigned printer ID
            item: The queue item (contains archive_id or library_file_id)

        Returns:
            AMS mapping array or None if no mapping needed/possible
        """
        status = printer_manager.get_status(printer_id)
        if not status:
            logger.warning("Cannot compute AMS mapping: printer %s status unavailable", printer_id)
            return None

        # FTS can route a slot to either extruder, including the other side (#2186).
        fts_installed = bool(getattr(getattr(status, "fila_switch", None), "installed", False))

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
                        return self._build_override_direct_mapping(force_overrides, status)
                except (json.JSONDecodeError, KeyError, TypeError) as e:
                    logger.warning("Queue item %s: Force-color fallback mapping failed: %s", item.id, e)
            logger.debug("No filament requirements found for queue item %s", item.id)
            return None

        self._apply_filament_overrides(item, filament_reqs)
        if only_slots is not None:
            filament_reqs = [req for req in filament_reqs if req.get("slot_id") in only_slots]
            if not filament_reqs:
                return None

        loaded_filaments = self._build_loaded_filaments(status)
        if reserved_trays:
            loaded_filaments = [f for f in loaded_filaments if f["global_tray_id"] not in reserved_trays]
        if not loaded_filaments:
            logger.debug("No filaments loaded on printer %s", printer_id)
            return None

        if selected := queue_spool_ids(item.filament_overrides):
            by_tray = await identify_queue_spools(db, status, loaded_filaments, selected)
            loaded_filaments = [
                {**tray, "inventory_spool_id": by_tray.get(tray["global_tray_id"])} for tray in loaded_filaments
            ]
        prefer_lowest = await self._get_bool_setting(db, "prefer_lowest_filament")

        # Prefer low stock only if backup is available or its state is unknown (#1766).
        if prefer_lowest and status.ams_filament_backup is False:
            logger.info("[prefer-lowest] skipped (AMS Backup OFF on printer %s)", printer_id)
            prefer_lowest = False

        # Use inventory weights when lower-stock preference is active (#1508).
        inventory_remain_overrides: dict[int, float] | None = None
        if prefer_lowest:
            inventory_remain_overrides = await self._build_inventory_remain_overrides(db, printer_id, loaded_filaments)

        return self._match_filaments_to_slots(
            filament_reqs, loaded_filaments, prefer_lowest, inventory_remain_overrides, fts_installed
        )

    def _build_override_direct_mapping(self, force_overrides: list[dict], status) -> list[int] | None:
        """Build an AMS mapping directly from force-color overrides without a 3MF.

        Used when ``_get_filament_requirements`` returns nothing (e.g. the 3MF's
        slice_info is missing or unreadable) but ``force_color_match`` overrides
        are present. Each override's ``slot_id``, ``type``, and ``color`` are
        treated as the filament requirement for that slot and matched against the
        current AMS state of the printer.

        Returns the same format as ``_match_filaments_to_slots``, or None when
        the AMS has no loaded filaments.
        """
        loaded = self._build_loaded_filaments(status)
        if not loaded:
            return None

        reqs = [
            {
                "slot_id": o["slot_id"],
                "type": o.get("type", ""),
                "color": o.get("color", ""),
                "tray_info_idx": o.get("tray_info_idx", ""),
                "force_color_match": True,
            }
            for o in force_overrides
        ]
        return self._match_filaments_to_slots(reqs, loaded)

    def _build_loaded_filaments(self, status) -> list[dict]:
        from backend.app.services.printer_filaments import build_loaded_filaments

        return build_loaded_filaments(status, self._normalize_color)

    def _normalize_color(self, color: str | None) -> str:
        """Normalize color to #RRGGBB format."""
        if not color:
            return "#808080"
        hex_color = color.replace("#", "")[:6]
        return f"#{hex_color}"

    def _normalize_color_for_compare(self, color: str | None) -> str:
        """Normalize color for comparison (lowercase, no hash)."""
        if not color:
            return ""
        return color.replace("#", "").lower()[:6]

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
        has bound to an inventory spool — PrintOps-side or Spoolman-side.

        The MQTT ``remain`` field on a tray is the printer firmware's
        RFID-decremented value, which has two limitations the "Prefer Lowest
        Remaining Filament" feature has been ignoring (#1508):

        - it's only meaningful for Bambu RFID spools; everything else reports
          ``-1`` (then clamped to a sentinel), so multiple non-RFID trays
          compare equal and the sort collapses to AMS-slot order — the user
          who's curating inventory weights gets the lower-slot pick instead
          of the lower-remaining pick;
        - even when set, it's the *printer's* counter, not PrintOps's
          ``label_weight - weight_used`` (internal mode) or Spoolman's
          ``remaining_weight`` (Spoolman mode) — the two diverge any time the
          user re-spools, swaps cardboard, or runs a print outside PrintOps.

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
    ) -> list[int] | None:
        """Assign compatible color matches before borrowing trays for fallback colors."""
        if not required:
            return None

        used_tray_ids: set[int] = set()
        comparisons = []
        pending = [
            (requirement, False)
            for requirement in sorted(
                required,
                key=lambda r: (
                    not r.get("inventory_spool_id"),
                    not r.get("force_color_match"),
                    bool(r.get("force_color_match")) and not r.get("tray_info_idx"),
                ),
            )
        ]
        for requirement, fallback_pass in pending:
            required_type = _canonical_filament_type(requirement.get("type") or "")
            color = requirement.get("color")
            preset = requirement.get("tray_info_idx")
            nozzle = requirement.get("nozzle_id")
            forced = bool(requirement.get("force_color_match"))
            available = [
                tray
                for tray in loaded
                if tray["global_tray_id"] not in used_tray_ids
                and _canonical_filament_type(tray.get("type") or "") == required_type
                and (nozzle is None or fts_installed or tray.get("extruder_id") == nozzle)
                and (
                    not requirement.get("inventory_spool_id")
                    or requirement["inventory_spool_id"] == tray.get("inventory_spool_id")
                )
            ]
            if prefer_lowest:
                available.sort(key=lambda tray: self._prefer_lowest_sort_key(tray, inventory_remain_overrides))

            ranked: list[tuple[int, float, dict]] = []
            for tray in available:
                tray_color = tray.get("color")
                tray_preset = tray.get("tray_info_idx")
                preset_matches = bool(preset and preset == tray_preset)
                exact = self._normalize_color_for_compare(color) == self._normalize_color_for_compare(tray_color)
                if forced:
                    if (preset and tray_preset and not preset_matches) or not forced_colors_match(color, tray_color):
                        continue
                    priority = 0 if preset_matches else 1
                elif preset_matches and (not color or exact or self._colors_are_similar(color, tray_color)):
                    priority = 0
                elif exact:
                    priority = 1
                elif self._colors_are_similar(color, tray_color):
                    priority = 2
                else:
                    priority = 3 if preset_matches else 4
                distance = (perceptual_color_distance(color, tray_color) or 0.0) if forced else 0.0
                ranked.append((priority, distance, tray))

            choice = min(ranked, key=lambda entry: (entry[0], entry[1]), default=None)
            if choice is not None and choice[0] >= 3 and not fallback_pass:
                pending.append((requirement, True))
                continue

            slot_id = requirement.get("slot_id", 0)
            tray_id = -1
            if choice is not None:
                tray_id = choice[2]["global_tray_id"]
                used_tray_ids.add(tray_id)
            comparisons.append({"slot_id": slot_id, "global_tray_id": tray_id})
            if prefer_lowest:
                logger.info("[prefer-lowest] slot=%s candidates=%s picked=%s", slot_id, available, tray_id)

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

    def _is_printer_idle(self, printer_id: int, require_plate_clear: bool = True) -> bool:
        """Check if a printer is connected and idle."""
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
        if plate_clear.applies(printer_id, require_plate_clear) and printer_manager.is_awaiting_plate_clear(printer_id):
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
        from backend.app.services.firmware_update import upload_in_progress

        return not upload_in_progress(printer_id)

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

    async def _get_drying_presets(self, db: AsyncSession) -> Mapping[str, object]:
        """Get drying presets (user-configured or built-in defaults)."""
        result = await db.execute(select(Settings).where(Settings.key == "drying_presets"))
        setting = result.scalar_one_or_none()
        if setting and setting.value:
            try:
                presets = json.loads(setting.value, object_pairs_hook=reject_duplicate_preset_keys)
                if isinstance(presets, dict) and presets:
                    return presets
            except json.JSONDecodeError:
                pass
        return self.DEFAULT_DRYING_PRESETS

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
            base_type = tray_type.split()[0].upper()
            candidates.append(thresholds.get(base_type, default))
        if not candidates:
            return default
        return min(candidates)

    def _get_conservative_drying_params(
        self, trays: list[dict], module_type: str, presets: Mapping[str, object]
    ) -> tuple[int, int, str] | None:
        return plan_automatic_drying(trays, module_type, presets, self.DEFAULT_DRYING_PRESETS)

    async def _check_auto_drying(
        self,
        db: AsyncSession,
        queue_items: list[PrintQueueItem],
        busy_printers: set[int],
        *,
        require_plate_clear: bool = True,
    ):
        await check_auto_drying(
            self,
            db,
            queue_items,
            busy_printers,
            require_plate_clear=require_plate_clear,
            printer_manager=printer_manager,
            reserved_printers=reserved_printers,
            supports_drying=supports_drying,
            supports_drying_while_printing=supports_drying_while_printing,
            start_drying=start_drying,
            time=time,
            logger=logger,
        )

    def _sync_drying_state(self):
        sync_drying_state(self._drying_in_progress, printer_manager, owner=self)

    async def _stop_drying(self, printer_id: int):
        await stop_drying(self._drying_in_progress, printer_id, printer_manager, async_session, owner=self)

    DEFAULT_PREHEAT_FILAMENT_TARGETS = DEFAULT_PREHEAT_FILAMENT_TARGETS

    async def _get_preheat_filament_targets(self, db: AsyncSession) -> dict[str, int]:
        return parse_preheat_filament_targets(await self._get_setting(db, "preheat_filament_targets"))

    @staticmethod
    def _normalize_filament_type(tray_type: str) -> str:
        return normalize_filament_type(tray_type)

    def _derive_chamber_target(
        self,
        printer: Printer,
        targets: dict[str, int],
        item: PrintQueueItem | None = None,
    ) -> int:
        """Return the target required by the trays this queue item maps."""
        state = printer_manager.get_status(printer.id)
        mapping = getattr(item, "ams_mapping", None)
        return derive_chamber_target(getattr(state, "raw_data", None), targets, mapping)

    async def _preheat_and_soak(self, db, item, printer, archive) -> None:
        await preheat_and_soak(self, db, item, printer, archive, printer_manager, get_ftp_retry_settings)

    async def _power_on_and_wait(self, plug: SmartPlug, printer_id: int, db: AsyncSession) -> bool:
        return await power_on_and_wait(db, plug, printer_id, self._power_on_wait_time, self._power_on_check_interval)

    async def _skip_after_previous_failure(self, db, item, printer_id) -> bool:
        return await skip_after_previous_failure(self, db, item, printer_id)

    async def _check_previous_success(
        self, db: AsyncSession, item: PrintQueueItem, printer_id: int | None = None
    ) -> bool:
        return await previous_print_succeeded(db, item, printer_id)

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

    async def _filament_short_on(self, db, item, printer_id, *, require_known=False) -> bool:
        return await self._filament_shortfall(
            db, item, printer_id, compute_deficit_for_queue_item, require_known=require_known
        )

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
            return False

        try:
            deficit = await compute_deficit_for_queue_item(db, item)
        except Exception as e:
            # Never let a flaky deficit check wedge the queue — log and let
            # dispatch proceed. The PrintModal-side check still runs on the
            # manual paths.
            logger.warning("Filament deficit check failed for item %s: %s", item.id, e)
            return False

        if deficit:
            item.filament_short = True
            item.manual_start = True
            await db.commit()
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
                    waiting_reason="filament_short",
                    reason_detail=describe_filament_shortage(deficit, item.printer_id, printer and printer.name),
                    db=db,
                    printer_id=item.printer_id,
                )
            except Exception as e:
                logger.debug("filament_short notification failed for item %s: %s", item.id, e)
            return True

        if item.filament_short:
            item.filament_short = False
            await db.commit()
        return False

    async def _propagate_owner_to_printer_manager(self, db: AsyncSession, item: PrintQueueItem) -> None:
        """Credit the current queue owner, even when the item was loaded before upload."""
        from backend.app.models.user import User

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
            self._unconfirmed_print_user[item.id] = item.printer_id

    async def _fail_dispatch(self, db: AsyncSession, item: PrintQueueItem, message: str) -> bool:
        return await fail_dispatch(db, item, message)

    async def _prepare_print_source(self, db, item):
        # Get printer first (needed for both paths)
        result = await db.execute(select(Printer).where(Printer.id == item.printer_id))
        printer = result.scalar_one_or_none()
        if not printer:
            if not await self._fail_dispatch(db, item, "Printer not found"):
                return
            logger.error("Queue item %s: Printer %s not found", item.id, item.printer_id)
            await self._power_off_if_needed(db, item)
            return

        if not printer.is_active:
            logger.info("Queue item %s: Printer %s is inactive, deferring dispatch", item.id, item.printer_id)
            return

        # Check printer is connected
        if not printer_manager.is_connected(item.printer_id):
            if not await self._fail_dispatch(db, item, "Printer not connected"):
                return
            logger.error("Queue item %s: Printer %s not connected", item.id, item.printer_id)
            await self._power_off_if_needed(db, item)
            return

        # Re-read before FTP to avoid wasted upload after a concurrent cancel;
        # the pending→printing CAS below remains the load-bearing guard (#1853).
        await db.refresh(item)
        if item.status != "pending":
            logger.info(
                "Queue item %s no longer pending (status=%s) — aborting dispatch",
                item.id,
                item.status,
            )
            return

        pre_dispatch_state = getattr(printer_manager.get_status(item.printer_id), "state", None)
        if pre_dispatch_state in _ACTIVE_PRINT_STATES:
            logger.info(
                "Queue item %s: printer %s is busy (state=%s), deferring dispatch",
                item.id,
                item.printer_id,
                pre_dispatch_state,
            )
            return

        archive = None
        library_file = None
        file_path = None
        filename = None
        cleanup_disk_paths: list[Path] = []

        if item.archive_id:
            # Print from archive
            result = await db.execute(select(PrintArchive).where(PrintArchive.id == item.archive_id))
            archive = result.scalar_one_or_none()
            if not archive:
                if not await self._fail_dispatch(db, item, "Archive not found"):
                    return
                logger.error("Queue item %s: Archive %s not found", item.id, item.archive_id)
                await self._power_off_if_needed(db, item)
                return

            file_path = settings.base_dir / archive.file_path
            filename = archive.filename
            if filename.lower().endswith(".gcode") or file_path.suffix.lower() == ".gcode":
                await self._fail_dispatch(db, item, "Raw G-code cannot use Bambu dispatch.")
                return

        elif item.library_file_id:
            # Print from library file (file manager)
            result = await db.execute(LibraryFile.active().where(LibraryFile.id == item.library_file_id))
            library_file = result.scalar_one_or_none()
            if not library_file:
                if await fail_missing_library_source(db, item):
                    await self._power_off_if_needed(db, item)
                return
            # Library files store absolute paths
            lib_path = Path(library_file.file_path)
            file_path = lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path
            filename = library_file.filename
            if filename.lower().endswith(".gcode") or file_path.suffix.lower() == ".gcode":
                await self._fail_dispatch(db, item, "Raw G-code cannot use Bambu dispatch.")
                return

            # Create archive from library file so usage tracking has access to the 3MF
            queue_item_id = item.id
            source_library_file_id = item.library_file_id
            try:
                archive = await archive_library_dispatch(db, item, file_path, filename)
                if archive:
                    item.archive_id = archive.id
                    if item.cleanup_library_after_dispatch and not library_file.is_external:
                        cleanup_disk_paths.append(file_path)
                        if library_file.thumbnail_path:
                            thumb_path = Path(library_file.thumbnail_path)
                            if not thumb_path.is_absolute():
                                thumb_path = settings.base_dir / library_file.thumbnail_path
                            cleanup_disk_paths.append(thumb_path)
                        await consume_transient_library_source(db, item, library_file, archive.id)
                    file_path = settings.base_dir / archive.file_path
                    # Commit before FTP so SQLite does not hold the WAL writer lock (#1853).
                    await db.commit()
                    logger.info(
                        "Queue item %s: Using archive %s from library file %s",
                        item.id,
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

        else:
            # Neither archive nor library file specified
            if not await self._fail_dispatch(db, item, "No source file specified"):
                return
            logger.error("Queue item %s: No archive_id or library_file_id specified", item.id)
            await self._power_off_if_needed(db, item)
            return

        # Last line of defence for the rows that never passed an HTTP handler:
        # jobs written before this guard existed, webhook adds, bulk moves. An
        # A1 slice on a P1S drives the toolhead into the frame, which costs a
        # machine rather than a print, so the job fails with a reason the user
        # can act on instead of being sent.
        sliced_conflict = sliced_model_conflict(archive, library_file, printer.model)
        if sliced_conflict:
            if not await self._fail_dispatch(db, item, sliced_conflict):
                return
            logger.error("Queue item %s: %s", item.id, sliced_conflict)
            await self._power_off_if_needed(db, item)
            return

        if archive:
            from backend.app.services.print_confirmation import initialize_queue_outcome

            # The job's own declaration is *not* written onto the archive: for a
            # job created from one, `archive` is that shared source record, and the
            # completion handler reads the declaration from the run instead (#630).
            await initialize_queue_outcome(db, item, archive)
            await db.commit()

        # Check file exists on disk
        if not file_path.exists():
            if not await self._fail_dispatch(db, item, "Source file not found on disk"):
                return
            logger.error("Queue item %s: File not found: %s", item.id, file_path)
            await self._power_off_if_needed(db, item)
            return

        if archive and archive.plate_id is None and item.plate_id is not None:
            refresh_archive_plate_metadata(archive, file_path, item.plate_id)
            await db.commit()

        return printer, archive, library_file, file_path, filename, cleanup_disk_paths

    async def _requeue_after_upload_refused(self, db, item, printer, error_msg, toast_uid, kind):
        await requeue_refused_upload(self, db, item, printer, error_msg, toast_uid, kind, _upload_backoff_seconds)

    async def _upload_print_file(self, db, item, printer, file_path, filename, injected_path):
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
        from backend.app.services.printer_file_cache import printer_file_cache

        printer_file_cache.forget(printer.id, remote_path)
        # Delete existing file if present (avoids 553 error on overwrite)
        try:
            logger.debug("Queue item %s: Deleting existing file %s if present...", item.id, remote_path)
            delete_result = await delete_file_async(
                printer.ip_address,
                printer.access_code,
                remote_path,
                socket_timeout=ftp_timeout,
                printer_model=printer.model,
                respect_handshake_cooldown=False,
            )
            logger.debug("Queue item %s: Delete result: %s", item.id, delete_result)
        except Exception as e:
            logger.debug("Queue item %s: Delete failed (may not exist): %s", item.id, e)
        # Dispatch toast — announce the upload start with the total byte
        # count so the frontend can render an honest progress bar.
        from backend.app.services.print_account_ownership import queue_owner_id

        toast_uid = await queue_owner_id(db, item.id) or item.created_by_id
        await db.commit()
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
        upload_error: str | None = None
        upload_failure = FtpFailureReport()
        try:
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
                    respect_handshake_cooldown=False,
                    failure=upload_failure,
                    max_retries=ftp_retry_count,
                    retry_delay=ftp_retry_delay,
                    operation_name=f"Upload print to {printer.name}",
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
                    respect_handshake_cooldown=False,
                    failure=upload_failure,
                )
        except UploadCancelled as e:
            uploaded = False
            upload_error = (
                "Upload was too slow to finish and was cancelled. The printer's connection could not sustain "
                "the transfer. Check its Wi-Fi signal or move it closer to the access point."
            )
            logger.error("Queue item %s: upload deadline exceeded: %s", item.id, e)
        except Exception as e:
            uploaded = False
            logger.error("Queue item %s: FTP error: %s (type: %s)", item.id, e, type(e).__name__)

        finally:
            if injected_path and injected_path.exists():
                injected_path.unlink(missing_ok=True)

        printer_file_cache.forget(printer.id, remote_path)
        toast_uid = await queue_owner_id(db, item.id) or toast_uid
        if not uploaded:
            error_msg = upload_error or describe_upload_failure(upload_failure.failure)
            failure = upload_failure.failure
            if failure is not None and failure.kind is FtpFailureKind.STORAGE:
                try:
                    validate_print_filename(remote_filename)
                except InvalidFilenameError as exc:
                    upload_error = f"The printer could not create the file {remote_filename!r}: {exc}. Rename the file."
                    error_msg = upload_error
            if upload_error is None and failure is not None and failure.kind in _UPLOAD_REQUEUE_KINDS:
                await self._requeue_after_upload_refused(db, item, printer, error_msg, toast_uid, failure.kind)
                return
            if not await self._fail_dispatch(db, item, error_msg):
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

        self._upload_backoff.pop(printer.id, None)
        self._upload_refusals.pop(printer.id, None)
        self._upload_refusal_notified.pop(printer.id, None)
        self._upload_refusal_kind.pop(printer.id, None)
        return remote_filename, remote_path, ftp_timeout, toast_uid

    async def _inject_dispatch_gcode(self, db, item, printer, file_path, effective_plate_id):
        # G-code injection for auto-print systems (#422)
        injected_path = None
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
                            logger.info("Queue item %s: G-code injected for model %s", item.id, printer.model)
                        else:
                            logger.warning(
                                "Queue item %s: G-code injection returned no result, using original", item.id
                            )
            except Exception as e:
                logger.warning("Queue item %s: G-code injection failed, using original: %s", item.id, e)
        return file_path, injected_path

    async def _start_print(self, db: AsyncSession, item: PrintQueueItem):
        queue_item_id = item.id
        if preheat_ownership.blocks_power_off(item.printer_id) and not preheat_ownership.can_adopt(item):
            logger.info("Queue item %s deferred: printer has unresolved preheat ownership", item.id)
            return
        if nozzle_error := await h3c_preflight_nozzle_error(db, item, printer_manager):
            if not await edited_since_loaded(db, item):
                await self._fail_dispatch(db, item, nozzle_error)
            return
        if await preflight_print_material(db, item, printer_manager):
            return
        await stop_drying_before_print(self, db, printer_manager, item.printer_id)
        try:
            async with preheat_ownership.dispatch(item, printer_manager, db):
                await self._start_print_owned(db, item)
        finally:
            self._rollback_unconfirmed_expected_print(queue_item_id)
            self._rollback_unconfirmed_print_user(queue_item_id)

    def _dispatch_color_substitutions(self, item, source_path, plate_id, mapping, status) -> str | None:
        if item.use_ams is False or not isinstance(mapping, list) or not mapping or status is None:
            return None

        from backend.app.services.filament_requirements import extract_filament_requirements

        try:
            requirements = extract_filament_requirements(source_path, plate_id=plate_id)
            self._apply_filament_overrides(item, requirements)
            changes = find_color_substitutions(
                requirements, mapping, self._build_loaded_filaments(status), self._colors_are_similar
            )
        except Exception:
            logger.debug("Could not describe colour substitutions for queue item %s", item.id, exc_info=True)
            return None
        return json.dumps(changes) if changes else None

    async def _start_print_owned(self, db: AsyncSession, item: PrintQueueItem):
        """Upload file and start print for a queue item.

        Supports two sources:
        - archive_id: Print from an existing archive
        - library_file_id: Print from a library file (file manager)
        """
        logger.info("Starting queue item %s", item.id)

        prepared = await self._prepare_print_source(db, item)
        if prepared is None:
            return
        printer, archive, library_file, file_path, filename, cleanup_disk_paths = prepared

        # Preheat / heat-soak (#1468) before upload. Best-effort: any failure logs and
        # falls through to the normal upload+start path rather than turning a
        # configuration issue into a failed queue item.
        await self._preheat_and_soak(db, item, printer, archive)
        preheat_ownership.release_skipped_preheat()

        # Resolve against the original file before injection/upload replaces or
        # removes the temporary path. All dispatch consumers share this ID.
        effective_plate_id = effective_dispatch_plate_id(item.plate_id, file_path)
        source_path = file_path
        file_path, injected_path = await self._inject_dispatch_gcode(db, item, printer, file_path, effective_plate_id)
        uploaded = await self._upload_print_file(db, item, printer, file_path, filename, injected_path)
        if uploaded is None:
            return
        remote_filename, remote_path, ftp_timeout, toast_uid = uploaded
        ams_mapping = dispatch_mapping(item)

        if archive:
            from backend.app.main import register_expected_print
            from backend.app.services.print_account_ownership import queue_owner_id

            register_expected_print(
                item.printer_id,
                remote_filename,
                archive.id,
                ams_mapping=ams_mapping,
                created_by_id=await queue_owner_id(db, item.id),
                plate_id=effective_plate_id,
            )

            self._unconfirmed_expected_print[item.id] = (item.printer_id, remote_filename, archive.id)

        # Propagate the queue item's owner into printer_manager so the
        # print-complete callback can credit the user in the PrintLogEntry
        # (#1670). `created_by_id` is set either at queue-add time (UI-added
        # items) or when the user clicks the manual-start button.
        await self._propagate_owner_to_printer_manager(db, item)
        require_plate_clear = await self._get_bool_setting(db, "require_plate_clear", default=False)

        # K recovery may yield to a user cancellation. Keep it before the
        # pending-to-printing CAS so that cancellation wins before MQTT send.
        from backend.app.services import kprofile_drift

        try:
            await kprofile_drift.reapply_lost_kprofiles(
                item.printer_id, kprofile_drift.dispatch_trays(ams_mapping, item.use_ams), throttle=False
            )
        except Exception:
            logger.exception("Queue item %s: K-profile recovery before dispatch failed", item.id)

        pre_status = printer_manager.get_status(item.printer_id)
        color_substitutions = self._dispatch_color_substitutions(
            item, source_path, effective_plate_id, ams_mapping, pre_status
        )

        nozzle_error = await h3c_mapping_nozzle_error(
            printer.model,
            pre_status,
            getattr(archive, "nozzle_diameter", None),
            ams_mapping,
            source_path,
            effective_plate_id,
        )
        feed_options = external_feed_options(
            printer.model, pre_status, ams_mapping, file_path, effective_plate_id, item.use_ams
        )
        material_hold = (
            None
            if nozzle_error
            else await final_material_hold(
                db, item, source_path, effective_plate_id, printer.model, pre_status, ams_mapping, feed_options
            )
        )
        now_utc = (
            None if nozzle_error or material_hold else await mark_printing_for_dispatch(db, item, color_substitutions)
        )
        if now_utc is not None and not await has_selected_spools(
            db, item, printer_manager.get_status(printer.id), ams_mapping
        ):
            await defer_dispatch(db, item)
            material_hold, now_utc = PINNED_SPOOL_UNAVAILABLE, None
        wire_ams_mapping = (
            pad_p3c_mixed_ams_mapping(
                ams_mapping, source_path, effective_plate_id, printer.model, item.use_ams, pre_status
            )
            if now_utc is not None
            else None
        )
        color_hold = (
            fresh_forced_ams_color_hold(item, printer_manager.get_status(printer.id), wire_ams_mapping)
            if item.filament_overrides and wire_ams_mapping
            else None
        )
        if now_utc is None or color_hold:
            reason = nozzle_error or material_hold or color_hold or "cancelled_mid_dispatch"
            if color_hold:
                await defer_dispatch(db, item, filament_hold=color_hold)
            if material_hold:
                await set_material_hold(db, item, material_hold)
            logger.info("Queue item %s aborted before MQTT: %s", item.id, reason)
            if nozzle_error:
                await self._fail_dispatch(db, item, nozzle_error)
            if nozzle_error or material_hold or color_hold:
                cleanup_consumed_library_files(item.id, cleanup_disk_paths)
            await discard_aborted_upload(
                printer,
                item,
                remote_path,
                ftp_timeout,
                toast_uid,
                reason,
                delete_file_async,
                ws_manager.send_queue_item_failed,
            )
            return
        # Keep the caller's row in sync with the dispatch claim.
        item.status = "printing"
        item.started_at = now_utc
        item.color_substitutions = color_substitutions
        cleanup_consumed_library_files(item.id, cleanup_disk_paths)

        logger.info("Queue item %s: Status set to 'printing', sending print command...", item.id)

        # Give the watchdog both state and subtask evidence for slow transitions (#967, #1078).
        pre_state = getattr(pre_status, "state", None) if pre_status else None
        pre_subtask_id = getattr(pre_status, "subtask_id", None) if pre_status else None
        pre_gcode_file = getattr(pre_status, "gcode_file", None) if pre_status else None

        # Honor the explicit timelapse choice; finish photos use their own trigger (#1721).
        preheat_ownership.guard_plate_clear(item.printer_id, require_plate_clear, printer_manager)
        started = printer_manager.start_print(
            item.printer_id,
            remote_filename,
            plate_id=effective_plate_id,
            ams_mapping=wire_ams_mapping,
            bed_levelling=item.bed_levelling,
            flow_cali=item.flow_cali,
            vibration_cali=item.vibration_cali,
            layer_inspect=item.layer_inspect,
            timelapse=bool(item.timelapse),
            **feed_options,
            nozzle_offset_cali=item.nozzle_offset_cali,
            nozzle_mapping=item.nozzle_mapping,
        )

        if started:
            self._unconfirmed_expected_print.pop(item.id, None)
            self._unconfirmed_print_user.pop(item.id, None)
            self._sent_unstarted_print[item.id] = (
                item.printer_id,
                remote_filename if archive else None,
                archive.id if archive else None,
            )
            printer_manager.set_awaiting_plate_clear(item.printer_id, False)
            if lease := current_preheat_lease():
                if lease.expires_at:
                    lease.dispatched()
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
                    ),
                    name=f"watchdog-print-start-{item.id}",
                )

            estimated_time = item.print_time_seconds
            if archive is not None:
                estimated_time, _ = archive_run_estimate(archive, effective_plate_id)
            elif estimated_time is None and library_file is not None:
                estimated_time = library_file.print_time_seconds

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
                from backend.app.services.mqtt_relay import mqtt_relay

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

            post_dispatch_state = getattr(printer_manager.get_status(item.printer_id), "state", None)
            if post_dispatch_state in _ACTIVE_PRINT_STATES:
                logger.info(
                    "Queue item %s: printer %s became busy (state=%s) before start command, reverting to pending",
                    item.id,
                    item.printer_id,
                    post_dispatch_state,
                )
                await defer_dispatch(db, item)
                return

            # Print command failed - revert status
            if not await self._fail_dispatch(db, item, "Failed to send print command to printer"):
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

    async def _notify_dispatch_gave_up(
        self,
        queue_item_id: int,
        printer_id: int,
        created_by_id: int | None,
    ) -> None:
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
                    reason="Printer accepted the file but never started printing",
                    db=db,
                )
        except Exception as exc:
            logger.warning("Queue item %s: give-up notification failed: %s", queue_item_id, exc)

        try:
            await ws_manager.send_queue_item_failed(
                user_id=created_by_id,
                queue_item_id=queue_item_id,
                printer_id=printer_id,
                reason="never_started",
            )
        except Exception:
            pass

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
    ) -> None:
        """Revert a queue item if the printer never acknowledges the start command.

        PrintOps optimistically marks the queue item as "printing" right after the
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
        restarting PrintOps. Skip ``force_reconnect`` here: the file landed and
        a forced reconnect mid-parse triggers 0500_4003 (#1150).

        Phase A timeout raised from 45 s → 90 s as belt-and-braces for slow
        transitions that also don't emit an early subtask_id tick.
        """
        last_status = None
        landed_on_subtask = False
        start_refusal = None
        command_rejected = False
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
            if status.state in _ACTIVE_PRINT_STATES:
                # Printer is actively processing the job — release the
                # post-dispatch hold so the next pending item for this printer
                # can be evaluated normally. We do NOT accept arbitrary state
                # transitions: a printer going FINISH -> IDLE (user dismissed
                # the post-print prompt without accepting our project_file)
                # would otherwise look like "command landed" and leave the
                # queue item stuck in 'printing' forever (#1370).
                scheduler._release_dispatch_hold(printer_id)
                scheduler._sent_unstarted_print.pop(queue_item_id, None)
                try:
                    await ws_manager.send_queue_item_acked(
                        user_id=created_by_id,
                        queue_item_id=queue_item_id,
                        printer_id=printer_id,
                    )
                except Exception:
                    pass
                return
            command_rejected, start_refusal = print_start_rejection(status, printer_manager.get_client(printer_id))
            if command_rejected or start_refusal is not None:
                break
            if pre_subtask_id is not None and status.subtask_id is not None and status.subtask_id != pre_subtask_id:
                # Phase A exit — printer accepted the file (subtask_id flipped
                # to our submission id). Don't return yet: the printer may
                # have accepted the command but never actually start (e.g.
                # cloud+LAN re-auth dance after a power cycle, #1678). Phase
                # B watches for the active-state transition.
                landed_on_subtask = True
                break

        if landed_on_subtask:
            phase_b_deadline = time.monotonic() + phase_b_timeout
            while time.monotonic() < phase_b_deadline:
                await asyncio.sleep(poll_interval)
                status = printer_manager.get_status(printer_id)
                if not status:
                    scheduler._release_dispatch_hold(printer_id)
                    return
                last_status = status
                if status.state in _ACTIVE_PRINT_STATES:
                    scheduler._release_dispatch_hold(printer_id)
                    scheduler._sent_unstarted_print.pop(queue_item_id, None)
                    try:
                        await ws_manager.send_queue_item_acked(
                            user_id=created_by_id,
                            queue_item_id=queue_item_id,
                            printer_id=printer_id,
                        )
                    except Exception:
                        pass
                    return
                command_rejected, start_refusal = print_start_rejection(status, printer_manager.get_client(printer_id))
                if command_rejected or start_refusal is not None:
                    break

        # No active-state transition. Revert the item so the scheduler can retry.
        # Drop the in-memory hold so the retry isn't blocked by it.
        scheduler._release_dispatch_hold(printer_id)

        # Three outcomes from the revert attempt, each routed differently:
        #   "reverted":          row flipped from printing -> pending, run recovery
        #   "already_moved_on":  item.status != 'printing' (completed/cancelled by
        #                        on_print_complete or user). Skip recovery entirely
        #                        — the print clearly landed somewhere even if the
        #                        watchdog didn't see the active-state transition.
        #   "revert_failed":     SQLite contention exhausted retries. Still run
        #                        recovery so the MQTT session gets a fresh client_id
        #                        on the half-broken-session path.
        async def _do_revert(db):
            item = await db.get(PrintQueueItem, queue_item_id)
            if not item or item.status != "printing":
                return "already_moved_on"
            item.color_substitutions = None
            if command_rejected or start_refusal is not None:
                item.status = "failed"
                if command_rejected:
                    item.error_message = (
                        "Printer refused control commands. Enable Developer Mode on the printer and retry."
                    )
                elif start_refusal is not None:
                    item.error_message = start_refusal[1] or "Printer rejected the print start."
                item.completed_at = datetime.now(timezone.utc)
                await db.commit()
                return "command_rejected"
            item.dispatch_attempts = (item.dispatch_attempts or 0) + 1
            item.started_at = None
            # Charge the candidate that was actually copied onto the row.
            if item.library_file_id is not None:
                charged = await db.execute(
                    update(PrintQueueVariant)
                    .where(PrintQueueVariant.queue_item_id == item.id)
                    .where(PrintQueueVariant.library_file_id == item.library_file_id)
                    .values(attempt_count=PrintQueueVariant.attempt_count + 1)
                )
                if charged.rowcount:
                    # Return the resolved candidate to model selection on retry.
                    item.printer_id = None
                    drop_printer_resolved(item)
            if item.dispatch_attempts >= DISPATCH_MAX_ATTEMPTS:
                item.status = "failed"
                item.error_message = (
                    "The printer accepted the file but never started printing, after "
                    f"{item.dispatch_attempts} attempts. Check the printer's screen for a prompt or error, "
                    "confirm its SD card is readable, and start the job again."
                )
                item.completed_at = datetime.now(timezone.utc)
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

        if revert_outcome in ("command_rejected", "gave_up"):
            scheduler._forget_unstarted_print(queue_item_id, unless_printing=True)
            from backend.app.services.print_batch import refresh_batches_after

            await refresh_batches_after([queue_item_id])
        elif revert_outcome == "reverted":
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
        if revert_outcome == "gave_up":
            logger.warning(
                "Queue item %s: printer %d never started after %d dispatch attempts — marking failed (#2555)",
                queue_item_id,
                printer_id,
                DISPATCH_MAX_ATTEMPTS,
            )
            await scheduler._notify_dispatch_gave_up(queue_item_id, printer_id, created_by_id)

            async def _schedule_auto_off(db):
                item = await db.get(PrintQueueItem, queue_item_id)
                if item:
                    await scheduler._power_off_if_needed(db, item)

            try:
                await run_with_retry(_schedule_auto_off, label=f"watchdog auto-off item={queue_item_id}")
            except Exception as e:
                logger.warning(
                    "Queue item %s: failed to schedule auto-off after watchdog give-up: %s", queue_item_id, e
                )
        elif revert_outcome == "reverted":
            if landed_on_subtask:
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
        if landed_on_subtask or start_refusal is not None or command_rejected:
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
