"""Persistence for the low-filament alerts already sent (#3877).

The de-duplication itself stays in ``PrintScheduler._emit_filament_low``, in
memory. This only stores which slots it holds, so a restart does not send every
low-filament alert that is still true again.
"""

import asyncio

from sqlalchemy import delete, select

from backend.app.core.database import async_session
from backend.app.models.filament_low_notified import FilamentLowNotified
from backend.app.models.printer import Printer

SlotKey = tuple[int, int, int, int]  # (printer_id, ams_id, tray_id, spool_id)

NOTIFY = "notify"
RELAY = "relay"

# One writer at a time, so the last write is the latest set.
_lock = asyncio.Lock()


async def load_filament_low_notified() -> dict[str, set[SlotKey]]:
    """The stored slot keys per channel."""
    loaded: dict[str, set[SlotKey]] = {NOTIFY: set(), RELAY: set()}
    async with async_session() as db:
        rows = (
            await db.execute(
                select(
                    FilamentLowNotified.channel,
                    FilamentLowNotified.printer_id,
                    FilamentLowNotified.ams_id,
                    FilamentLowNotified.tray_id,
                    FilamentLowNotified.spool_id,
                )
            )
        ).all()
    for channel, printer_id, ams_id, tray_id, spool_id in rows:
        if channel in loaded:
            loaded[channel].add((printer_id, ams_id, tray_id, spool_id))
    return loaded


async def save_filament_low_notified(current) -> None:
    """Store *current()*, a ``{channel: set of slot keys}`` mapping.

    *current* is called once the lock is held, so a write that waited stores
    the sets as they are then, not as they were when the write was asked for.
    """
    async with _lock:
        wanted = {(channel, *key) for channel, keys in current().items() for key in keys}
        async with async_session() as db:
            # A printer deleted since its slot was recorded is gone from the
            # table with it (ON DELETE CASCADE); its key may still be in memory.
            printer_ids = set((await db.execute(select(Printer.id))).scalars())
            wanted = {key for key in wanted if key[1] in printer_ids}
            rows = (
                await db.execute(
                    select(
                        FilamentLowNotified.id,
                        FilamentLowNotified.channel,
                        FilamentLowNotified.printer_id,
                        FilamentLowNotified.ams_id,
                        FilamentLowNotified.tray_id,
                        FilamentLowNotified.spool_id,
                    )
                )
            ).all()
            stored = {tuple(row[1:]): row[0] for row in rows}
            gone = [row_id for key, row_id in stored.items() if key not in wanted]
            if gone:
                await db.execute(delete(FilamentLowNotified).where(FilamentLowNotified.id.in_(gone)))
            for channel, printer_id, ams_id, tray_id, spool_id in wanted - stored.keys():
                db.add(
                    FilamentLowNotified(
                        channel=channel,
                        printer_id=printer_id,
                        ams_id=ams_id,
                        tray_id=tray_id,
                        spool_id=spool_id,
                    )
                )
            await db.commit()
