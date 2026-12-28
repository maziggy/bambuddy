"""WLED highlight for filament spool locations during the inventory search.

The filament search lives entirely in the frontend; while it is active the
inventory page posts the matching spool IDs to ``/inventory/wled-search/highlight``.
This service maps each spool's free-text storage location
(``{shelf} Row {row} Col {col}`` by default) to a shelf grid and writes the
matching LEDs to the shelf's WLED controller / WLED segment.

LED layout and visual options mirror BambuTagger-BuddySearch:

* Each shelf is wired row by row in a zigzag, starting at the top left.
* A spool occupies ``pixels_per_spool`` consecutive LEDs.
* Highlight colour is the configured colour, or the spool's own colour when
  ``spool_color`` is enabled.
* ``pulse`` fades between 28 % and 100 % over 1.6 s.

WLED is driven through its JSON API using per-segment individual LED control
(``{"seg":[{"id":X,"i":[...]}]}``). Sending ``i`` freezes only that segment, so
other segments (for example the per-printer status presets) keep running. When
the search is cleared the segment is unfrozen again
(``{"seg":[{"id":X,"frz":false}]}``) and resumes its configured effect.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from contextlib import suppress
from dataclasses import dataclass, field

import httpx

from backend.app.core.tasks import spawn_background_task
from backend.app.schemas.wled_spool_search import (
    DEFAULT_LOCATION_FORMAT,
    LocationFormatError,
    WLEDSpoolConnectionInfo,
    WLEDSpoolHighlightResponse,
    WLEDSpoolSearchConfig,
    WLEDSpoolShelfHit,
    compile_location_format,
)
from backend.app.services.wled import WLEDResponseError

logger = logging.getLogger(__name__)

PULSE_PERIOD_SECONDS = 1.6
PULSE_MIN_FACTOR = 0.28
PULSE_MAX_FACTOR = 1.0
# WLED recommends at most 256 colours per JSON request (JSON buffer limits on
# ESP8266/ESP32). Larger shelves are split into sequential requests.
MAX_COLORS_PER_REQUEST = 256
DEFAULT_HIGHLIGHT_RGB: tuple[int, int, int] = (0x00, 0xE6, 0x76)


# ── Location parsing (mirrors BambuTagger-BuddySearch) ──────────────────────


def _match_literal(literal: str, text: str, pos: int) -> int | None:
    """Match a literal: case-insensitive, template whitespace = zero or more."""
    i = 0
    p = pos
    n = len(literal)
    while i < n:
        char = literal[i]
        if char.isspace():
            while i < n and literal[i].isspace():
                i += 1
            while p < len(text) and text[p].isspace():
                p += 1
        else:
            if p >= len(text) or text[p].casefold() != char.casefold():
                return None
            p += 1
            i += 1
    return p


def _match_tokens(
    tokens: tuple[tuple[str, str], ...],
    index: int,
    text: str,
    pos: int,
    shelf: str,
    row: int,
    col: int,
) -> tuple[str, int, int] | None:
    if index >= len(tokens):
        while pos < len(text) and text[pos].isspace():
            pos += 1
        return (shelf, row, col) if pos == len(text) else None

    kind, literal = tokens[index]
    if kind == "lit":
        next_pos = _match_literal(literal, text, pos)
        if next_pos is None:
            return None
        return _match_tokens(tokens, index + 1, text, next_pos, shelf, row, col)

    if kind == "shelf":
        start = pos
        while start < len(text) and text[start].isspace():
            start += 1
        # Try shortest shelf name first; {row}/{col} literals then consume the rest.
        for end in range(start + 1, len(text) + 1):
            candidate = text[start:end].strip()
            if not candidate:
                continue
            matched = _match_tokens(tokens, index + 1, text, end, candidate, row, col)
            if matched is not None:
                return matched
        return None

    # {row} / {col}: 1-3 ASCII digits, value 1..999 (1-based like Bambuddy).
    p = pos
    while p < len(text) and text[p].isspace():
        p += 1
    value = 0
    for _ in range(3):
        if p >= len(text) or not ("0" <= text[p] <= "9"):
            break
        value = value * 10 + (ord(text[p]) - 48)
        p += 1
        if value <= 0:
            continue
        if kind == "row":
            matched = _match_tokens(tokens, index + 1, text, p, shelf, value, col)
        else:
            matched = _match_tokens(tokens, index + 1, text, p, shelf, row, value)
        if matched is not None:
            return matched
    return None


def parse_spool_location(
    location: str | None,
    location_format: str = DEFAULT_LOCATION_FORMAT,
) -> tuple[str, int, int] | None:
    """Return ``(shelf, row, col)`` for a storage location, or None."""
    raw = (location or "").strip()
    if not raw:
        return None
    try:
        tokens = compile_location_format(location_format)
    except LocationFormatError:
        tokens = compile_location_format(DEFAULT_LOCATION_FORMAT)
    result = _match_tokens(tokens, 0, raw, 0, "", 0, 0)
    if result is None:
        return None
    shelf, row, col = result
    if not shelf or row <= 0 or col <= 0:
        return None
    return shelf, row, col


def cell_first_led(row: int, col: int, rows: int, cols: int, pixels_per_spool: int) -> int | None:
    """First LED index (0-based) of a 1-based shelf cell, zigzag row wiring.

    Row 1 runs left to right, row 2 right to left, row 3 left to right, and so on.
    Returns None when the cell is outside the shelf grid.
    """
    if row < 1 or row > rows or col < 1 or col > cols or pixels_per_spool < 1:
        return None
    r = row - 1
    c = col - 1
    col_order = c if r % 2 == 0 else cols - 1 - c
    return (r * cols + col_order) * pixels_per_spool


# ── Colours, pulse and WLED payloads ────────────────────────────────────────


def parse_hex_color(value: str | None, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    """Parse ``#RRGGBB`` or ``RRGGBBAA`` (Bambuddy rgba) into RGB bytes."""
    if not value:
        return fallback
    text = value.strip().lstrip("#")
    if len(text) < 6:
        return fallback
    text = text[:6]
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        return fallback


def pulse_factor(pulse: bool, now: float) -> float:
    """Brightness factor for the 1.6 s cosine pulse (or 1.0 when disabled)."""
    if not pulse:
        return 1.0
    phase = (now % PULSE_PERIOD_SECONDS) / PULSE_PERIOD_SECONDS
    return PULSE_MIN_FACTOR + (PULSE_MAX_FACTOR - PULSE_MIN_FACTOR) * (0.5 - 0.5 * math.cos(phase * 2.0 * math.pi))


def scale_color(rgb: tuple[int, int, int], brightness: int, factor: float) -> str:
    scale = max(0, min(100, brightness)) / 100.0 * factor
    r, g, b = (max(0, min(255, int(round(channel * scale)))) for channel in rgb)
    return f"{r:02X}{g:02X}{b:02X}"


@dataclass(frozen=True)
class SpoolRef:
    """Small projection of a spool needed to map it onto a shelf."""

    id: int
    storage_location: str | None
    rgba: str | None


@dataclass(frozen=True)
class Placement:
    first_led: int
    pixels: int
    rgb: tuple[int, int, int]


@dataclass(frozen=True)
class SegmentChannel:
    """One WLED segment that belongs to a shelf with at least one match."""

    url: str
    segment_id: int
    shelf_name: str
    led_count: int
    placements: tuple[Placement, ...]


@dataclass
class HighlightPlan:
    channels_by_url: dict[str, list[SegmentChannel]] = field(default_factory=dict)
    located_spools: int = 0
    shelf_hits: list[tuple[str, int]] = field(default_factory=list)


def build_highlight_plan(config: WLEDSpoolSearchConfig, spools: list[SpoolRef]) -> HighlightPlan:
    """Map *spools* onto the configured shelf grids. Pure function."""
    plan = HighlightPlan()
    enabled_shelves = [shelf for shelf in config.shelves if shelf.enabled and shelf.url]
    if not config.enabled or not enabled_shelves or not spools:
        return plan

    try:
        tokens = compile_location_format(config.location_format)
    except LocationFormatError:
        tokens = compile_location_format(DEFAULT_LOCATION_FORMAT)

    highlight_rgb = parse_hex_color(config.color, DEFAULT_HIGHLIGHT_RGB)
    shelf_index_by_name: dict[str, int] = {}
    for idx, shelf in enumerate(enabled_shelves):
        shelf_index_by_name.setdefault(shelf.name.strip().casefold(), idx)

    placements: list[list[Placement]] = [[] for _ in enabled_shelves]
    hits: list[set[int]] = [set() for _ in enabled_shelves]
    located: set[int] = set()

    for spool in spools:
        if not spool.storage_location:
            continue
        raw = spool.storage_location.strip()
        if not raw:
            continue
        parsed = _match_tokens(tokens, 0, raw, 0, "", 0, 0)
        if parsed is None:
            continue
        shelf_name, row, col = parsed
        shelf_idx = shelf_index_by_name.get(shelf_name.strip().casefold())
        if shelf_idx is None:
            continue
        shelf = enabled_shelves[shelf_idx]
        first_led = cell_first_led(row, col, shelf.rows, shelf.cols, shelf.pixels_per_spool)
        if first_led is None:
            continue
        rgb = highlight_rgb
        if config.spool_color:
            rgb = parse_hex_color(spool.rgba, highlight_rgb)
        placements[shelf_idx].append(Placement(first_led, shelf.pixels_per_spool, rgb))
        hits[shelf_idx].add(spool.id)
        located.add(spool.id)

    for idx, shelf in enumerate(enabled_shelves):
        if not placements[idx] or not shelf.url:
            continue
        channel = SegmentChannel(
            url=shelf.url,
            segment_id=shelf.segment_id,
            shelf_name=shelf.name,
            led_count=shelf.rows * shelf.cols * shelf.pixels_per_spool,
            placements=tuple(placements[idx]),
        )
        plan.channels_by_url.setdefault(shelf.url, []).append(channel)
        plan.shelf_hits.append((shelf.name, len(hits[idx])))

    plan.located_spools = len(located)
    return plan


def render_channel_leds(channel: SegmentChannel, config: WLEDSpoolSearchConfig, factor: float) -> list[str]:
    """Return one hex colour per segment LED (LED 0 .. led_count-1)."""
    leds = ["000000"] * channel.led_count
    for placement in channel.placements:
        color = scale_color(placement.rgb, config.brightness, factor)
        for offset in range(placement.pixels):
            index = placement.first_led + offset
            if 0 <= index < channel.led_count:
                leds[index] = color
    return leds


def build_frame_payloads(
    channels: list[SegmentChannel],
    config: WLEDSpoolSearchConfig,
    factor: float,
) -> list[dict]:
    """Build ``/json/state`` payloads for all segments on one controller.

    Full LED arrays are always sent so leftovers from previous frames or
    searches are overwritten with black. Arrays beyond 256 colours are split
    into sequential requests using WLED's start-index form.
    """
    payloads: list[dict] = []
    current: list[dict] = []
    current_size = 0

    def flush() -> None:
        nonlocal current, current_size
        if current:
            payloads.append({"seg": current})
            current = []
            current_size = 0

    for channel in channels:
        leds = render_channel_leds(channel, config, factor)
        for start in range(0, len(leds), MAX_COLORS_PER_REQUEST):
            chunk = leds[start : start + MAX_COLORS_PER_REQUEST]
            led_array: list = [start, *chunk] if start > 0 else chunk
            if current and current_size + len(chunk) > MAX_COLORS_PER_REQUEST:
                flush()
            current.append({"id": channel.segment_id, "i": led_array})
            current_size += len(chunk)
    flush()
    return payloads


# ── Manager ─────────────────────────────────────────────────────────────────


class WLEDSpoolSearchManager:
    """Owns the active search highlight, its pulse task and WLED calls."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        debounce_seconds: float = 0.12,
        tick_seconds: float = 0.1,
        retry_seconds: float = 2.0,
    ):
        self._client = client
        self._owns_client = client is None
        self.debounce_seconds = debounce_seconds
        self.tick_seconds = tick_seconds
        self.retry_seconds = retry_seconds

        self._config = WLEDSpoolSearchConfig()
        self._active_ids: tuple[int, ...] = ()
        self._active_spools: list[SpoolRef] = []
        self._channels_by_url: dict[str, list[SegmentChannel]] = {}
        self._located_spools = 0
        self._shelf_hits: list[tuple[str, int]] = []

        # Segments we froze with per-LED frames and still have to unfreeze.
        self._touched: set[tuple[str, int]] = set()
        # Controllers we switched on for the current highlight. WLED must be
        # on before individual LED colours are sent (see its JSON API notes),
        # so the first frame after activation is preceded by {"on": true}.
        self._powered_on: set[str] = set()
        self._retry_after: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._unreachable: set[str] = set()

        self._generation = 0
        self._worker: asyncio.Task | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(3.0, connect=2.0),
                follow_redirects=False,
            )
            self._owns_client = True
        return self._client

    @property
    def config(self) -> WLEDSpoolSearchConfig:
        return self._config

    def configure(self, config: WLEDSpoolSearchConfig) -> WLEDSpoolSearchConfig:
        """Apply a new configuration; an active highlight is recomputed."""
        self._config = config
        self._retry_after.clear()
        self._failures.clear()
        self._reschedule()
        return config

    def reset(self) -> None:
        """Return to defaults and drop any active highlight."""
        self._config = WLEDSpoolSearchConfig()
        self._active_ids = ()
        self._active_spools = []
        self._retry_after.clear()
        self._failures.clear()
        self._unreachable.clear()
        self._reschedule()

    def clear(self) -> WLEDSpoolHighlightResponse:
        """Clear the active search and release all highlighted segments."""
        return self.set_search([], [])

    def set_search(self, spool_ids: list[int], spools: list[SpoolRef]) -> WLEDSpoolHighlightResponse:
        """Set the spools matching the current Filament search (empty = clear)."""
        ids = tuple(dict.fromkeys(int(spool_id) for spool_id in spool_ids if int(spool_id) > 0))
        self._active_ids = ids
        self._active_spools = list(spools) if ids else []
        # A new search/clear is a fresh state change: try right away instead of
        # waiting for an older backoff window to expire.
        self._retry_after.clear()
        self._failures.clear()
        self._reschedule()
        return self.summary()

    def summary(self) -> WLEDSpoolHighlightResponse:
        return WLEDSpoolHighlightResponse(
            active=bool(self._active_ids) and self._config.enabled,
            matched_spools=len(self._active_spools),
            located_spools=self._located_spools,
            shelves=[WLEDSpoolShelfHit(name=name, count=count) for name, count in self._shelf_hits],
        )

    def _reschedule(self) -> None:
        self._generation += 1
        self._cancel_worker()
        if self._config.enabled and self._active_ids:
            plan = build_highlight_plan(self._config, self._active_spools)
        else:
            plan = HighlightPlan()
        self._channels_by_url = plan.channels_by_url
        self._located_spools = plan.located_spools
        self._shelf_hits = plan.shelf_hits
        if self._channels_by_url or self._touched:
            self._worker = spawn_background_task(
                self._run(self._generation),
                name="wled-spool-search",
            )

    def _cancel_worker(self) -> None:
        task = self._worker
        self._worker = None
        if task is not None and not task.done():
            task.cancel()

    async def _run(self, generation: int) -> None:
        await asyncio.sleep(self.debounce_seconds)
        if generation != self._generation:
            return
        start = time.monotonic()
        while generation == self._generation:
            channels_by_url = self._channels_by_url
            if not channels_by_url and not self._touched:
                return
            now = time.monotonic()
            factor = pulse_factor(self._config.pulse, now - start)
            urls = set(channels_by_url)
            urls.update(url for url, _segment in self._touched)
            await asyncio.gather(*(self._sync_url(url, channels_by_url.get(url, []), factor, now) for url in urls))
            if generation != self._generation:
                return
            if not channels_by_url and not self._touched:
                return
            await asyncio.sleep(self.tick_seconds)

    async def _sync_url(
        self,
        url: str,
        channels: list[SegmentChannel],
        factor: float,
        now: float,
    ) -> None:
        if self._retry_after.get(url, 0.0) > now:
            return

        active_segments = {channel.segment_id for channel in channels}
        stale = sorted(segment_id for u, segment_id in self._touched if u == url and segment_id not in active_segments)

        payloads: list[dict] = []
        if channels and url not in self._powered_on:
            payloads.append({"on": True, "tt": 0})
        payloads.extend({"seg": [{"id": segment_id, "frz": False}]} for segment_id in stale)
        if channels:
            # Remember the segments before sending: if the request is cancelled
            # half-way we still unfreeze them when the search is cleared.
            for channel in channels:
                self._touched.add((url, channel.segment_id))
            payloads.extend(build_frame_payloads(channels, self._config, factor))
        if not payloads:
            return

        ok = True
        for payload in payloads:
            if not await self._post(url, payload):
                ok = False
                break
        if ok:
            self._note_success(url)
            for segment_id in stale:
                self._touched.discard((url, segment_id))
            if channels:
                self._powered_on.add(url)
            else:
                self._powered_on.discard(url)
        else:
            self._note_failure(url)

    async def _post(self, url: str, payload: dict) -> bool:
        try:
            response = await self.client.post(f"{url}/json/state", json=payload)
            response.raise_for_status()
            try:
                body = response.json()
            except ValueError:
                return False
            return isinstance(body, dict)
        except asyncio.CancelledError:
            raise
        except httpx.HTTPStatusError as exc:
            logger.debug("[WLED spool search] %s returned HTTP %d", url, exc.response.status_code)
            return False
        except httpx.HTTPError:
            return False

    def _note_failure(self, url: str) -> None:
        failures = self._failures.get(url, 0) + 1
        self._failures[url] = failures
        # Exponential backoff, capped at 30 s so an unreachable controller is
        # not hammered while a search stays open (or while a clear is pending).
        delay = min(self.retry_seconds * (2 ** (failures - 1)), 30.0)
        self._retry_after[url] = time.monotonic() + delay
        if url not in self._unreachable:
            self._unreachable.add(url)
            logger.warning("[WLED spool search] %s unreachable; retrying with backoff (max 30s)", url)

    def _note_success(self, url: str) -> None:
        self._retry_after.pop(url, None)
        self._failures.pop(url, None)
        if url in self._unreachable:
            self._unreachable.discard(url)
            logger.info("[WLED spool search] %s answers again", url)

    async def get_info(self, url: str) -> WLEDSpoolConnectionInfo:
        """Read WLED identity, LED count and segment limit without changing state."""
        response = await self.client.get(f"{url}/json/info")
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise WLEDResponseError("info response is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise WLEDResponseError("info response must be a JSON object")

        def clean(value: object) -> str | None:
            return value.strip() if isinstance(value, str) and value.strip() else None

        leds = payload.get("leds") if isinstance(payload.get("leds"), dict) else {}
        led_count = leds.get("count") if isinstance(leds.get("count"), int) else None
        max_segments = leds.get("maxseg") if isinstance(leds.get("maxseg"), int) else None
        return WLEDSpoolConnectionInfo(
            name=clean(payload.get("name")),
            version=clean(payload.get("ver")),
            leds=led_count,
            max_segments=max_segments,
        )

    async def _unfreeze_all(self, segments: list[tuple[str, int]]) -> None:
        by_url: dict[str, list[int]] = {}
        for url, segment_id in segments:
            by_url.setdefault(url, []).append(segment_id)
        for url, segment_ids in by_url.items():
            payload = {"seg": [{"id": segment_id, "frz": False} for segment_id in segment_ids]}
            await self._post(url, payload)

    async def shutdown(self) -> None:
        self._generation += 1
        task = self._worker
        self._worker = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self._touched:
            with suppress(Exception):
                await asyncio.wait_for(self._unfreeze_all(list(self._touched)), timeout=1.5)
        self._touched.clear()
        self._powered_on.clear()
        self._retry_after.clear()
        self._failures.clear()
        self._unreachable.clear()
        self._active_ids = ()
        self._active_spools = []
        self._channels_by_url = {}
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


wled_spool_search_manager = WLEDSpoolSearchManager()
