"""Obico AI print-failure detection service.

Polls a self-hosted Obico ML API with snapshots from each monitored printer
while a print is running, smooths scores over time, and dispatches a configured
action (notify / pause / pause_and_off) when a sustained failure is detected.

See `obico_smoothing.py` for the per-print EWM + rolling-mean math.
"""

import asyncio
import json
import logging
import secrets
import time
from collections import deque
from datetime import datetime, timezone

import httpx
from sqlalchemy import select

from backend.app.core.database import async_session
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services.obico_smoothing import (
    ESCALATING_FACTOR,
    Baseline,
    PrintState,
    classify,
    score_from_detections,
    thresholds,
    triggers_action,
)
from backend.app.services.secret_fields import decrypt_setting_value

logger = logging.getLogger(__name__)

_ENDED_PRINT_STATES = frozenset({"FINISH", "FAILED", "IDLE", "PREPARE", "SLICING"})

HISTORY_MAX = 50
HEALTH_TIMEOUT = 5.0
DETECTION_TIMEOUT = 30.0
SNAPSHOT_CAPTURE_TIMEOUT = 20  # seconds — we control this, not Obico
FRAME_CACHE_TTL = 30.0  # seconds — Obico usually fetches within 1s of receiving the URL

# Module-level one-shot frame cache. Obico's ML API is GET-only (/p/?img=URL) and
# fetches the URL itself with a hardcoded 5s read timeout. We capture locally first,
# stash the JPEG under a random nonce, and hand Obico a URL that serves the cached
# bytes instantly — so the 5s ceiling never races RTSP keyframe wait.
_frame_cache: dict[str, tuple[bytes, float]] = {}
_frame_cache_lock = asyncio.Lock()


def auth_headers(token: str | None) -> dict[str, str]:
    token = (token or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _prune_frame_cache() -> None:
    """Drop entries older than FRAME_CACHE_TTL. Called under the cache lock."""
    now = time.monotonic()
    expired = [k for k, (_b, ts) in _frame_cache.items() if now - ts > FRAME_CACHE_TTL]
    for k in expired:
        _frame_cache.pop(k, None)


async def stash_frame(data: bytes) -> str:
    """Store JPEG bytes and return a URL-safe nonce that serves them once."""
    nonce = secrets.token_urlsafe(32)
    async with _frame_cache_lock:
        _prune_frame_cache()
        _frame_cache[nonce] = (data, time.monotonic())
    return nonce


async def pop_frame(nonce: str) -> bytes | None:
    """Return and remove a cached frame by nonce; None if missing or expired."""
    async with _frame_cache_lock:
        _prune_frame_cache()
        entry = _frame_cache.pop(nonce, None)
    if entry is None:
        return None
    data, ts = entry
    if time.monotonic() - ts > FRAME_CACHE_TTL:
        return None
    return data


class ObicoDetectionService:
    """Singleton service that polls the ML API and acts on sustained failures."""

    def __init__(self):
        self._task: asyncio.Task | None = None
        # printer_id -> PrintState (reset when a new print starts)
        self._states: dict[int, PrintState] = {}
        # printer_id -> task_name active when state was created (used to detect new prints)
        self._state_keys: dict[int, str] = {}
        self._job_ids: dict[int, str] = {}
        self._baselines: dict[int, Baseline] = {}
        # printer_id -> last classification ("safe"/"warning"/"failure")
        self._last_class: dict[int, str] = {}
        # printer_id -> why the latest poll produced no verdict
        self._errors: dict[int, str] = {}
        # printer_id -> whether an action has already been fired for the current print
        self._action_fired: dict[int, bool] = {}
        # Global detection event log (most-recent-first)
        self._history: deque = deque(maxlen=HISTORY_MAX)
        self._last_error: str | None = None

    # ---- lifecycle ----

    async def start(self):
        if self._task is not None:
            return
        logger.info("Starting Obico detection service")
        self._task = asyncio.create_task(self._loop())

    def stop(self):
        if self._task:
            self._task.cancel()
            self._task = None
            logger.info("Stopped Obico detection service")
        for printer_id in list(self._states):
            self._end_print(printer_id)
        self._baselines.clear()

    # ---- settings ----

    async def _load_settings(self) -> dict:
        keys = [
            "obico_enabled",
            "obico_ml_url",
            "obico_ml_token",
            "obico_sensitivity",
            "obico_action",
            "obico_poll_interval",
            "obico_enabled_printers",
            "external_url",
        ]
        async with async_session() as db:
            result = await db.execute(select(Settings).where(Settings.key.in_(keys)))
            rows = {r.key: decrypt_setting_value(r.key, r.value) for r in result.scalars().all()}

        enabled_printers_raw = rows.get("obico_enabled_printers", "")
        if enabled_printers_raw:
            try:
                enabled_printers = set(json.loads(enabled_printers_raw))
            except json.JSONDecodeError:
                enabled_printers = set()
        else:
            enabled_printers = None  # None = all printers

        return {
            "enabled": rows.get("obico_enabled", "false").lower() == "true",
            "ml_url": (rows.get("obico_ml_url") or "").rstrip("/"),
            "ml_token": (rows.get("obico_ml_token") or "").strip(),
            "sensitivity": rows.get("obico_sensitivity", "medium"),
            "action": rows.get("obico_action", "notify"),
            "poll_interval": int(rows.get("obico_poll_interval", "10")),
            "enabled_printers": enabled_printers,
            "external_url": (rows.get("external_url") or "").rstrip("/"),
        }

    # ---- main loop ----

    async def _loop(self):
        """Poll active printers while enabled. Adjusts interval from settings each cycle."""
        while True:
            try:
                settings = await self._load_settings()
                interval = max(5, settings.get("poll_interval", 10))
                if not settings["enabled"] or not settings["ml_url"]:
                    await asyncio.sleep(interval)
                    continue
                from backend.app.api.routes._url_safety import assert_safe_lan_service_url

                try:
                    assert_safe_lan_service_url(settings["ml_url"], label="Obico ML URL")
                except ValueError as exc:
                    self._last_error = str(exc)
                    logger.warning("Obico ML URL rejected by SSRF guard: %s", exc)
                    await asyncio.sleep(interval)
                    continue

                await self._poll_once(settings)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Obico detection loop error: %s", e)
                self._last_error = str(e) or type(e).__name__
                await asyncio.sleep(30)

    def _end_print(self, printer_id: int) -> None:
        for state in (
            self._states,
            self._state_keys,
            self._job_ids,
            self._action_fired,
            self._last_class,
            self._errors,
        ):
            state.pop(printer_id, None)

    def forget_printer(self, printer_id: int) -> None:
        """Discard a removed printer's print and camera baseline."""
        self._end_print(printer_id)
        self._baselines.pop(printer_id, None)

    @staticmethod
    def _print_identity(status) -> tuple[str, str | None]:
        name = getattr(status, "task_name", None) or getattr(status, "subtask_name", "") or ""
        job_id = getattr(status, "subtask_id", None)
        job_id = str(job_id).strip() if type(job_id) in (str, int) else ""
        return str(name), job_id if job_id not in ("", "0") else None

    def _is_new_print(self, printer_id: int, name: str, job_id: str | None) -> bool:
        known_id = self._job_ids.get(printer_id)
        if known_id is not None and job_id is not None:
            return known_id != job_id
        return self._state_keys.get(printer_id) != name

    async def _poll_once(self, settings: dict):
        from backend.app.services.printer_manager import printer_manager

        statuses = printer_manager.get_all_statuses()
        allowed = settings["enabled_printers"]
        if allowed is not None:
            for printer_id in (self._baselines.keys() | self._states.keys()) - set(allowed):
                self.forget_printer(printer_id)
        for printer_id, status in list(statuses.items()):
            if allowed is not None and printer_id not in allowed:
                continue
            if not printer_manager.is_connected(printer_id):
                if printer_id in self._states:
                    self._errors[printer_id] = "Printer is disconnected"
                continue
            state = getattr(status, "state", None)
            if state in _ENDED_PRINT_STATES:
                self._end_print(printer_id)
            elif state == "RUNNING":
                await self._check_printer(printer_id, status, settings)

    async def _capture_frame(self, printer_id: int) -> bytes | None:
        """Capture one JPEG frame from the printer camera. Returns None on failure."""
        # Late import to avoid cycles at module load time
        from backend.app.services.camera import capture_camera_frame_bytes
        from backend.app.services.external_camera import capture_frame as capture_external_frame

        async with async_session() as db:
            printer = await db.get(Printer, printer_id)
        if printer is None:
            self._last_error = f"Printer {printer_id} not found"
            return None

        if printer.external_camera_enabled and printer.external_camera_url:
            return await capture_external_frame(
                printer.external_camera_url,
                printer.external_camera_type,
                timeout=SNAPSHOT_CAPTURE_TIMEOUT,
                snapshot_url=printer.external_camera_snapshot_url,
                printer_id=printer_id,
            )

        # Reuse the fan-out broadcaster's buffered frame when a viewer is
        # already watching — avoids opening a second concurrent RTSP socket
        # on printers that allow only one camera connection (e.g. X2D
        # firmware 01.01.00.00; see #1271). Buffered frame is <1s old while
        # a viewer is connected.
        #
        # When a viewer is attached but no frame is buffered yet (startup
        # race, mid-reconnect), we DELIBERATELY skip this poll cycle instead
        # of falling through to capture_camera_frame_bytes. Opening a fresh
        # RTSP/chamber socket would compete with the live viewer and kick
        # the fan-out connection on most firmwares — exactly the freeze
        # reported in #1348. The poll loop retries in ~10s.
        from backend.app.api.routes.camera import is_stream_active, try_get_active_buffered_frame

        if is_stream_active(printer_id):
            buffered = try_get_active_buffered_frame(printer_id)
            if buffered:
                return buffered
            logger.info(
                "Obico: viewer attached for printer %s but buffer empty; skipping this poll to avoid competing camera socket (#1348)",
                printer_id,
            )
            return None

        return await capture_camera_frame_bytes(
            ip_address=printer.ip_address,
            access_code=printer.access_code,
            model=printer.model,
            timeout=SNAPSHOT_CAPTURE_TIMEOUT,
        )

    def _no_verdict(self, printer_id: int, reason: str) -> None:
        """Record a failed poll without reusing an earlier successful verdict."""
        self._errors[printer_id] = reason
        self._last_error = reason
        logger.warning(reason)

    async def _check_printer(self, printer_id: int, status, settings: dict):
        task_name, job_id = self._print_identity(status)
        if self._is_new_print(printer_id, task_name, job_id):
            self._end_print(printer_id)
            baseline = self._baselines.setdefault(printer_id, Baseline())
            self._states[printer_id] = PrintState(baseline=baseline)
            self._action_fired[printer_id] = False
        state = self._states[printer_id]
        self._state_keys[printer_id] = task_name
        if job_id is not None:
            self._job_ids[printer_id] = job_id

        # Capture locally first, then hand Obico a nonce URL that returns the
        # cached bytes instantly. Obico's ML API is GET-only (/p/?img=URL) with a
        # hardcoded 5s read timeout which would otherwise race our /camera/snapshot
        # keyframe wait.
        frame = await self._capture_frame(printer_id)
        if self._states.get(printer_id) is not state:
            return
        if not frame:
            self._no_verdict(printer_id, f"Failed to capture snapshot for printer {printer_id}")
            return

        external_url = settings.get("external_url") or ""
        if not external_url:
            self._no_verdict(
                printer_id,
                "external_url (External URL) setting is empty — Obico's ML API needs a reachable URL to fetch the snapshot from. "
                "Set Settings → General → External URL.",
            )
            return

        nonce = await stash_frame(frame)
        snapshot_url = f"{external_url}/api/v1/obico/cached-frame/{nonce}"
        ml_url = f"{settings['ml_url']}/p/"

        try:
            async with httpx.AsyncClient(timeout=DETECTION_TIMEOUT) as client:
                resp = await client.get(
                    ml_url,
                    params={"img": snapshot_url},
                    headers=auth_headers(settings.get("ml_token")),
                )
                if self._states.get(printer_id) is not state:
                    return
                if resp.status_code == 401:
                    reason = (
                        "Obico ML API rejected the token (401). Set Settings > Failure Detection > "
                        "ML API Token to the ML_API_TOKEN the server runs with, or clear ML_API_TOKEN "
                        "on the server."
                    )
                    self._no_verdict(printer_id, reason)
                    return
                resp.raise_for_status()
                payload = resp.json()
        except Exception as e:
            if self._states.get(printer_id) is not state:
                return
            detail = str(e) or type(e).__name__
            self._no_verdict(printer_id, f"ML API call failed for printer {printer_id}: {detail}")
            return

        if getattr(status, "state", None) != "RUNNING" or self._is_new_print(printer_id, *self._print_identity(status)):
            return
        detections = payload.get("detections") if isinstance(payload, dict) else None
        current_p = score_from_detections(detections)
        if current_p is None:
            self._no_verdict(printer_id, f"ML API returned no usable scores for printer {printer_id}")
            return
        reading = state.update(current_p)
        score = max(0.0, reading.score)
        verdict = classify(reading, settings["sensitivity"])
        self._last_class[printer_id] = verdict
        # A successful capture + ML call clears any transient error from previous
        # polls (typical case: cold-start RTSP timeout on first frame after startup,
        # followed by healthy polls that otherwise leave the banner stuck in the UI).
        self._errors.pop(printer_id, None)
        self._last_error = None

        # Log every non-safe sample — safe samples would flood history
        if verdict != "safe" or detections:
            self._history.appendleft(
                {
                    "printer_id": printer_id,
                    "task_name": task_name,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "current_p": round(current_p, 4),
                    "score": round(score, 4),
                    "class": verdict,
                    "detections": len(detections),
                }
            )

        if triggers_action(verdict, settings["action"]) and not self._action_fired.get(printer_id):
            self._action_fired[printer_id] = True
            await self._dispatch_action(printer_id, settings["action"], task_name, score, frame)

    async def _dispatch_action(
        self, printer_id: int, action: str, task_name: str, score: float, frame: bytes | None = None
    ):
        from backend.app.services.obico_actions import execute_action

        logger.warning(
            "Obico: failure detected on printer %s (task=%r score=%.3f) — action=%s",
            printer_id,
            task_name,
            score,
            action,
        )
        try:
            await execute_action(printer_id, action, task_name, score, frame)
        except Exception as e:
            self._last_error = f"Action dispatch failed: {e or type(e).__name__}"
            logger.error(self._last_error)

    # ---- queries ----

    def get_per_printer(self) -> dict:
        """Return honest live states for printers with an active monitored print."""
        result = {}
        for printer_id, state in self._states.items():
            error = self._errors.get(printer_id)
            result[printer_id] = {
                "class": "error" if error else self._last_class.get(printer_id, "unknown"),
                "frame_count": state.frame_count,
                "score": round(max(0.0, state.last.score), 4),
                "error": error,
            }
        return result

    def get_status(self, sensitivity: str = "medium") -> dict:
        # Report the thresholds for the configured sensitivity, not a hardcoded
        # "medium" — otherwise the Status panel always shows the medium row
        # regardless of the user's selection (#1469). thresholds() falls back
        # to the medium multiplier for any unrecognized value.
        low, high = thresholds(sensitivity)
        return {
            "is_running": self._task is not None and not self._task.done(),
            "last_error": self._last_error,
            "per_printer": self.get_per_printer(),
            "thresholds": {"low": low, "high": high, "pause": high * ESCALATING_FACTOR},
            "history": list(self._history),
        }

    async def test_connection(self, url: str, token: str = "") -> dict:
        """Ping the ML API health endpoint and verify token acceptance."""
        from backend.app.api.routes._url_safety import assert_safe_lan_service_url

        try:
            assert_safe_lan_service_url(url, label="Obico ML URL")
        except ValueError as exc:
            return {"ok": False, "status_code": None, "body": None, "error": str(exc), "auth_ok": None}

        base = url.rstrip("/")
        headers = auth_headers(token)
        try:
            async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
                resp = await client.get(f"{base}/hc/", headers=headers)
                body = resp.text.strip()
                healthy = resp.status_code == 200 and body.lower() == "ok"
                if not healthy:
                    return {
                        "ok": False,
                        "status_code": resp.status_code,
                        "body": body,
                        "error": None,
                        "auth_ok": None,
                    }
                try:
                    probe = await client.get(f"{base}/p/", headers=headers)
                    auth_ok: bool | None = probe.status_code != 401
                except Exception:
                    auth_ok = None
        except Exception as e:
            return {
                "ok": False,
                "status_code": None,
                "body": None,
                "error": str(e) or type(e).__name__,
                "auth_ok": None,
            }

        if auth_ok is False:
            return {
                "ok": False,
                "status_code": 401,
                "body": body,
                "error": (
                    "The ML API is reachable but rejected the token. It runs with ML_API_TOKEN set; "
                    "enter that value as the ML API Token, or clear ML_API_TOKEN on the server."
                ),
                "auth_ok": False,
            }
        return {"ok": True, "status_code": resp.status_code, "body": body, "error": None, "auth_ok": auth_ok}


obico_detection_service = ObicoDetectionService()
