"""Keep AMS weight estimates off while completed prints are being charged.

Also decides whether the AMS remain% delta may be booked at all at the end of a
print — the second reading of consumption, next to the 3MF's own estimate.
"""

from __future__ import annotations

from asyncio import Lock
from functools import wraps
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from backend.app.services.usage_tracker import PrintSession

_completing: dict[int, int] = {}
_outcome_locks: WeakValueDictionary[int, Lock] = WeakValueDictionary()


def printer_outcome_lock(printer_id: int) -> Lock:
    # Serialize the start of completion processing with manual closure.
    return _outcome_locks.setdefault(printer_id, Lock())


def printer_is_charging(printer_id: int) -> bool:
    from backend.app.services.usage_tracker import _active_sessions

    return printer_id in _active_sessions or bool(_completing.get(printer_id))


def hold_completion_charges(callback):
    @wraps(callback)
    async def complete(printer_id, data):
        # Reference counts also cover overlapping completions and a new start
        # arriving while an earlier completion is still awaiting its writes.
        async with printer_outcome_lock(printer_id):
            _completing[printer_id] = _completing.get(printer_id, 0) + 1
        try:
            return await callback(printer_id, data)
        finally:
            remaining = _completing[printer_id] - 1
            if remaining:
                _completing[printer_id] = remaining
            else:
                _completing.pop(printer_id, None)

    return complete


def is_completing(printer_id: int) -> bool:
    return bool(_completing.get(printer_id))


def stopped_before_the_first_layer(status: str, data: dict) -> bool:
    """True when a print ended without ever laying down a layer (#627).

    A stop during preparation — pre-heat, bed levelling, filament load — never
    feeds a tray, but it leaves the AMS reading at whatever the tray held when the
    print started. The remain% fallback reads that reading at completion and books
    the drop as filament, so a print that failed during a heating cycle charges a
    whole spool. Nothing was extruded, so nothing is charged.
    """
    # "aborted" is what ``bambu_mqtt`` reports when a print is stopped at the
    # printer rather than in PrintOps, and only the PrintOps path rewrites it to
    # "cancelled" (``main.on_print_complete``); "stopped" arrives as itself. All
    # four mean the same thing here: the run ended without a layer.
    if status not in ("failed", "cancelled", "aborted", "stopped"):
        return False
    # A reconciled run whose outcome could not be read carries no progress fields at
    # all (``print_reconciliation.reconciliation_payload`` omits them for
    # ``aborted``). Absent telemetry is not a measured zero: those runs keep the
    # remain% reading, which is their only accounting when there is no 3MF.
    if data.get("_reconciled"):
        return False
    if "last_layer_num" not in data and "last_progress" not in data:
        return False
    try:
        layers = int(data.get("last_layer_num") or 0)
        progress = float(data.get("last_progress") or 0.0)
    except (TypeError, ValueError):
        return False
    return layers == 0 and progress <= 0.0


def read_remain_delta(session: PrintSession | None, status: str, data: dict, ams_mapping: list[int] | None) -> bool:
    """Whether the completion may book an AMS remain% delta for this session.

    False when there is no session or nothing was recorded at the start, when every
    slot was explicitly unfed, or when the print never reached its first layer.
    """
    if session is None or not session.tray_remain_start:
        return False
    if ams_mapping and all(tray == -1 for tray in ams_mapping):
        return False
    return not stopped_before_the_first_layer(status, data)
