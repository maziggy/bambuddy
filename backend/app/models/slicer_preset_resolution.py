"""Whose a cloud filament preset is, and what it resolved to (#3514).

A user's own Bambu Cloud preset ("PFUS…", or a shared "PFCN…" one) has no
static form: only a cloud lookup says which filament it is (its filament_id,
name and type). With login on, each user signs in separately, and a caller
that acts for nobody -- an AMS tag read, a SpoolBuddy pre-assign replay, an
API key without an owner -- had no sign-in to look it up with, so the slot got
nothing or Generic PLA. Every successful lookup is recorded here, by whoever's
sign-in made it, together with the Bambuddy user it belongs to: a "PFUS…"
preset shows up only in its owner's preset list, so that user's sign-in is the
one that can look it up. A caller without a sign-in looks it up with the
owner's, and falls back to the last answer when that is not possible either.

No token or other credential is stored here.
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class SlicerPresetResolution(Base):
    __tablename__ = "slicer_preset_resolutions"

    # The preset's setting id without a suffix ("PFUSdfae86e31579cb").
    preset_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # The user whose preset list shows it, so whose sign-in looks it up. None
    # with login off (the shared sign-in) or when the user is gone.
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The filament the last lookup said it is; None while only the owner is known.
    tray_info_idx: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sub_brand: Mapped[str | None] = mapped_column(String(255), nullable=True)
    filament_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
