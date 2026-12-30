"""WLED highlight for the storage locations of spools in the filament search.

The filament search lives in the frontend; while it is active, the inventory
page posts the matching spools (with their storage location) to
``/inventory/wled-search/highlight``. Each storage location can carry an
optional WLED configuration (controller URL, segment, first LED, LED count), so
the locations of the shown spools light their LED ranges on the corresponding
WLED strips.

Design notes:

* Colours are the spool's own colour (when enabled and the location holds a
  single match) or the configured highlight colour. When several matching
  spools share a location, the fixed highlight colour is used.
* WLED is driven through its JSON API using per-segment individual LED control
  (``{"seg":[{"id":X,"i":[...]}]}``). Sending ``i`` freezes only that segment, so
  other segments (for example the per-printer status presets) keep running.
* Only segments the highlight touched are unfrozen again (``frz: false``) when
  the search is cleared or the server-side expiry fires (no update for
  ``expiry_seconds``, default 2 minutes) so a closed tab cannot leave a shelf
  frozen.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass

import httpx

from backend.app.core.tasks import spawn_background_task
from backend.app.schemas.wled_spool_search import (
    WLEDSpoolConnectionInfo,
    WLEDSpoolHighlightResponse,
    WLEDSpoolLocationHit,
    WLEDSpoolSearchConfig,
)
from backend.app.services.wled import WLEDResponseError

logger = logging.getLogger(__name__)

# WLED recommends at most 256 colours per JSON request (JSON buffer limits on
# ESP8266/ESP32). Larger ranges are split into sequential requests.
MAX_COLORS_PER_REQUEST = 256
# Clear the highlight server-side after this many seconds without an update.
DEFAULT_EXPIRY_SECONDS = 120.0
DEFAULT_HIGHLIGHT_RGB: tuple[int, int, int] = (0x00, 0xE6, 0x76)
# Spool colours on LEDs: very dark colours (whatever their saturation) are
# invisible (or only a dull glow) through a diffuser, so they use the highlight
# colour. Other dark spool colours are raised to this minimum max channel
# (preserving hue and saturation) before the user-configured brightness is
# applied.
NEAR_BLACK_MAX_CHANNEL = 64
MIN_VISIBLE_MAX_CHANNEL = 128


# ── Colours ──────────────────────────────────────────────────────────────────


def parse_hex_color_optional(value: str | None) -> tuple[int, int, int] | None:
    """Parse ``#RRGGBB`` or ``RRGGBBAA`` (Bambuddy rgba) into RGB bytes."""
    if not value:
        return None
    text = value.strip().lstrip("#")
    if len(text) < 6:
        return None
    text = text[:6]
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        return None


def parse_hex_color(value: str | None, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    """Parse a colour, returning *fallback* when it is missing or invalid."""
    parsed = parse_hex_color_optional(value)
    return parsed if parsed is not None else fallback


def ensure_visible_spool_color(rgb: tuple[int, int, int], fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    """Make a spool colour visible on LEDs without changing bright colours.

    * Very dark spool colours (whatever their saturation) fall back to the
      configured highlight colour.
    * Other dark colours are scaled up to ``MIN_VISIBLE_MAX_CHANNEL`` on their
      brightest channel, keeping hue and saturation.
    * Bright colours are returned unchanged. The configured brightness is
      applied later by :func:`scale_color`.
    """
    high = max(rgb)
    if high <= NEAR_BLACK_MAX_CHANNEL:
        return fallback
    if high < MIN_VISIBLE_MAX_CHANNEL:
        scale = MIN_VISIBLE_MAX_CHANNEL / high
        r, g, b = (min(255, int(round(channel * scale))) for channel in rgb)
        return (r, g, b)
    return rgb


def scale_color(rgb: tuple[int, int, int], brightness: int) -> str:
    """Scale an RGB colour by 0–100 % brightness and return ``RRGGBB``."""
    scale = max(0, min(100, brightness)) / 100.0
    r, g, b = (max(0, min(255, int(round(channel * scale)))) for channel in rgb)
    return f"{r:02X}{g:02X}{b:02X}"


# ── Inputs and highlight plan ────────────────────────────────────────────────


@dataclass(frozen=True)
class SpoolRef:
    """Minimal spool projection needed for the highlight."""

    id: int
    location_id: int | None
    rgba: str | None


@dataclass(frozen=True)
class WLEDLocation:
    """A storage location with its optional WLED strip settings."""

    id: int
    name: str
    url: str
    segment: int
    first_led: int
    led_count: int


@dataclass(frozen=True)
class ActiveRange:
    first_led: int
    led_count: int
    rgb: tuple[int, int, int]


@dataclass(frozen=True)
class SegmentHighlight:
    """The LED ranges of one WLED segment that should be lit."""

    url: str
    segment_id: int
    ranges: tuple[ActiveRange, ...]


@dataclass(frozen=True)
class HighlightPlan:
    segments: tuple[SegmentHighlight, ...] = ()
    located_spools: int = 0
    location_hits: tuple[tuple[int, str, int], ...] = ()


def build_highlight_plan(
    config: WLEDSpoolSearchConfig,
    spools: list[SpoolRef],
    locations: list[WLEDLocation],
) -> HighlightPlan:
    """Map the matched spools onto the WLED ranges of their storage locations."""
    if not config.enabled or not spools or not locations:
        return HighlightPlan()

    location_by_id = {location.id: location for location in locations if location.url}
    matches_by_location: dict[int, list[SpoolRef]] = {}
    for spool in spools:
        if spool.id <= 0 or spool.location_id is None or spool.location_id not in location_by_id:
            continue
        matches_by_location.setdefault(spool.location_id, []).append(spool)
    if not matches_by_location:
        return HighlightPlan()

    highlight_rgb = parse_hex_color(config.color, DEFAULT_HIGHLIGHT_RGB)
    ranges_by_segment: dict[tuple[str, int], list[ActiveRange]] = {}
    location_hits: list[tuple[int, str, int]] = []
    located_ids: set[int] = set()

    for location_id in sorted(matches_by_location):
        matched = matches_by_location[location_id]
        location = location_by_id[location_id]
        matched_ids = {spool.id for spool in matched}
        if config.spool_color and len(matched_ids) == 1:
            only = next(spool for spool in matched if spool.id in matched_ids)
            spool_rgb = parse_hex_color_optional(only.rgba)
            rgb = highlight_rgb if spool_rgb is None else ensure_visible_spool_color(spool_rgb, highlight_rgb)
        else:
            # Fixed colour, also when several matching spools share this
            # location (no picking one spool's colour).
            rgb = highlight_rgb
        ranges_by_segment.setdefault((location.url, location.segment), []).append(
            ActiveRange(first_led=location.first_led, led_count=location.led_count, rgb=rgb)
        )
        location_hits.append((location.id, location.name, len(matched_ids)))
        located_ids.update(matched_ids)

    segments = tuple(
        SegmentHighlight(
            url=url,
            segment_id=segment_id,
            ranges=tuple(sorted(ranges, key=lambda item: (item.first_led, item.led_count, item.rgb))),
        )
        for (url, segment_id), ranges in sorted(ranges_by_segment.items())
    )
    return HighlightPlan(segments=segments, located_spools=len(located_ids), location_hits=tuple(location_hits))


# ── WLED payloads ────────────────────────────────────────────────────────────


def render_segment(
    segment: SegmentHighlight,
    config: WLEDSpoolSearchConfig,
    previous_span: tuple[int, int] | None = None,
) -> tuple[tuple[int, int], list[tuple[int, list[str]]]]:
    """Render one segment's LED colours as ``(span, [(start_index, colors), ...])``.

    The area from the lowest to the highest LED ever lit on this segment is
    rendered: active location ranges get their colour, everything else becomes
    black. This clears ranges that stopped matching (and LEDs lit by an earlier
    search in the same segment) while the segment stays frozen.
    """
    if not segment.ranges:
        return (0, 0), []
    active_low = min(item.first_led for item in segment.ranges)
    active_high = max(item.first_led + item.led_count for item in segment.ranges)
    low, high = active_low, active_high
    if previous_span is not None:
        low = min(low, previous_span[0])
        high = max(high, previous_span[1])
    if high <= low:
        return (0, 0), []

    colors = ["000000"] * (high - low)
    for item in segment.ranges:
        color = scale_color(item.rgb, config.brightness)
        for index in range(item.first_led, item.first_led + item.led_count):
            position = index - low
            if 0 <= position < len(colors):
                colors[position] = color

    chunks: list[tuple[int, list[str]]] = []
    for offset in range(0, len(colors), MAX_COLORS_PER_REQUEST):
        chunks.append((low + offset, colors[offset : offset + MAX_COLORS_PER_REQUEST]))
    return (low, high), chunks


def build_update_payloads(
    segments: list[SegmentHighlight] | tuple[SegmentHighlight, ...],
    config: WLEDSpoolSearchConfig,
    lit_spans: dict[tuple[str, int], tuple[int, int]],
) -> tuple[list[dict], dict[tuple[str, int], tuple[int, int]]]:
    """Build ``/json/state`` payloads for all segments of one controller.

    Every chunk carries WLED's start-index prefix (``[start, "RRGGBB", ...]``).
    Requests are bounded to 256 colours and split into sequential payloads when
    a segment or several segments on the same controller need more.
    """
    payloads: list[dict] = []
    new_spans: dict[tuple[str, int], tuple[int, int]] = {}
    current: list[dict] = []
    current_colors = 0

    def flush() -> None:
        nonlocal current, current_colors
        if current:
            payloads.append({"seg": current})
            current = []
            current_colors = 0

    for segment in segments:
        key = (segment.url, segment.segment_id)
        span, chunks = render_segment(segment, config, lit_spans.get(key))
        if not chunks:
            continue
        new_spans[key] = span
        for start_index, colors in chunks:
            if current and current_colors + len(colors) > MAX_COLORS_PER_REQUEST:
                flush()
            current.append({"id": segment.segment_id, "i": [start_index, *colors]})
            current_colors += len(colors)
    flush()
    return payloads, new_spans


# ── Manager ─────────────────────────────────────────────────────────────────


class WLEDSpoolSearchManager:
    """Owns the active search highlight, the WLED calls and the expiry timer."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        debounce_seconds: float = 0.12,
        tick_seconds: float = 0.1,
        retry_seconds: float = 2.0,
        expiry_seconds: float = DEFAULT_EXPIRY_SECONDS,
    ):
        self._client = client
        self._owns_client = client is None
        self.debounce_seconds = debounce_seconds
        self.tick_seconds = tick_seconds
        self.retry_seconds = retry_seconds
        self.expiry_seconds = expiry_seconds

        self._config = WLEDSpoolSearchConfig()
        self._active_ids: tuple[int, ...] = ()
        self._active_spools: list[SpoolRef] = []
        self._active_locations: list[WLEDLocation] = []
        self._plan = HighlightPlan()

        # Segments we froze with per-LED frames and still have to unfreeze, and
        # the LED span lit on each of them (so a later search in the same
        # segment clears what is no longer matching).
        self._touched: set[tuple[str, int]] = set()
        self._lit_spans: dict[tuple[str, int], tuple[int, int]] = {}
        # Controllers we switched on for the current highlight. WLED must be on
        # before individual LED colours are sent (see its JSON API notes).
        self._powered_on: set[str] = set()
        self._retry_after: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._unreachable: set[str] = set()

        self._generation = 0
        self._worker: asyncio.Task | None = None
        self._expiry_handle: asyncio.TimerHandle | None = None
        self._expiry_token = 0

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
        self._plan = (
            build_highlight_plan(config, self._active_spools, self._active_locations)
            if config.enabled and self._active_ids
            else HighlightPlan()
        )
        self._reschedule()
        return config

    def reset(self) -> None:
        """Return to defaults and drop any active highlight."""
        self._config = WLEDSpoolSearchConfig()
        self._active_ids = ()
        self._active_spools = []
        self._active_locations = []
        self._plan = HighlightPlan()
        self._retry_after.clear()
        self._failures.clear()
        self._unreachable.clear()
        self._reschedule()

    def clear(self) -> WLEDSpoolHighlightResponse:
        """Clear the active search and release all highlighted segments."""
        return self.set_search([], [], [])

    def set_search(
        self,
        spool_ids: list[int],
        spools: list[SpoolRef],
        locations: list[WLEDLocation],
    ) -> WLEDSpoolHighlightResponse:
        """Set the spools matching the current Filament search (empty = clear)."""
        ids = tuple(dict.fromkeys(int(spool_id) for spool_id in spool_ids if int(spool_id) > 0))
        spool_list = list(spools) if ids else []
        location_list = list(locations) if ids else []
        plan = (
            build_highlight_plan(self._config, spool_list, location_list)
            if self._config.enabled and ids
            else HighlightPlan()
        )

        # The inventory page refreshes the highlight periodically while a
        # search stays open. An unchanged plan only extends the expiry timer;
        # no extra LED frames are sent.
        if plan.segments and plan == self._plan:
            self._active_ids = ids
            self._active_spools = spool_list
            self._active_locations = location_list
            self._arm_expiry()
            return self.summary()

        self._active_ids = ids
        self._active_spools = spool_list
        self._active_locations = location_list
        self._plan = plan
        # A new search/clear is a fresh state change: try right away instead of
        # waiting for an older backoff window to expire.
        self._retry_after.clear()
        self._failures.clear()
        self._reschedule()
        return self.summary()

    def summary(self) -> WLEDSpoolHighlightResponse:
        return WLEDSpoolHighlightResponse(
            active=bool(self._plan.segments),
            matched_spools=len(self._active_spools),
            located_spools=self._plan.located_spools,
            locations=[
                WLEDSpoolLocationHit(location_id=location_id, name=name, count=count)
                for location_id, name, count in self._plan.location_hits
            ],
        )

    # ── server-side expiry ──────────────────────────────────────────────

    def _arm_expiry(self) -> None:
        self._cancel_expiry()
        if self.expiry_seconds <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no running loop (e.g. bare config at import time)
            return
        self._expiry_token += 1
        token = self._expiry_token
        self._expiry_handle = loop.call_later(self.expiry_seconds, self._on_expiry_fired, token)

    def _cancel_expiry(self) -> None:
        self._expiry_token += 1
        handle = self._expiry_handle
        self._expiry_handle = None
        if handle is not None:
            handle.cancel()

    def _on_expiry_fired(self, token: int) -> None:
        self._expiry_handle = None
        if token != self._expiry_token or not self._plan.segments:
            return
        spawn_background_task(self._expire(token), name="wled-spool-search-expiry")

    async def _expire(self, token: int) -> None:
        if token != self._expiry_token or not self._plan.segments:
            return
        self._expiry_token += 1  # consume this token
        self._active_ids = ()
        self._active_spools = []
        self._active_locations = []
        self._plan = HighlightPlan()
        self._retry_after.clear()
        self._failures.clear()
        self._reschedule()

    # ── worker ──────────────────────────────────────────────────────────

    def _reschedule(self) -> None:
        self._generation += 1
        self._cancel_worker()
        self._cancel_expiry()
        if self._plan.segments:
            self._arm_expiry()
        if self._plan.segments or self._touched:
            self._worker = spawn_background_task(self._run(self._generation), name="wled-spool-search")

    def _cancel_worker(self) -> None:
        task = self._worker
        self._worker = None
        if task is not None and not task.done():
            task.cancel()

    def _segments_by_url(self) -> dict[str, tuple[SegmentHighlight, ...]]:
        grouped: dict[str, list[SegmentHighlight]] = {}
        for segment in self._plan.segments:
            grouped.setdefault(segment.url, []).append(segment)
        return {url: tuple(segments) for url, segments in grouped.items()}

    async def _run(self, generation: int) -> None:
        await asyncio.sleep(self.debounce_seconds)
        if generation != self._generation:
            return
        synced: set[str] = set()
        while generation == self._generation:
            segments_by_url = self._segments_by_url()
            pending: set[str] = set()
            for url, segments in segments_by_url.items():
                if segments and url not in synced:
                    pending.add(url)
            pending.update(url for url, _segment in self._touched)
            if not pending:
                return
            now = time.monotonic()
            await asyncio.gather(
                *(self._sync_url(url, segments_by_url.get(url, ()), synced, now) for url in sorted(pending))
            )
            if generation != self._generation:
                return
            await asyncio.sleep(self.tick_seconds)

    async def _sync_url(
        self,
        url: str,
        segments: tuple[SegmentHighlight, ...],
        synced: set[str],
        now: float,
    ) -> None:
        if self._retry_after.get(url, 0.0) > now:
            return

        active_segment_ids = {segment.segment_id for segment in segments}
        stale = sorted(
            segment_id for u, segment_id in self._touched if u == url and segment_id not in active_segment_ids
        )
        need_frames = bool(segments) and url not in synced
        if not need_frames and not stale:
            return

        payloads: list[dict] = [{"seg": [{"id": segment_id, "frz": False}]} for segment_id in stale]
        new_spans: dict[tuple[str, int], tuple[int, int]] = {}
        if need_frames:
            frames, new_spans = build_update_payloads(segments, self._config, self._lit_spans)
            if url not in self._powered_on:
                payloads.append({"on": True, "tt": 0})
            payloads.extend(frames)
            # Remember the segments and spans before sending: if the request is
            # cancelled half-way (e.g. a new search arrives) or a later chunk
            # fails, LEDs that were already lit must still be cleared by the
            # next search. Keep the older span included until the update has
            # succeeded.
            for segment in segments:
                self._touched.add((url, segment.segment_id))
            for key, span in new_spans.items():
                previous = self._lit_spans.get(key)
                if previous is not None:
                    span = (min(previous[0], span[0]), max(previous[1], span[1]))
                self._lit_spans[key] = span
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
                self._lit_spans.pop((url, segment_id), None)
            if need_frames:
                for key, span in new_spans.items():
                    self._lit_spans[key] = span
                self._powered_on.add(url)
                synced.add(url)
            if not segments and not any(u == url for u, _segment in self._touched):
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

        raw_leds = payload.get("leds")
        if not isinstance(raw_leds, dict):
            raw_leds = {}
        count_value = raw_leds.get("count")
        max_segments_value = raw_leds.get("maxseg")
        led_count = count_value if isinstance(count_value, int) else None
        max_segments = max_segments_value if isinstance(max_segments_value, int) else None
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
        self._cancel_expiry()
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
        self._lit_spans.clear()
        self._powered_on.clear()
        self._retry_after.clear()
        self._failures.clear()
        self._unreachable.clear()
        self._active_ids = ()
        self._active_spools = []
        self._active_locations = []
        self._plan = HighlightPlan()
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


wled_spool_search_manager = WLEDSpoolSearchManager()
