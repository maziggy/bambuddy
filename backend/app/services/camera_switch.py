"""When each printer's live view last changed camera (#3870).

One stream feeds every viewer, and a switch (from Bambuddy, Studio, Handy or
the screen) changes its picture in place. Frames buffered before the switch
show the old camera, and a long-running ffmpeg can keep repeating the old
picture for ~20 s after it (RTP timestamps jump). Readers drop frames older
than the switch; the stream loop restarts ffmpeg when it sees one.
Kept free of route imports so the MQTT side can note switches.
"""

import time

_switched_at: dict[int, float] = {}


def note_switch(printer_id: int, at: float | None = None) -> None:
    _switched_at[printer_id] = time.time() if at is None else at


def switched_at(printer_id: int) -> float | None:
    return _switched_at.get(printer_id)


def is_stale(printer_id: int, frame_time: float | None) -> bool:
    """Whether a frame captured at ``frame_time`` predates the last switch."""
    at = _switched_at.get(printer_id)
    return at is not None and (frame_time is None or frame_time < at)


def forget(printer_id: int) -> None:
    _switched_at.pop(printer_id, None)


def reset() -> None:
    """Forget every switch (tests: printer ids repeat across test databases)."""
    _switched_at.clear()
