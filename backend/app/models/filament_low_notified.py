"""AMS slots a low-filament alert has already gone out for (#3877).

The scheduler's de-duplication that stops a low spool alerting on every pass
lived only in memory, so every Bambuddy restart sent each alert that was still
true once more, like HMS faults before #3486. Kept here so a restart picks up
where it left off.

``spool_id`` is a Bambuddy spool id or a Spoolman spool id, the same key the
scheduler uses in memory, so it has no foreign key. ``channel`` is "notify" for
the notification providers and "relay" for the MQTT relay's filament/low event,
which keep separate records.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class FilamentLowNotified(Base):
    __tablename__ = "filament_low_notified"
    __table_args__ = (
        UniqueConstraint(
            "channel", "printer_id", "ams_id", "tray_id", "spool_id", name="uq_filament_low_notified_slot"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(8), nullable=False)
    printer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("printers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ams_id: Mapped[int] = mapped_column(Integer, nullable=False)
    tray_id: Mapped[int] = mapped_column(Integer, nullable=False)
    spool_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
