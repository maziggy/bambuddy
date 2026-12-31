from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base

if TYPE_CHECKING:
    from backend.app.models.location_ha_sensor import LocationHASensor
    from backend.app.models.spool import Spool


class Location(Base):
    """Physical storage location for filament spools (shelf, drawer, drybox, etc.)."""

    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    # Case-insensitive uniqueness — LOWER(TRIM(name)); enforced via migration index.
    name_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    # Reserved for Phase 3 RFID shelf tags — unused in Phase 1.
    identifier: Mapped[str | None] = mapped_column(String(100))
    # Number of spool slots the location holds (shelf, drybox, drawer). NULL = no
    # limit set. Drives the empty-slot grid on the storage overview; never blocks
    # assigning more spools than fit.
    max_spools: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The location this one sits in (a shelf in a rack, a rack in a room); NULL
    # = top level (#4164). Names stay unique across the catalog, so a path is
    # unique too. Deleting a location moves its children up to its own parent.
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("locations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Optional WLED strip settings for the filament-search highlight
    # ({url, segment, first_led, led_count}); NULL = not shown on WLED.
    wled_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    spools: Mapped[list["Spool"]] = relationship(back_populates="location")
    ha_sensors: Mapped[list["LocationHASensor"]] = relationship(back_populates="location", cascade="all, delete-orphan")
