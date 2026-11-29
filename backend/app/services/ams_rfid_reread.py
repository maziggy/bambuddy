"""Re-read the AMS slots holding a spool the AMS has not read (#3131).

A spool put into the AMS during a print is noticed (its ``tray_exist_bits`` bit
is set) but its tag is not read: the AMS can't move filament mid-print and does
not catch up afterwards. Its ``tray_read_done_bits`` bit stays clear until
something asks for a read, which is what the queue does before a job starts
when ``queue_reread_unidentified_spools`` is on.

Only the firmware's bits decide which slots are read. A slot the AMS has read
and found nothing on (a spool without a tag) is read-done and left alone, so
the AMS never moves for a spool it cannot identify.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from backend.app.utils.tray_ids import tray_flag_bit, unit_ams_type

logger = logging.getLogger(__name__)

# Bounds of one pre-dispatch read: per slot, overall and how many slots.
SLOT_TIMEOUT_SECONDS = 25.0
OVERALL_TIMEOUT_SECONDS = 120.0
MAX_SLOTS = 8
_POLL_SECONDS = 0.5


def _as_int(value: object) -> int | None:
    """A unit or tray id as an int; the printer sends them as strings."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _bit_set(mask: int | None, bit: int) -> bool:
    return mask is not None and bool((mask >> bit) & 1)


def unread_slots(state) -> list[tuple[int, int]]:
    """The (ams_id, slot) pairs holding a spool the AMS has not read, in AMS order.

    Present (``tray_exist_bits``), not read (``tray_read_done_bits``) and not
    being read now (``tray_reading_bits``). Nothing when the printer has not
    reported the masks: without them there is no telling an unread slot apart.
    """
    if state is None or state.tray_exist_bits is None or state.tray_read_done_bits is None:
        return []
    units = (state.raw_data or {}).get("ams")
    if not isinstance(units, list):
        return []
    found: list[tuple[int, int]] = []
    for unit in units:
        if not isinstance(unit, dict):
            continue
        ams_id = _as_int(unit.get("id"))
        if ams_id is None:
            continue
        kind = unit_ams_type(ams_id, unit.get("info"))
        for tray in unit.get("tray") or []:
            if not isinstance(tray, dict):
                continue
            slot = _as_int(tray.get("id"))
            if slot is None:
                continue
            bit = tray_flag_bit(ams_id, slot, kind)
            if bit is None or bit < 0:
                continue
            if (
                _bit_set(state.tray_exist_bits, bit)
                and not _bit_set(state.tray_read_done_bits, bit)
                and not _bit_set(state.tray_reading_bits, bit)
            ):
                found.append((ams_id, slot))
    return found


def _slot_settled(state, ams_id: int, slot: int, kind) -> bool:
    """Whether a slot is read, or no longer holds a spool, so there is nothing to wait for."""
    bit = tray_flag_bit(ams_id, slot, kind)
    if bit is None or bit < 0:
        return True
    if not _bit_set(state.tray_exist_bits, bit):
        return True
    return _bit_set(state.tray_read_done_bits, bit) and not _bit_set(state.tray_reading_bits, bit)


@dataclass
class RereadResult:
    """What one pre-dispatch read did, for the log line."""

    read: int = 0
    timed_out: int = 0
    # The slots the printer accepted a read for.
    sent: list[tuple[int, int]] = field(default_factory=list)
    refused: str | None = None
    stopped: str | None = None


async def reread_slots(
    client,
    slots: list[tuple[int, int]],
    *,
    is_printing: Callable[[], bool],
    on_read: Callable[[int, int], None] | None = None,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    slot_timeout: float = SLOT_TIMEOUT_SECONDS,
    overall_timeout: float = OVERALL_TIMEOUT_SECONDS,
) -> RereadResult:
    """Ask the AMS to read ``slots`` one at a time and wait for each to be read.

    Uses ``ams_refresh_tray``, the command behind the slot's Re-read RFID
    button, with its refusals: with filament loaded nothing is tried. Stops when
    the printer disconnects or starts printing, or when ``overall_timeout`` is
    up. ``on_read`` is called for each slot the AMS read, for the K-profile.
    """
    result = RereadResult()
    deadline = clock() + overall_timeout
    for ams_id, slot in slots[:MAX_SLOTS]:
        if not client.state.connected:
            result.stopped = "printer disconnected"
            break
        if is_printing():
            result.stopped = "printer started printing"
            break
        if clock() >= deadline:
            result.stopped = "out of time"
            break
        ok, message = await client.ams_refresh_tray(ams_id, slot)
        if not ok:
            # Filament loaded or the printer refused: the next slot would be
            # refused the same way.
            result.refused = message
            break
        result.sent.append((ams_id, slot))
        kind = unit_ams_type(ams_id, _unit_info(client.state, ams_id))
        # Give the AMS a moment to start: right after the command the slot still
        # reads as it did, not read and not being read.
        await sleep(_POLL_SECONDS)
        slot_deadline = min(clock() + slot_timeout, deadline)
        while not _slot_settled(client.state, ams_id, slot, kind):
            if clock() >= slot_deadline or not client.state.connected or is_printing():
                break
            await sleep(_POLL_SECONDS)
        if _slot_settled(client.state, ams_id, slot, kind):
            result.read += 1
            if on_read is not None:
                on_read(ams_id, slot)
        else:
            result.timed_out += 1
    return result


def _unit_info(state, ams_id: int) -> object:
    for unit in (state.raw_data or {}).get("ams") or []:
        if isinstance(unit, dict) and str(unit.get("id")) == str(ams_id):
            return unit.get("info")
    return None
