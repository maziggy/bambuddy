"""Record on each spool when it was last dried (#2863).

An AMS drying cycle dries every spool in that unit, but the AMS humidity only
describes the unit, so once a spool is moved the fact is lost. When a cycle
ends, every spool assigned to a slot of that AMS is stamped with the time, the
target temperature and the hours it actually ran, in whichever inventory holds
the slot assignments. A rack AMS (AMS 3H) dries only the two slots of its
drying zone, so there only the spools in those slots are stamped (#3891).

A spool in a rack AMS slot can have its filament fed through the hotend's
bypass inlet (soft TPU on the H3C). The printer then reports the slot empty and
the filament on that hotend's external input, and the spool is assigned to the
input (ams_id 255), not the slot (#3892). When the cycle ends, a drying-zone
slot the printer's live status still reports physically empty, with that
input loaded, also stamps the spool assigned to the input: the same rule the
drying plan dries it by (``drying_plan.bypass_trays``). An input fed from a
spool holder outside the AMS while the slot is empty would read the same, so
the input has to be loaded right then, not merely assigned. Without a live
status no input spool is stamped. A slot that has a spool of its own keeps it:
the input's spool is then somewhere else.

A cycle counts when it ran at least ``DRIED_MIN_FRACTION`` of its length. One
stopped a few minutes in, by the user, the firmware or a print taking
priority, has not dried anything and must not overwrite an earlier, real
drying.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes._spoolman_helpers import (
    BAMBU_LAST_DRIED_AT_KEY,
    BAMBU_LAST_DRIED_HOURS_KEY,
    BAMBU_LAST_DRIED_TEMP_KEY,
)
from backend.app.services.bambu_mqtt import DryingCycleEnd
from backend.app.utils.local_time import utcnow_naive
from backend.app.utils.tray_ids import EXTERNAL_AMS_ID, external_hotend, external_slot_index

logger = logging.getLogger(__name__)

# Share of a cycle's length that must have run for its spools to count as dried.
DRIED_MIN_FRACTION = 0.5

# A cycle that runs to term ends with its countdown all but exhausted; the last
# dry_time seen can trail by a push or two. Same margin the MQTT client uses to
# tell a finished cycle from an aborted one.
RAN_TO_TERM_MINUTES = 5


@dataclass(frozen=True)
class DryingRecord:
    temp: int | None
    hours: float | None


def ran_to_term(cycle: DryingCycleEnd) -> bool:
    """Shared completion rule for spool records and notifications (#3714)."""
    return not cycle.interrupted and cycle.remaining_minutes <= RAN_TO_TERM_MINUTES


def drying_record(cycle: DryingCycleEnd) -> DryingRecord | None:
    """What a finished cycle says about its spools, or None when it does not count.

    The cycle's length is the requested duration when Bambuddy started it, else
    the highest countdown seen. When the start was not watched and nothing was
    requested, that peak understates the length, so the elapsed share is a
    lower bound and the hours are left unknown rather than understated. A cycle
    that ran to term counts either way.
    """
    requested = (cycle.target_hours or 0) * 60
    length = max(cycle.peak_minutes, requested)
    elapsed = max(0, length - cycle.remaining_minutes)
    if not ran_to_term(cycle) and (length <= 0 or elapsed / length < DRIED_MIN_FRACTION):
        return None
    length_known = cycle.start_seen or requested > 0
    hours = round(elapsed / 60, 1) if length_known and elapsed > 0 else None
    return DryingRecord(temp=cycle.target_temp, hours=hours)


def _bypass_fed_slots(printer_id: int, cycle: DryingCycleEnd) -> tuple[int, ...]:
    """The dried slots whose filament the printer's live status shows fed through the hotend's bypass inlet.

    ``bypass_trays`` decides, as for the drying plan: the slot physically
    empty, the external input feeding its hotend loaded. Only a rack AMS
    (``cycle.slots`` set) has per-hotend inputs.
    """
    if not cycle.slots:
        return ()
    from backend.app.services.drying_plan import bypass_trays
    from backend.app.services.drying_preflight import find_ams_unit
    from backend.app.services.printer_manager import printer_manager

    state = printer_manager.get_status(printer_id)
    unit = find_ams_unit(state, cycle.ams_id)
    if state is None or unit is None:
        logger.info(
            "Printer %d AMS %d: no live status at the end of drying, so no spool fed through a bypass inlet is marked",
            printer_id,
            cycle.ams_id,
        )
        return ()
    fed = bypass_trays(unit, state.raw_data.get("vt_tray"))
    return tuple(slot for slot in cycle.slots if slot in fed)


def _bypass_inputs(bypass_slots: tuple[int, ...], assigned_slots: set[int]) -> tuple[int, ...]:
    """The external inputs (as stored, ams_id 255) feeding the bypass-fed slots that have no spool assigned.

    Rack AMS slot ``k`` feeds hotend ``k``, which external input ``255 - k``
    also feeds (``external_hotend`` is its own inverse).
    """
    return tuple(external_slot_index(external_hotend(slot)) for slot in bypass_slots if slot not in assigned_slots)


async def _spoolman_spool_ids(
    db: AsyncSession,
    printer_id: int,
    ams_id: int,
    slots: tuple[int, ...] | None = None,
    bypass_slots: tuple[int, ...] = (),
) -> list[int]:
    from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

    def assigned(unit: int, trays: tuple[int, ...] | None):
        query = select(SpoolmanSlotAssignment.tray_id, SpoolmanSlotAssignment.spoolman_spool_id).where(
            SpoolmanSlotAssignment.printer_id == printer_id,
            SpoolmanSlotAssignment.ams_id == unit,
        )
        return query.where(SpoolmanSlotAssignment.tray_id.in_(trays)) if trays is not None else query

    rows = list((await db.execute(assigned(ams_id, slots))).all())
    # Spoolman holds external inputs' assignments like any slot's (ams_id 255),
    # and keeps them while the input reports filament, as a bypass-fed one does.
    inputs = _bypass_inputs(bypass_slots, {tray_id for tray_id, _ in rows})
    if inputs:
        rows += (await db.execute(assigned(EXTERNAL_AMS_ID, inputs))).all()
    return sorted({spool_id for _, spool_id in rows})


async def _stamp_internal(
    db: AsyncSession,
    printer_id: int,
    ams_id: int,
    record: DryingRecord,
    slots: tuple[int, ...] | None = None,
    bypass_slots: tuple[int, ...] = (),
) -> int:
    from backend.app.models.spool import Spool
    from backend.app.models.spool_assignment import SpoolAssignment

    def assigned(unit: int, trays: tuple[int, ...] | None):
        query = (
            select(SpoolAssignment.tray_id, Spool)
            .join(Spool, SpoolAssignment.spool_id == Spool.id)
            .where(SpoolAssignment.printer_id == printer_id, SpoolAssignment.ams_id == unit)
        )
        return query.where(SpoolAssignment.tray_id.in_(trays)) if trays is not None else query

    rows = list((await db.execute(assigned(ams_id, slots))).unique().all())
    inputs = _bypass_inputs(bypass_slots, {tray_id for tray_id, _ in rows})
    if inputs:
        rows += (await db.execute(assigned(EXTERNAL_AMS_ID, inputs))).unique().all()
    spools = list({spool.id: spool for _, spool in rows}.values())
    now = utcnow_naive()
    for spool in spools:
        spool.last_dried_at = now
        spool.last_dried_temp = record.temp
        spool.last_dried_hours = record.hours
    if spools:
        await db.commit()
    return len(spools)


async def _stamp_spoolman(spool_ids: list[int], record: DryingRecord) -> int:
    from backend.app.services.spoolman import get_spoolman_client

    client = await get_spoolman_client()
    if client is None:
        logger.info("Drying not recorded on Spoolman spools %s: Spoolman is not connected", spool_ids)
        return 0
    # JSON strings: the form Spoolman's default "text" extra fields accept.
    fields = {
        BAMBU_LAST_DRIED_AT_KEY: json.dumps(utcnow_naive().isoformat(timespec="seconds")),
        # An empty string clears a value left by an earlier cycle.
        BAMBU_LAST_DRIED_TEMP_KEY: json.dumps("" if record.temp is None else str(record.temp)),
        BAMBU_LAST_DRIED_HOURS_KEY: json.dumps("" if record.hours is None else str(record.hours)),
    }
    stamped = 0
    for spool_id in spool_ids:
        try:
            await client.merge_spool_extra(spool_id, fields)
            stamped += 1
        except Exception as exc:  # noqa: BLE001 — one unreachable spool must not skip the rest
            logger.warning("Could not record drying on Spoolman spool %d: %s", spool_id, exc)
    return stamped


async def record_drying_cycle(db: AsyncSession, printer_id: int, cycle: DryingCycleEnd) -> int:
    """Stamp the spools of the AMS that just finished drying. Returns how many."""
    from backend.app.services.inventory_mode import spoolman_owns_assignments

    record = drying_record(cycle)
    if record is None:
        logger.info(
            "Printer %d AMS %d drying ended with %d of %d minutes left: too short to mark its spools as dried",
            printer_id,
            cycle.ams_id,
            cycle.remaining_minutes,
            max(cycle.peak_minutes, (cycle.target_hours or 0) * 60),
        )
        return 0
    if cycle.slots == ():
        # A rack AMS that never reported its drying zone: no slot is known to
        # have been dried, and stamping the whole unit is what #3891 reported.
        logger.info(
            "Printer %d AMS %d drying finished, but the AMS never reported which slots it dries: "
            "no spool marked as dried",
            printer_id,
            cycle.ams_id,
        )
        return 0

    bypass_slots = _bypass_fed_slots(printer_id, cycle)
    if await spoolman_owns_assignments(db):
        spool_ids = await _spoolman_spool_ids(db, printer_id, cycle.ams_id, cycle.slots, bypass_slots)
        stamped = await _stamp_spoolman(spool_ids, record) if spool_ids else 0
    else:
        stamped = await _stamp_internal(db, printer_id, cycle.ams_id, record, cycle.slots, bypass_slots)

    logger.info(
        "Printer %d AMS %d drying finished (%s °C, %s h): marked %d spool(s) as dried",
        printer_id,
        cycle.ams_id,
        record.temp if record.temp is not None else "?",
        record.hours if record.hours is not None else "?",
        stamped,
    )
    if stamped:
        from backend.app.core.websocket import ws_manager

        await ws_manager.broadcast({"type": "inventory_changed"})
    return stamped
