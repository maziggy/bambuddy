"""When each printer's live view last changed camera (#3870).

One stream feeds every viewer, and a switch (from Bambuddy, Studio, Handy or
the screen) changes its picture in place. Frames buffered before the switch
show the old camera, and a long-running ffmpeg can keep repeating the old
picture for ~20 s after it (RTP timestamps jump). Readers drop frames older
than the switch; the stream loop restarts ffmpeg when it sees one.
All these times are time.monotonic(): a wall clock stepping back after a
switch (NTP on a Pi or VM) would make every new frame look older than it.
Kept free of route imports so the MQTT side can note switches.
"""

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from backend.app.services.bambu_mqtt import BambuMQTTClient

_switched_at: dict[int, float] = {}
# The camera each printer last reported. Kept here, not in the MQTT client: a
# reconnect builds a new client, and a switch made meanwhile would look like
# its first report.
_reported_camera: dict[int, int] = {}
# One switch at a time per printer (see switch_and_confirm).
_locks: dict[int, asyncio.Lock] = {}


def note_report(printer_id: int, camera: int) -> None:
    """Record the camera a report shows live, and the switch if it changed.

    The first one is not a switch: nothing was streaming from another camera.
    """
    previous = _reported_camera.get(printer_id)
    _reported_camera[printer_id] = camera
    if previous is not None and previous != camera:
        note_switch(printer_id)


def note_switch(printer_id: int, at: float | None = None) -> None:
    _switched_at[printer_id] = time.monotonic() if at is None else at


def switched_at(printer_id: int) -> float | None:
    return _switched_at.get(printer_id)


def is_stale(printer_id: int, frame_time: float | None) -> bool:
    """Whether a frame captured at ``frame_time`` (monotonic) predates the last switch."""
    at = _switched_at.get(printer_id)
    return at is not None and (frame_time is None or frame_time < at)


def watch_capture(printer_id: int, ip_address: str) -> Callable[[], bool]:
    """Call before a capture; the result says whether its picture may show another camera.

    True when the live view switched since, or when the capture joined one
    already running for this printer (they are shared) that started before the
    last switch.
    """
    from backend.app.services.camera import capture_in_flight_since

    mark = switched_at(printer_id)
    joined_at = capture_in_flight_since(ip_address)
    joined_stale = joined_at is not None and is_stale(printer_id, joined_at)
    return lambda: joined_stale or switched_at(printer_id) != mark


def forget(printer_id: int) -> None:
    _switched_at.pop(printer_id, None)
    _reported_camera.pop(printer_id, None)
    _locks.pop(printer_id, None)


def reset() -> None:
    """Forget every switch (tests: printer ids repeat across test databases)."""
    _switched_at.clear()
    _reported_camera.clear()
    _locks.clear()


async def switch_and_confirm(
    printer_id: int, client: "BambuMQTTClient", target: int, timeout: float
) -> Literal["confirmed", "not_sent", "timeout", "disconnected"]:
    """Send a live-view switch and wait for the printer's report to confirm it.

    Shared by the switch route and the detection camera keeper (#3870). A
    printer that drops off mid-wait is "disconnected" at once, not a timeout:
    "busy, try again" would be wrong while it is gone.

    One at a time per printer: until the first switch shows in the report, a
    request for the camera still live would read as done and be lost.
    """
    async with _locks.setdefault(printer_id, asyncio.Lock()):
        return await _switch_and_confirm(printer_id, client, target, timeout)


async def _switch_and_confirm(
    printer_id: int, client: "BambuMQTTClient", target: int, timeout: float
) -> Literal["confirmed", "not_sent", "timeout", "disconnected"]:
    if client.state.liveview_camera == target:
        return "confirmed"
    sent_at = time.monotonic()
    if not client.set_liveview_camera(target):
        return "not_sent"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while client.state.liveview_camera != target:
        if not client.state.connected:
            return "disconnected"
        if loop.time() > deadline:
            return "timeout"
        await asyncio.sleep(0.1)
    # The MQTT callback normally records the switch on the confirming report.
    # Recording it again here, after a stream already restarted on the first
    # record, would restart it a second time. Only when the callback did not
    # (it skips a printer's first report, whose previous camera is unknown).
    noted = switched_at(printer_id)
    if noted is None or noted < sent_at:
        note_switch(printer_id)
    return "confirmed"
