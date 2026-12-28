"""Schemas for highlighting filament-spool locations on WLED strips.

The filament inventory search sends the IDs of the spools it currently shows.
Bambuddy maps each spool's free-text storage location (for example
``Billy-01 Row 4 Col 1``) onto a shelf grid and writes the matching LEDs to the
shelf's WLED controller or WLED segment.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

DEFAULT_LOCATION_FORMAT = "{shelf} Row {row} Col {col}"
DEFAULT_HIGHLIGHT_COLOR = "#00E676"

MAX_SHELVES = 4
MAX_LEDS_PER_SHELF = 300
MAX_ROWS = 12
MAX_COLS = 12
MAX_PIXELS_PER_SPOOL = 8
MAX_SEGMENT_ID = 31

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


class LocationFormatError(ValueError):
    """The location template does not contain the required placeholders."""


def compile_location_format(fmt: str) -> tuple[tuple[str, str], ...]:
    """Compile a template such as ``{shelf} Row {row} Col {col}`` into tokens.

    The order, separators and literal text are free; ``{shelf}``, ``{row}`` and
    ``{col}`` must each appear exactly once.
    """
    if not fmt:
        raise LocationFormatError("Location format must not be empty")
    tokens: list[tuple[str, str]] = []
    literal: list[str] = []
    counts = {"shelf": 0, "row": 0, "col": 0}
    i = 0
    length = len(fmt)
    while i < length:
        char = fmt[i]
        if char == "{":
            end = fmt.find("}", i + 1)
            if end == -1:
                raise LocationFormatError("Location format has an unclosed '{'")
            name = fmt[i + 1 : end]
            if name not in counts:
                raise LocationFormatError(
                    f"Unknown placeholder '{{{name}}}' in location format; allowed: {{shelf}}, {{row}}, {{col}}"
                )
            if literal:
                tokens.append(("lit", "".join(literal)))
                literal.clear()
            counts[name] += 1
            tokens.append((name, ""))
            i = end + 1
        elif char == "}":
            raise LocationFormatError("Location format has an unmatched '}'")
        else:
            literal.append(char)
            i += 1
    if literal:
        tokens.append(("lit", "".join(literal)))
    if any(count != 1 for count in counts.values()):
        raise LocationFormatError("Location format must contain {shelf}, {row} and {col} exactly once each")
    return tuple(tokens)


def validate_location_format(value: str) -> str:
    """Check that *value* is a usable location template and return it stripped."""
    fmt = value.strip()
    compile_location_format(fmt)  # raises LocationFormatError (a ValueError)
    return fmt


class WLEDSpoolShelfConfig(BaseModel):
    """One shelf: a grid of spools wired to a WLED controller or segment."""

    name: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    url: str | None = Field(default=None, max_length=500)
    segment_id: int = Field(default=0, ge=0, le=MAX_SEGMENT_ID)
    rows: int = Field(default=4, ge=1, le=MAX_ROWS)
    cols: int = Field(default=5, ge=1, le=MAX_COLS)
    pixels_per_spool: int = Field(default=2, ge=1, le=MAX_PIXELS_PER_SPOOL)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("Shelf name must not be empty")
        return name

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str | None) -> str | None:
        return normalize_wled_spool_url(value)

    @model_validator(mode="after")
    def _validate_shelf(self):
        if self.enabled and not self.url:
            raise ValueError(f"Shelf '{self.name}': WLED URL is required when the shelf is enabled")
        leds = self.rows * self.cols * self.pixels_per_spool
        if leds > MAX_LEDS_PER_SHELF:
            raise ValueError(f"Shelf '{self.name}' has {leds} LEDs; at most {MAX_LEDS_PER_SHELF} are allowed")
        return self

    @property
    def led_count(self) -> int:
        return self.rows * self.cols * self.pixels_per_spool


class WLEDSpoolSearchConfig(BaseModel):
    """Global configuration for the WLED filament-search highlight."""

    enabled: bool = False
    location_format: str = Field(default=DEFAULT_LOCATION_FORMAT, max_length=200)
    brightness: int = Field(default=100, ge=0, le=100)
    color: str = Field(default=DEFAULT_HIGHLIGHT_COLOR)
    pulse: bool = True
    spool_color: bool = False
    shelves: list[WLEDSpoolShelfConfig] = Field(default_factory=list, max_length=MAX_SHELVES)

    @field_validator("location_format")
    @classmethod
    def _validate_location_format(cls, value: str) -> str:
        return validate_location_format(value)

    @field_validator("color")
    @classmethod
    def _validate_color(cls, value: str) -> str:
        color = value.strip()
        if not COLOR_RE.match(color):
            raise ValueError("Highlight colour must be in #RRGGBB format")
        return color.upper()

    @model_validator(mode="after")
    def _validate_shelves(self):
        names: set[str] = set()
        endpoints: set[tuple[str, int]] = set()
        for shelf in self.shelves:
            name_key = shelf.name.casefold()
            if name_key in names:
                raise ValueError(f"Shelf name '{shelf.name}' is used more than once")
            names.add(name_key)
            if shelf.enabled and shelf.url:
                endpoint = (shelf.url, shelf.segment_id)
                if endpoint in endpoints:
                    raise ValueError(
                        f"Shelf '{shelf.name}': WLED URL and segment {shelf.segment_id} are already used by another shelf"
                    )
                endpoints.add(endpoint)
        return self


class WLEDSpoolHighlightItem(BaseModel):
    """Minimal spool data used to light up its shelf position.

    The inventory page sends these for the currently visible matches, which
    works for both the built-in inventory and Spoolman spools (whose IDs do not
    refer to Bambuddy's internal ``spools`` table).
    """

    id: int
    storage_location: str | None = Field(default=None, max_length=255)
    rgba: str | None = Field(default=None, max_length=16)


class WLEDSpoolHighlightRequest(BaseModel):
    """Spools currently matching the Filament search; empty clears the highlight.

    Send ``spools`` (IDs plus storage location/colour) from the inventory page.
    Alternatively ``spool_ids`` looks the spools up in the built-in inventory.
    """

    spool_ids: list[int] = Field(default_factory=list, max_length=10000)
    spools: list[WLEDSpoolHighlightItem] | None = Field(default=None, max_length=10000)


class WLEDSpoolShelfHit(BaseModel):
    name: str
    count: int


class WLEDSpoolHighlightResponse(BaseModel):
    active: bool
    matched_spools: int = 0
    located_spools: int = 0
    shelves: list[WLEDSpoolShelfHit] = Field(default_factory=list)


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
