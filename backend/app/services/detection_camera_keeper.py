"""Put the live view back on the detection camera when nobody watches (#3870).

Failure detection pauses while a two-camera printer shows the other camera.
Someone who switches to it (in Bambuddy, Studio, Handy or Home Assistant) to
look, then walks away, would leave the rest of the print unwatched. With the
per-printer opt-in (``detection_camera_at_print_start``, which also switches
at print start, see ``_switch_to_detection_camera`` in main), the view goes
back to the detection camera once the other camera has been live for
``GRACE_SECONDS`` with no Bambuddy viewer: nobody on the printer's stream and
no snapshot asked for in ``SNAPSHOT_VIEWER_SECONDS`` (a Cam Wall tile in
snapshot mode, Home Assistant).

Bambuddy cannot see viewers in Bambu Studio or Handy: someone watching there
gets switched back too. That is accepted; the opt-in's help text says so.
"""

import asyncio
import logging
import time
from collections.abc import Callable

from sqlalchemy import select

from backend.app.core.database import async_session
from backend.app.models.printer import Printer
from backend.app.services import camera_switch
from backend.app.services.camera_fanout import get_subscriber_count
from backend.app.services.printer_manager import printer_manager
from backend.app.utils.print_jobs import is_internal_printer_job
from backend.app.utils.printer_cameras import CHAMBER, camera_id, live_camera_for

logger = logging.getLogger(__name__)

# How long the other camera stays live, with nobody watching in Bambuddy,
# before the view goes back. Also the wait before retrying a failed switch.
GRACE_SECONDS = 60.0
CHECK_INTERVAL = 10.0
CONFIRM_TIMEOUT = 5.0
# A snapshot this recent is someone watching: twice the Cam Wall's longest
# snapshot interval (60 s), so a slow wall is never caught between two.
SNAPSHOT_VIEWER_SECONDS = 120.0

# Not PAUSE: a paused print may be someone inspecting it, and the plate
# check's pause (objects on the plate) leaves the view alone as at print start.
_PRINTING = ("RUNNING", "PREPARE")


async def detection_watches() -> Callable[[int], bool]:
    """Whether an active failure-detection provider monitors a printer.

    The providers' own settings, read as their status routes read them. Also
    the print-start switch's rule (``_switch_to_detection_camera`` in main):
    a printer no provider watches has nothing to keep the camera live for.
    """
    from backend.app.services.obico_detection import obico_detection_service
    from backend.app.services.octoeverywhere_detection import octoeverywhere_detection_service

    obico = await obico_detection_service._load_settings()
    octo = await octoeverywhere_detection_service._load_settings()
    active = [
        settings["enabled_printers"]
        for settings, configured in ((obico, obico["ml_url"]), (octo, octo["api_key"]))
        if settings["enabled"] and configured
    ]

    def watches(printer_id: int) -> bool:
        # None = every printer is monitored
        return any(printers is None or printer_id in printers for printers in active)

    return watches


async def _load_printers(printer_ids: list[int]) -> dict[int, Printer]:
    async with async_session() as db:
        result = await db.execute(select(Printer).where(Printer.id.in_(printer_ids)))
        return {printer.id: printer for printer in result.scalars().all()}


class DetectionCameraKeeper:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        # printer_id -> when the other camera was live with nobody watching
        # since, or when the last switch was tried
        self._since: dict[int, float] = {}
        # printer_id -> (gcode file, subtask name) of a print that started as
        # a user's print. Print start also counts a print Bambuddy dispatched
        # as one whatever it is called, which takes a query; this remembers
        # its answer so the keeper's memory-only check agrees with it.
        self._user_prints: dict[int, tuple[str | None, str | None]] = {}
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self._since.clear()
        self._user_prints.clear()

    def forget_printer(self, printer_id: int) -> None:
        self._since.pop(printer_id, None)
        self._user_prints.pop(printer_id, None)

    def note_user_print(self, printer_id: int) -> None:
        """Print start: the printer's current print is a user's print."""
        state = printer_manager.get_status(printer_id)
        if state is not None:
            self._user_prints[printer_id] = (state.gcode_file, state.subtask_name)

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[DETECTION CAMERA] Check failed", exc_info=True)
            await asyncio.sleep(CHECK_INTERVAL)

    def _unwatched_on_a_camera(self) -> dict[int, str]:
        """Printing two-camera printers with no Bambuddy viewer: their live camera.

        From memory only, so a printer not printing costs no query. Viewers are
        the live stream's subscribers and snapshot pollers (a snapshot-mode
        Cam Wall tile); a one-off capture is not one.
        """
        from backend.app.api.routes.camera import seconds_since_snapshot

        found: dict[int, str] = {}
        for printer_id, state in printer_manager.get_all_statuses().items():
            if not state.connected or state.state not in _PRINTING:
                continue
            # The printer's own jobs keep their view, as at print start. A name
            # that looks internal on a print start counted as a user's print
            # (dispatched by Bambuddy) is still a user's print.
            user_print = self._user_prints.get(printer_id) == (state.gcode_file, state.subtask_name)
            if is_internal_printer_job(state.gcode_file, state.subtask_name) and not user_print:
                continue
            live = live_camera_for(state)
            # The built-in camera's broadcaster key (routes/camera.py); an
            # external camera is ruled out per printer below.
            if live is None or get_subscriber_count(f"printer-{printer_id}") > 0:
                continue
            snapshot_age = seconds_since_snapshot(printer_id)
            if snapshot_age is not None and snapshot_age < SNAPSHOT_VIEWER_SECONDS:
                continue
            found[printer_id] = live
        return found

    async def tick(self) -> None:
        now = self._clock()
        candidates = self._unwatched_on_a_camera()
        for printer_id in self._since.keys() - candidates.keys():
            del self._since[printer_id]
        if not candidates:
            return

        printers = await _load_printers(list(candidates))
        watches = await detection_watches()

        for printer_id, live in candidates.items():
            printer = printers.get(printer_id)
            if printer is None:
                self._since.pop(printer_id, None)
                continue
            wanted = printer.detection_camera or CHAMBER
            if (
                printer.detection_camera_at_print_start is not True
                # The live view's rule for an external camera, as at print start
                or (printer.external_camera_enabled and printer.external_camera_url)
                or not watches(printer_id)
                or live == wanted
            ):
                self._since.pop(printer_id, None)
                continue
            since = self._since.setdefault(printer_id, now)
            if now - since < GRACE_SECONDS:
                continue
            # Once per grace window, whatever the outcome: a failed switch is
            # tried again only after another one.
            self._since[printer_id] = now
            await self._switch_back(printer_id, live, wanted)

    async def _switch_back(self, printer_id: int, live: str, wanted: str) -> None:
        client = printer_manager.get_client(printer_id)
        target = camera_id(wanted)
        if client is None or target is None or target not in client.state.liveview_cameras:
            return
        outcome = await camera_switch.switch_and_confirm(printer_id, client, target, CONFIRM_TIMEOUT)
        if outcome == "confirmed":
            logger.info(
                "[DETECTION CAMERA] Printer %s: switched back to %s for failure detection (nobody watching)",
                printer_id,
                wanted,
            )
        else:
            logger.info(
                "[DETECTION CAMERA] Printer %s: switch from %s back to %s %s; retrying in %d s",
                printer_id,
                live,
                wanted,
                {"not_sent": "could not be sent", "disconnected": "stopped: the printer disconnected"}.get(
                    outcome, "was not confirmed"
                ),
                GRACE_SECONDS,
            )


detection_camera_keeper = DetectionCameraKeeper()
