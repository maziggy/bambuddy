"""Model for a user-defined name and link per external spool input (#3874).

An external input is often more than a bare spool holder: a dryer, a feeder or a
buffer with its own web page. Each row gives one input of one printer a display
name (shown in place of "External" / Ext-L / Ext-R / Ext-N) and an optional
http(s) link that the slot's popover opens in a new tab.

Rows are keyed by printer and the input's global tray id: 254/255 on single and
dual-nozzle printers (Ext-L = 254, Ext-R = 255), 247-255 on a rack printer
(H3C, P3C), one per hotend.
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class ExternalSlotSetting(Base):
    """Display name and link for one external spool input of a printer."""

    __tablename__ = "external_slot_settings"
    __table_args__ = (UniqueConstraint("printer_id", "tray_id", name="uq_external_slot_setting"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    printer_id: Mapped[int] = mapped_column(ForeignKey("printers.id", ondelete="CASCADE"), index=True)
    tray_id: Mapped[int] = mapped_column(Integer)  # global external tray id: 254/255, or 247-255 on a rack
    name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
