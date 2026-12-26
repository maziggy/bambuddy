"""Shared camera capture for AI failure detection providers."""

import logging
from collections.abc import Callable

from backend.app.core.database import async_session
from backend.app.models.printer import Printer
from backend.app.services import camera_switch
from backend.app.services.printer_manager import printer_manager
from backend.app.utils.printer_cameras import CHAMBER, live_camera_for

logger = logging.getLogger(__name__)

CAMERA_NOT_LIVE = "camera_not_live"
# The view of a frame from an external camera, beside "chamber" and "birdseye".
EXTERNAL = "external"


class CameraNotLiveError(Exception):
    """The live view shows another camera than the one detection reads (#3870).

    Detection never switches cameras itself (the switch is global and would
    flicker every viewer's picture), so it waits until the camera is back.
    """

    code = CAMERA_NOT_LIVE

    def __init__(self, wanted: str, live: str):
        self.wanted = wanted
        self.live = live
        super().__init__(
            f"Detection reads the {wanted} camera, but the {live} camera is live. "
            f"It resumes when the {wanted} camera is live again."
        )


def _check_live_camera(printer, printer_id: int) -> str:
    """The built-in camera a frame now shows; raises if it is not detection's.

    With no live camera to compare (one camera, or not yet reported), the
    camera detection is set to: an unreported live camera must not bind the
    print to the other camera's baseline (#3870).
    """
    state = printer_manager.get_status(printer_id)
    live = live_camera_for(state)
    wanted = printer.detection_camera or CHAMBER
    if live is not None and live != wanted:
        raise CameraNotLiveError(wanted, live)
    return live or wanted


async def capture_detection_frame(
    printer_id: int,
    *,
    session_factory=async_session,
    timeout: int = 20,
    on_view: Callable[[str], None] | None = None,
) -> bytes | None:
    """Capture a JPEG, sharing live camera buffers to avoid competing readers.

    ``on_view`` is told which view the frame shows ("chamber", "birdseye" or
    "external") before the capture: detection keeps its long-term state per
    view, so a change of camera starts it over (#3870).
    """
    # Late import to avoid cycles at module load time
    from backend.app.services.camera import capture_camera_frame_bytes
    from backend.app.services.external_camera import capture_frame as capture_external_frame

    async with session_factory() as db:
        printer = await db.get(Printer, printer_id)
    if printer is None:
        raise ValueError(f"Printer {printer_id} not found")

    if printer.external_camera_enabled and printer.external_camera_url:
        if on_view:
            on_view(EXTERNAL)
        # Same rule as the built-in branch below, which this used to skip:
        # an external camera is single-reader too, so polling while a viewer
        # is attached just fails (#2707).
        from backend.app.api.routes.camera import live_frame_for_capture

        defer, buffered = live_frame_for_capture(printer_id)
        if defer:
            if buffered:
                return buffered
            logger.info(
                "AI failure detection: viewer attached for printer %s but buffer empty; "
                "skipping this poll to avoid competing camera handle (#2707)",
                printer_id,
            )
            return None
        return await capture_external_frame(
            printer.external_camera_url,
            printer.external_camera_type or "",
            timeout=timeout,
            snapshot_url=printer.external_camera_snapshot_url,
        )

    # Built-in camera only: an external one is unaffected by the live-view switch.
    view = _check_live_camera(printer, printer_id)
    if on_view:
        on_view(view)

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
    from backend.app.api.routes.camera import wait_for_live_frame

    # The capture takes seconds: a live-view switch in that time (Studio, Handy)
    # would hand back the other camera's picture under this view's name, scored
    # against and added to the wrong baseline. Skip the poll.
    shows_other_camera = camera_switch.watch_capture(printer_id, printer.ip_address)
    # No wait for a frame: printers are polled one after another, so waiting on
    # this one delays every printer after it, and the next poll tries again.
    defer, frame = await wait_for_live_frame(printer_id, timeout=0)
    if defer and not frame:
        logger.info(
            "AI failure detection: viewer attached for printer %s but buffer empty; skipping this poll to avoid competing camera socket (#1348)",
            printer_id,
        )
        return None

    if not defer:
        frame = await capture_camera_frame_bytes(
            ip_address=printer.ip_address,
            access_code=printer.access_code,
            model=printer.model,
            timeout=timeout,
        )
    if frame is not None and shows_other_camera():
        logger.info(
            "AI failure detection: live view changed camera during the capture for printer %s; skipping this poll",
            printer_id,
        )
        return None
    return frame
