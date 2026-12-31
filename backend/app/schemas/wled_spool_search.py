"""Schemas for highlighting filament spools on WLED strips at their storage location.

The Filament inventory search sends the spools it currently shows. Each spool is
assigned to a real storage location; a location can carry an optional WLED
configuration (controller URL, segment, first LED and LED count). While the
search is active those LED ranges light up, in the spool's colour or a fixed
highlight colour.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

DEFAULT_HIGHLIGHT_COLOR = "#00E676"

MAX_SEGMENT_ID = 31
MAX_WLED_LEDS = 1200

COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def normalize_wled_spool_url(value: str | None, *, required: bool = False) -> str | None:
    """Validate and normalise a WLED base URL (same policy as per-printer WLED)."""
    if value is None:
        if required:
            raise ValueError("WLED URL is required")
        return None
    normalized = value.strip().rstrip("/")
    if not normalized:
        if required:
            raise ValueError("WLED URL is required")
        return None

    # Lazy import keeps schema imports free of route/service import cycles.
    from backend.app.api.routes._url_safety import assert_safe_lan_service_url

    assert_safe_lan_service_url(normalized, label="WLED URL")
    parsed = urlparse(normalized)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("WLED URL must not include credentials")
    return normalized


class LocationWLEDConfig(BaseModel):
    """Optional WLED strip settings of a storage location (``locations.wled_config``).

    ``first_led`` and ``led_count`` are relative to ``segment`` (0-based), matching
    WLED's per-segment ``i`` array indices.
    """

    url: str = Field(max_length=500)
    segment: int = Field(default=0, ge=0, le=MAX_SEGMENT_ID)
    first_led: int = Field(default=0, ge=0, le=MAX_WLED_LEDS - 1)
    led_count: int = Field(ge=1, le=MAX_WLED_LEDS)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        normalized = normalize_wled_spool_url(value, required=True)
        assert normalized is not None
        return normalized

    @model_validator(mode="after")
    def _validate_range(self):
        if self.first_led + self.led_count > MAX_WLED_LEDS:
            raise ValueError(f"first_led + led_count must not exceed {MAX_WLED_LEDS} (WLED's maximum LED count)")
        return self


class WLEDSpoolSearchConfig(BaseModel):
    """Global settings for the WLED filament-search highlight."""

    enabled: bool = False
    brightness: int = Field(default=100, ge=0, le=100)
    color: str = Field(default=DEFAULT_HIGHLIGHT_COLOR)
    spool_color: bool = False

    @field_validator("color")
    @classmethod
    def _validate_color(cls, value: str) -> str:
        color = value.strip()
        if not COLOR_RE.match(color):
            raise ValueError("Highlight colour must be in #RRGGBB format")
        return color.upper()


class WLEDSpoolHighlightItem(BaseModel):
    """One spool currently shown by the Filament search."""

    id: int
    location_id: int | None = None
    rgba: str | None = Field(default=None, max_length=16)


class WLEDSpoolHighlightRequest(BaseModel):
    """Spools matching the Filament search; an empty list clears the highlight.

    The inventory page sends ``spools`` (IDs, storage location and colour). As a
    fallback for other callers, ``spool_ids`` looks the spools up in the built-in
    inventory. ``spools`` takes precedence when both are sent.
    """

    spool_ids: list[int] = Field(default_factory=list, max_length=10000)
    spools: list[WLEDSpoolHighlightItem] | None = Field(default=None, max_length=10000)


class WLEDSpoolLocationHit(BaseModel):
    location_id: int
    name: str
    count: int


class WLEDSpoolHighlightResponse(BaseModel):
    active: bool = False
    matched_spools: int = 0
    located_spools: int = 0
    locations: list[WLEDSpoolLocationHit] = Field(default_factory=list)


class WLEDSpoolTestConnectionRequest(BaseModel):
    url: str = Field(max_length=500)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        normalized = normalize_wled_spool_url(value, required=True)
        assert normalized is not None
        return normalized


class WLEDSpoolConnectionInfo(BaseModel):
    name: str | None = None
    version: str | None = None
    leds: int | None = None
    max_segments: int | None = None
