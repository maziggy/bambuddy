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
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from backend.app.services.bambu_mqtt import BambuMQTTClient

_switched_at: dict[int, float] = {}


def note_switch(printer_id: int, at: float | None = None) -> None:
    _switched_at[printer_id] = time.monotonic() if at is None else at


def switched_at(printer_id: int) -> float | None:
    return _switched_at.get(printer_id)


def is_stale(printer_id: int, frame_time: float | None) -> bool:
    """Whether a frame captured at ``frame_time`` (monotonic) predates the last switch."""
    at = _switched_at.get(printer_id)
    return at is not None and (frame_time is None or frame_time < at)


def forget(printer_id: int) -> None:
    _switched_at.pop(printer_id, None)


def reset() -> None:
    """Forget every switch (tests: printer ids repeat across test databases)."""
    _switched_at.clear()


async def switch_and_confirm(
    printer_id: int, client: "BambuMQTTClient", target: int, timeout: float
) -> Literal["confirmed", "not_sent", "timeout", "disconnected"]:
    """Send a live-view switch and wait for the printer's report to confirm it.

    Shared by the switch route and the detection camera keeper (#3870). A
    printer that drops off mid-wait is "disconnected" at once, not a timeout:
    "busy, try again" would be wrong while it is gone.
    """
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
