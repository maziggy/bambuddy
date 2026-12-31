import asyncio
import json

import httpx
import pytest

from backend.app.schemas.wled_spool_search import (
    LocationWLEDConfig,
    WLEDSpoolSearchConfig,
)
from backend.app.services.wled import WLEDResponseError
from backend.app.services.wled_spool_search import (
    ActiveRange,
    SegmentHighlight,
    SpoolRef,
    WLEDLocation,
    WLEDSpoolSearchManager,
    build_highlight_plan,
    build_update_payloads,
    ensure_visible_spool_color,
    parse_hex_color,
    parse_hex_color_optional,
    render_segment,
    scale_color,
)

# ── Helpers ──────────────────────────────────────────────────────────────────


def make_location(
    location_id: int = 1,
    name: str = "Billy-01 R4C1",
    url: str = "http://wled.local",
    segment: int = 0,
    first_led: int = 0,
    led_count: int = 4,
) -> WLEDLocation:
    return WLEDLocation(
        id=location_id,
        name=name,
        url=url,
        segment=segment,
        first_led=first_led,
        led_count=led_count,
    )


def make_config(**overrides) -> WLEDSpoolSearchConfig:
    values = {"enabled": True, "brightness": 100, "color": "#00E676", "spool_color": False}
    values.update(overrides)
    return WLEDSpoolSearchConfig(**values)


async def wait_for(predicate, timeout: float = 2.0, interval: float = 0.01) -> bool:
    """Poll *predicate* until true; avoids flaky fixed sleeps under CI load."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if predicate():
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval)


# ── Configuration and schemas ────────────────────────────────────────────────


def test_config_defaults_and_legacy_fields_are_ignored():
    default = WLEDSpoolSearchConfig()
    assert default.enabled is False
    assert default.brightness == 100
    assert default.color == "#00E676"
    assert default.spool_color is False

    migrated = WLEDSpoolSearchConfig.model_validate(
        {
            "enabled": True,
            "brightness": 60,
            "color": "#ff0000",
            "spool_color": True,
            # Fields of the earlier shelf-grid prototype are ignored.
            "location_format": "{shelf} Row {row} Col {col}",
            "pulse": True,
            "shelves": [{"name": "Billy-01"}],
        }
    )
    assert migrated.enabled is True
    assert migrated.brightness == 60
    assert migrated.color == "#FF0000"
    assert migrated.spool_color is True
    assert not hasattr(migrated, "shelves")


@pytest.mark.parametrize("color", ["00E676", "#00E67", "#GGGGGG", "green"])
def test_config_rejects_invalid_colors(color):
    with pytest.raises(ValueError):
        WLEDSpoolSearchConfig(color=color)


@pytest.mark.parametrize("brightness", [-1, 101])
def test_config_rejects_invalid_brightness(brightness):
    with pytest.raises(ValueError):
        WLEDSpoolSearchConfig(brightness=brightness)


def test_location_wled_config_defaults_and_normalisation():
    config = LocationWLEDConfig(url=" http://wled.local/ ", led_count=12)
    assert config.url == "http://wled.local"
    assert config.segment == 0
    assert config.first_led == 0
    assert config.led_count == 12

    edge = LocationWLEDConfig(url="http://wled.local", segment=31, first_led=1199, led_count=1)
    assert edge.first_led + edge.led_count == 1200


@pytest.mark.parametrize(
    "url",
    [
        "ftp://wled.local",
        "http://169.254.169.254",
        "http://user:pass@wled.local",
        "http://2130706433",
        "javascript:alert(1)",
        "   ",
    ],
)
def test_location_wled_config_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        LocationWLEDConfig(url=url, led_count=5)


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "http://wled.local"},  # led_count missing
        {"url": "http://wled.local", "led_count": 0},
        {"url": "http://wled.local", "led_count": 1201},
        {"url": "http://wled.local", "led_count": 1, "first_led": -1},
        {"url": "http://wled.local", "led_count": 1, "first_led": 1200},
        {"url": "http://wled.local", "led_count": 5, "segment": 32},
        {"url": "http://wled.local", "led_count": 5, "segment": -1},
        {"url": "http://wled.local", "led_count": 5, "first_led": 1198},  # 1203 > 1200
    ],
)
def test_location_wled_config_rejects_out_of_range_values(overrides):
    with pytest.raises(ValueError):
        LocationWLEDConfig(**overrides)


# ── Colours ──────────────────────────────────────────────────────────────────


def test_parse_hex_color_accepts_rgb_rgba_and_falls_back():
    fallback = (1, 2, 3)
    assert parse_hex_color("#00E676", fallback) == (0, 230, 118)
    assert parse_hex_color("00e676", fallback) == (0, 230, 118)
    assert parse_hex_color("FF0000FF", fallback) == (255, 0, 0)
    assert parse_hex_color("#11223380", fallback) == (17, 34, 51)
    assert parse_hex_color(None, fallback) == fallback
    assert parse_hex_color("", fallback) == fallback
    assert parse_hex_color("#12", fallback) == fallback
    assert parse_hex_color("ZZZZZZ", fallback) == fallback


def test_parse_hex_color_optional_returns_none_for_invalid_values():
    assert parse_hex_color_optional("#00E676") == (0, 230, 118)
    assert parse_hex_color_optional("FF0000FF") == (255, 0, 0)
    assert parse_hex_color_optional(None) is None
    assert parse_hex_color_optional("") is None
    assert parse_hex_color_optional("#12") is None
    assert parse_hex_color_optional("ZZZZZZ") is None


@pytest.mark.parametrize(
    "rgb",
    [
        (0, 0, 0),
        (26, 26, 26),
        (51, 51, 51),
        (64, 64, 64),
        (10, 10, 12),  # very dark slight blue tint (#0A0A0C)
        (20, 22, 26),  # very dark blue tint (#14161A)
    ],
)
def test_ensure_visible_spool_color_falls_back_for_very_dark_colours(rgb):
    fallback = (0, 230, 118)
    assert ensure_visible_spool_color(rgb, fallback) == fallback


@pytest.mark.parametrize(
    ("rgb", "expected"),
    [
        ((96, 72, 48), (128, 96, 64)),  # dark brown keeps its hue, scaled up
        ((80, 0, 0), (128, 0, 0)),
        ((0, 0, 80), (0, 0, 128)),
        ((34, 52, 68), (64, 98, 128)),
    ],
)
def test_ensure_visible_spool_color_raises_minimum_brightness(rgb, expected):
    assert ensure_visible_spool_color(rgb, (0, 230, 118)) == expected


@pytest.mark.parametrize("rgb", [(0, 230, 118), (255, 0, 0), (128, 128, 128), (230, 230, 230)])
def test_ensure_visible_spool_color_keeps_bright_colours(rgb):
    assert ensure_visible_spool_color(rgb, (0, 230, 118)) == rgb


def test_scale_color_applies_brightness():
    assert scale_color((0, 230, 118), 100) == "00E676"
    assert scale_color((0, 230, 118), 50) == "00733B"
    assert scale_color((17, 34, 51), 50) == "08111A"
    assert scale_color((255, 0, 0), 50) == "800000"
    assert scale_color((0, 230, 118), 0) == "000000"
    assert scale_color((0, 230, 118), 200) == "00E676"


# ── Highlight plan ───────────────────────────────────────────────────────────


def test_build_highlight_plan_maps_locations_and_fixed_colour():
    locations = [
        make_location(2, "Billy-01 R4C2", segment=1, first_led=20, led_count=2),
        make_location(1, "Billy-01 R4C1", segment=0, first_led=10, led_count=2),
    ]
    spools = [SpoolRef(7, 1, "FF0000FF"), SpoolRef(8, 2, "00FF00FF")]
    plan = build_highlight_plan(make_config(), spools, locations)

    assert plan.located_spools == 2
    assert plan.location_hits == ((1, "Billy-01 R4C1", 1), (2, "Billy-01 R4C2", 1))
    assert plan.segments == (
        SegmentHighlight(
            url="http://wled.local",
            segment_id=0,
            ranges=(ActiveRange(10, 2, (0, 230, 118)),),
        ),
        SegmentHighlight(
            url="http://wled.local",
            segment_id=1,
            ranges=(ActiveRange(20, 2, (0, 230, 118)),),
        ),
    )


def test_build_highlight_plan_spool_colour_uses_rgba_with_fallback():
    locations = [
        make_location(1, "A", first_led=0, led_count=1),
        make_location(2, "B", first_led=1, led_count=1),
        make_location(3, "C", first_led=2, led_count=1),
    ]
    spools = [
        SpoolRef(1, 1, "223344FF"),
        SpoolRef(2, 2, None),
        SpoolRef(3, 3, "nope"),
    ]
    plan = build_highlight_plan(make_config(spool_color=True), spools, locations)
    assert len(plan.segments) == 1  # all three locations share segment 0
    assert [item.rgb for item in plan.segments[0].ranges] == [(64, 96, 128), (0, 230, 118), (0, 230, 118)]


def test_build_highlight_plan_falls_back_for_black_and_boosts_dark_spool_colours():
    locations = [
        make_location(1, "A", first_led=0, led_count=1),
        make_location(2, "B", first_led=1, led_count=1),
        make_location(3, "C", first_led=2, led_count=1),
    ]
    spools = [
        SpoolRef(1, 1, "000000FF"),
        SpoolRef(2, 2, "282828FF"),
        SpoolRef(3, 3, "000060FF"),
    ]
    plan = build_highlight_plan(make_config(spool_color=True, color="#FFFF00"), spools, locations)
    assert [item.rgb for item in plan.segments[0].ranges] == [
        (255, 255, 0),
        (255, 255, 0),
        (0, 0, 128),
    ]


def test_build_highlight_plan_applies_user_brightness_after_visible_spool_colour():
    location = make_location(1, "A", first_led=0, led_count=1)
    spool = SpoolRef(1, 1, "000060FF")
    config = make_config(spool_color=True, brightness=50)
    plan = build_highlight_plan(config, [spool], [location])
    assert plan.segments[0].ranges[0].rgb == (0, 0, 128)
    span, chunks = render_segment(plan.segments[0], config, None)
    assert span == (0, 1)
    assert chunks == [(0, ["000040"])]


def test_build_highlight_plan_multiple_spools_in_one_location_use_fixed_colour():
    locations = [make_location(1, "Shelf A", first_led=0, led_count=3)]
    spools = [SpoolRef(1, 1, "FF0000FF"), SpoolRef(2, 1, "0000FFFF")]
    plan = build_highlight_plan(make_config(spool_color=True, color="#FFFF00"), spools, locations)
    assert plan.segments[0].ranges == (ActiveRange(0, 3, (255, 255, 0)),)
    assert plan.location_hits == ((1, "Shelf A", 2),)
    assert plan.located_spools == 2


def test_build_highlight_plan_ignores_unmatched_spools_and_locations():
    locations = [
        make_location(1, "Configured", first_led=0, led_count=1),
        make_location(2, "Unknown URL", url="", first_led=0, led_count=1),
    ]
    spools = [
        SpoolRef(1, None, None),  # no location
        SpoolRef(2, 99, "FF0000FF"),  # location not configured (or no WLED settings)
        SpoolRef(3, 2, "FF0000FF"),  # location without URL is not usable
        SpoolRef(0, 1, "FF0000FF"),  # invalid spool id
        SpoolRef(4, 1, None),  # one real match
    ]
    plan = build_highlight_plan(make_config(), spools, locations)
    assert plan.located_spools == 1
    assert plan.location_hits == ((1, "Configured", 1),)
    assert [segment.segment_id for segment in plan.segments] == [0]


def test_build_highlight_plan_groups_locations_in_the_same_segment():
    locations = [
        make_location(1, "Cell 1", segment=0, first_led=0, led_count=2),
        make_location(2, "Cell 2", segment=0, first_led=4, led_count=2),
        make_location(3, "Cell 3", segment=1, first_led=0, led_count=1),
    ]
    spools = [SpoolRef(1, 1, None), SpoolRef(2, 2, None), SpoolRef(3, 3, None)]
    plan = build_highlight_plan(make_config(), spools, locations)
    by_seg = {segment.segment_id: segment for segment in plan.segments}
    assert len(plan.segments) == 2
    assert [item.first_led for item in by_seg[0].ranges] == [0, 4]
    assert by_seg[1].ranges[0].first_led == 0


def test_build_highlight_plan_returns_empty_when_disabled_or_unmatched():
    locations = [make_location()]
    spools = [SpoolRef(1, 1, None)]
    assert build_highlight_plan(make_config(enabled=False), spools, locations) == build_highlight_plan(
        make_config(), [], []
    )
    empty = build_highlight_plan(make_config(), [SpoolRef(1, None, None)], locations)
    assert empty.segments == ()
    assert empty.located_spools == 0
    assert empty.location_hits == ()


def test_build_highlight_plan_is_stable_for_refresh_comparison():
    locations = [make_location(1, first_led=4, led_count=2), make_location(2, first_led=0, led_count=2)]
    spools = [SpoolRef(1, 2, None), SpoolRef(2, 1, None)]
    config = make_config()
    first = build_highlight_plan(config, spools, locations)
    second = build_highlight_plan(config, list(reversed(spools)), list(reversed(locations)))
    assert first == second
    assert [item.first_led for item in first.segments[0].ranges] == [0, 4]


# ── Rendering and WLED payloads ──────────────────────────────────────────────


def test_render_segment_starts_at_first_led_without_touching_other_leds():
    segment = SegmentHighlight(
        url="http://wled.local",
        segment_id=2,
        ranges=(ActiveRange(first_led=10, led_count=2, rgb=(255, 0, 0)),),
    )
    span, chunks = render_segment(segment, make_config(brightness=50), previous_span=None)
    assert span == (10, 12)
    assert chunks == [(10, ["800000", "800000"])]

    payloads, new_spans = build_update_payloads([segment], make_config(brightness=50), {})
    assert payloads == [{"seg": [{"id": 2, "i": [10, "800000", "800000"]}]}]
    assert new_spans == {("http://wled.local", 2): (10, 12)}


def test_render_segment_clears_previous_span_when_location_range_changes():
    segment = SegmentHighlight(
        url="http://wled.local",
        segment_id=0,
        ranges=(ActiveRange(first_led=4, led_count=2, rgb=(0, 230, 118)),),
    )
    config = make_config()
    # Earlier search lit LEDs 0..1; the new search lights 4..5 in the same segment.
    span, chunks = render_segment(segment, config, previous_span=(0, 2))
    assert span == (0, 6)
    assert chunks == [(0, ["000000", "000000", "000000", "000000", "00E676", "00E676"])]

    # A previous span after the new range is covered too.
    span2, chunks2 = render_segment(
        SegmentHighlight(url="http://wled.local", segment_id=0, ranges=(ActiveRange(6, 1, (0, 230, 118)),)),
        config,
        previous_span=(10, 12),
    )
    assert span2 == (6, 12)
    assert chunks2 == [(6, ["00E676", "000000", "000000", "000000", "000000", "000000"])]


def test_build_update_payloads_combines_segments_of_one_controller():
    segments = [
        SegmentHighlight(url="http://wled.local", segment_id=0, ranges=(ActiveRange(0, 2, (255, 0, 0)),)),
        SegmentHighlight(url="http://wled.local", segment_id=3, ranges=(ActiveRange(0, 1, (0, 0, 255)),)),
    ]
    payloads, spans = build_update_payloads(segments, make_config(), {})
    assert payloads == [
        {
            "seg": [
                {"id": 0, "i": [0, "FF0000", "FF0000"]},
                {"id": 3, "i": [0, "0000FF"]},
            ]
        }
    ]
    assert spans == {
        ("http://wled.local", 0): (0, 2),
        ("http://wled.local", 3): (0, 1),
    }


def test_build_update_payloads_chunks_at_256_colours():
    segment = SegmentHighlight(
        url="http://wled.local",
        segment_id=1,
        ranges=(ActiveRange(first_led=0, led_count=300, rgb=(0, 230, 118)),),
    )
    payloads, spans = build_update_payloads([segment], make_config(), {})
    assert spans == {("http://wled.local", 1): (0, 300)}
    assert len(payloads) == 2
    first = payloads[0]["seg"][0]
    second = payloads[1]["seg"][0]
    assert first["id"] == second["id"] == 1
    assert first["i"] == [0, *["00E676"] * 256]
    assert second["i"] == [256, *["00E676"] * 44]


def test_build_update_payloads_splits_segments_when_budget_is_full():
    segments = [
        SegmentHighlight(url="http://wled.local", segment_id=0, ranges=(ActiveRange(0, 200, (255, 0, 0)),)),
        SegmentHighlight(url="http://wled.local", segment_id=1, ranges=(ActiveRange(0, 100, (0, 0, 255)),)),
    ]
    payloads, _spans = build_update_payloads(segments, make_config(), {})
    assert len(payloads) == 2
    assert [entry["id"] for entry in payloads[0]["seg"]] == [0]
    assert [entry["id"] for entry in payloads[1]["seg"]] == [1]
    assert payloads[1]["seg"][0]["i"][0] == 0


def test_render_segment_without_ranges_returns_nothing():
    empty = SegmentHighlight(url="http://wled.local", segment_id=0, ranges=())
    assert render_segment(empty, make_config(), None) == ((0, 0), [])
    payloads, spans = build_update_payloads([empty], make_config(), {})
    assert payloads == [] and spans == {}


# ── Manager behaviour ────────────────────────────────────────────────────────


class Recorder:
    def __init__(self, *, fail_first: int = 0, status: int = 200, info: dict | None = None):
        self.requests: list[tuple[str, str, dict | None]] = []
        self.fail_first = fail_first
        self.status = status
        self.info = info or {"name": "Shelf LEDs", "ver": "0.15.0", "leds": {"count": 300, "maxseg": 16}}

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, payload))
        if request.url.path == "/json/info":
            return httpx.Response(200, json=self.info)
        if self.fail_first > 0:
            self.fail_first -= 1
            raise httpx.ConnectError("offline", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"})
        return httpx.Response(200, json={"success": True})

    @property
    def states(self) -> list[dict]:
        return [
            payload
            for method, path, payload in self.requests
            if method == "POST" and path == "/json/state" and payload is not None
        ]

    @property
    def led_frames(self) -> list[dict]:
        return [frame for frame in self.states if any("i" in seg for seg in frame.get("seg", []))]

    def led_values(self, segment_id: int = 0) -> list[str | int]:
        frame = self.led_frames[-1]
        for seg in frame["seg"]:
            if seg.get("id") == segment_id:
                return seg["i"]
        raise AssertionError(f"segment {segment_id} not in {frame}")


class GatedTransport(httpx.AsyncBaseTransport):
    """Holds the first LED frame request open to simulate WLED still answering."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        self.first_frame_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self._frames = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, payload))
        if (
            request.method == "POST"
            and request.url.path == "/json/state"
            and isinstance(payload, dict)
            and any("i" in seg for seg in payload.get("seg", []))
        ):
            self._frames += 1
            if self._frames == 1:
                self.first_frame_started.set()
                await self.release_first.wait()
        return httpx.Response(200, json={"success": True}, request=request)


@pytest.fixture
async def make_manager():
    created: list[tuple[WLEDSpoolSearchManager, httpx.AsyncClient]] = []

    def _make(recorder: Recorder, **overrides) -> WLEDSpoolSearchManager:
        client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
        manager = WLEDSpoolSearchManager(
            client=client,
            debounce_seconds=overrides.pop("debounce_seconds", 0.01),
            tick_seconds=overrides.pop("tick_seconds", 0.01),
            retry_seconds=overrides.pop("retry_seconds", 0.04),
            expiry_seconds=overrides.pop("expiry_seconds", 60.0),
            **overrides,
        )
        created.append((manager, client))
        return manager

    yield _make
    for manager, client in created:
        await manager.shutdown()
        await client.aclose()


async def test_manager_highlights_then_unfreezes_on_clear(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config())
    location = make_location(5, "Billy-01 R4C1", first_led=10, led_count=2)

    summary = manager.set_search([1], [SpoolRef(1, 5, None)], [location])
    assert summary.active is True
    assert summary.matched_spools == 1
    assert summary.located_spools == 1
    assert [(hit.location_id, hit.name, hit.count) for hit in summary.locations] == [(5, "Billy-01 R4C1", 1)]

    assert await wait_for(lambda: bool(recorder.led_frames))
    assert recorder.states[0] == {"on": True, "tt": 0}
    assert recorder.states[1] == {"seg": [{"id": 0, "i": [10, "00E676", "00E676"]}]}
    # No pulse: the highlight is sent once and then stays put.
    count = len(recorder.states)
    await asyncio.sleep(0.05)
    assert len(recorder.states) == count
    assert count == 2

    cleared = manager.clear()
    assert cleared.active is False
    assert cleared.locations == []
    assert await wait_for(lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]})
    assert manager._touched == set()
    assert manager._lit_spans == {}
    count = len(recorder.requests)
    await asyncio.sleep(0.04)
    assert len(recorder.requests) == count


async def test_manager_uses_spool_colour_and_fixed_colour_for_multiple_matches(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config(spool_color=True, brightness=50))
    locations = [
        make_location(1, "A", first_led=0, led_count=1),
        make_location(2, "B", first_led=2, led_count=1),
        make_location(3, "C", first_led=4, led_count=1),
    ]
    spools = [
        SpoolRef(1, 1, "FF0000FF"),  # single match at A: spool colour, half brightness
        SpoolRef(2, 2, "3366CCFF"),  # single match at B
        SpoolRef(3, 3, "00FF00FF"),  # two matches at C -> fixed highlight colour
        SpoolRef(4, 3, "0000FFFF"),
    ]
    summary = manager.set_search([1, 2, 3, 4], spools, locations)
    assert summary.located_spools == 4
    assert [(hit.location_id, hit.count) for hit in summary.locations] == [(1, 1), (2, 1), (3, 2)]

    assert await wait_for(lambda: bool(recorder.led_frames))
    # Span 0..5: A gets half red, LEDs 1/3 are black gaps, B gets half 3366CC,
    # C (two matching spools) gets the fixed highlight colour at half brightness.
    assert recorder.led_values(0) == [0, "800000", "000000", "1A3366", "000000", "00733B"]


async def test_manager_returns_inactive_without_wled_locations(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config())

    summary = manager.set_search([1], [SpoolRef(1, None, None)], [])
    assert summary.active is False
    assert summary.matched_spools == 1
    assert summary.located_spools == 0
    assert summary.locations == []
    await asyncio.sleep(0.04)
    assert recorder.requests == []


async def test_manager_clears_old_range_when_search_changes_in_same_segment(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config())
    locations = [
        make_location(1, "Cell 1", segment=0, first_led=0, led_count=2),
        make_location(2, "Cell 2", segment=0, first_led=4, led_count=2),
    ]

    manager.set_search([1], [SpoolRef(1, 1, None)], locations)
    assert await wait_for(lambda: bool(recorder.led_frames))
    assert recorder.led_values(0) == [0, "00E676", "00E676"]

    manager.set_search([2], [SpoolRef(2, 2, None)], locations)
    assert await wait_for(lambda: len(recorder.led_frames) >= 2)
    # LEDs 0..1 are cleared, LED 2..3 were never lit and stay black, 4..5 light up.
    assert recorder.led_values(0) == [0, "000000", "000000", "000000", "000000", "00E676", "00E676"]
    # The segment stayed frozen throughout; only one unfreeze happens on clear.
    assert sum(1 for state in recorder.states if state.get("seg", [{}])[0].get("frz") is False) == 0

    manager.clear()
    assert await wait_for(lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]})
    assert await wait_for(lambda: manager._touched == set())


async def test_manager_follows_search_to_another_segment_on_shared_controller(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config())
    locations = [
        make_location(1, "A", url="http://shared.local", segment=0, first_led=0, led_count=2),
        make_location(2, "B", url="http://shared.local", segment=1, first_led=0, led_count=2),
    ]

    manager.set_search([1], [SpoolRef(1, 1, None)], locations)
    assert await wait_for(lambda: any(seg.get("id") == 0 for frame in recorder.led_frames for seg in frame["seg"]))

    manager.set_search([2], [SpoolRef(2, 2, None)], locations)
    assert await wait_for(
        lambda: (
            {"seg": [{"id": 0, "frz": False}]} in recorder.states
            and any(seg.get("id") == 1 for frame in recorder.led_frames for seg in frame["seg"])
        )
    )
    assert manager._touched == {("http://shared.local", 1)}
    assert ("http://shared.local", 0) not in manager._lit_spans

    before = len(recorder.states)
    manager.clear()
    assert await wait_for(lambda: {"seg": [{"id": 1, "frz": False}]} in recorder.states[before:])
    assert await wait_for(lambda: manager._touched == set())
    assert {"seg": [{"id": 0, "frz": False}]} not in recorder.states[before:]


async def test_manager_handles_multiple_controllers(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config())
    locations = [
        make_location(1, "A", url="http://wled-a.local", segment=0, first_led=0, led_count=1),
        make_location(2, "B", url="http://wled-b.local", segment=3, first_led=5, led_count=1),
    ]
    summary = manager.set_search([1, 2], [SpoolRef(1, 1, None), SpoolRef(2, 2, None)], locations)
    assert summary.located_spools == 2
    assert await wait_for(lambda: len(recorder.led_frames) == 2)
    endpoints = {(method, path) for method, path, _payload in recorder.requests}
    assert endpoints == {("POST", "/json/state")}
    # Both controllers get their own on + frame pair (one POST each, no shared URL mixing).
    seg_ids = {seg["id"] for frame in recorder.led_frames for seg in frame["seg"]}
    assert seg_ids == {0, 3}

    manager.clear()
    assert await wait_for(
        lambda: (
            {"seg": [{"id": 0, "frz": False}]} in recorder.states
            and {"seg": [{"id": 3, "frz": False}]} in recorder.states
        )
    )


async def test_manager_debounces_rapid_search_changes(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder, debounce_seconds=0.05)
    manager.configure(make_config())
    locations = [
        make_location(1, "A", first_led=0, led_count=1),
        make_location(2, "B", first_led=2, led_count=1),
        make_location(3, "C", first_led=4, led_count=1),
    ]
    for location_id in (1, 2, 3):
        manager.set_search([location_id], [SpoolRef(location_id, location_id, None)], locations)
        await asyncio.sleep(0.01)

    assert await wait_for(lambda: bool(recorder.led_frames))
    await asyncio.sleep(0.03)
    # Only the last search reached WLED: its range starts at LED 4.
    assert len(recorder.led_frames) == 1
    assert recorder.led_values(0) == [4, "00E676"]
    assert recorder.states.count({"on": True, "tt": 0}) == 1


async def test_manager_remembers_lit_span_when_second_search_arrives_before_first_answer():
    transport = GatedTransport()
    client = httpx.AsyncClient(transport=transport)
    manager = WLEDSpoolSearchManager(client=client, debounce_seconds=0.01, tick_seconds=0.01)
    locations = [
        make_location(1, "A", segment=0, first_led=0, led_count=2),
        make_location(2, "B", segment=0, first_led=10, led_count=2),
    ]
    try:
        manager.configure(make_config())
        manager.set_search([1], [SpoolRef(1, 1, None)], locations)
        await asyncio.wait_for(transport.first_frame_started.wait(), timeout=2.0)
        # A second search arrives while WLED is still answering the first frame.
        manager.set_search([2], [SpoolRef(2, 2, None)], locations)

        def frame_requests() -> list[dict]:
            return [
                payload
                for method, path, payload in transport.requests
                if method == "POST"
                and path == "/json/state"
                and isinstance(payload, dict)
                and any("i" in seg for seg in payload.get("seg", []))
            ]

        assert await wait_for(lambda: len(frame_requests()) >= 2)
        seg = next(entry for entry in frame_requests()[-1]["seg"] if entry.get("id") == 0)
        # LEDs 0..1 lit/possibly lit by the first unanswered search are cleared
        # before LEDs 10..11 of the second search light up.
        assert seg["i"] == [0, *["000000"] * 10, *["00E676"] * 2]
    finally:
        transport.release_first.set()
        await manager.shutdown()
        await client.aclose()


async def test_manager_expires_highlight_server_side(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder, expiry_seconds=0.12)
    manager.configure(make_config())
    location = make_location(1, first_led=0, led_count=2)

    manager.set_search([1], [SpoolRef(1, 1, None)], [location])
    assert await wait_for(lambda: bool(recorder.led_frames))
    assert manager.summary().active is True
    # Without a refresh the server unfreezes the segment after the expiry time.
    assert await wait_for(
        lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]},
        timeout=1.0,
    )
    assert await wait_for(lambda: manager.summary().active is False)
    assert manager.summary().matched_spools == 0
    assert manager._touched == set()

    # The same search after expiry starts a fresh highlight.
    frames_before = len(recorder.led_frames)
    manager.set_search([1], [SpoolRef(1, 1, None)], [location])
    assert await wait_for(lambda: len(recorder.led_frames) > frames_before)


async def test_manager_refresh_extends_expiry_without_resending(make_manager):
    recorder = Recorder()
    expiry = 0.5
    manager = make_manager(recorder, expiry_seconds=expiry)
    manager.configure(make_config())
    location = make_location(1, first_led=0, led_count=2)
    spool = SpoolRef(1, 1, None)
    loop = asyncio.get_running_loop()
    started = loop.time()

    manager.set_search([1], [spool], [location])
    assert await wait_for(lambda: bool(recorder.led_frames))
    frames_after_first = len(recorder.led_frames)
    await asyncio.sleep(expiry * 0.5)
    refreshed = loop.time()
    # The inventory page refreshes the same search; no frame is sent again.
    summary = manager.set_search([1], [spool], [location])
    assert summary.active is True
    assert len(recorder.led_frames) == frames_after_first

    # Wait until the original expiry time has passed, but before the refreshed
    # one: the highlight must still be active and no unfreeze sent.
    remaining = started + expiry + 0.06 - loop.time()
    if remaining > 0:
        await asyncio.sleep(remaining)
    assert loop.time() - started > expiry
    assert loop.time() - refreshed < expiry
    assert manager.summary().active is True
    assert len(recorder.led_frames) == frames_after_first
    assert not any(state == {"seg": [{"id": 0, "frz": False}]} for state in recorder.states)

    # Then the extended expiry still fires.
    assert await wait_for(
        lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]},
        timeout=2.0,
    )
    assert manager.summary().active is False


async def test_manager_new_search_resets_expiry_and_old_timer_does_not_clear_it(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder, expiry_seconds=0.18)
    manager.configure(make_config())
    locations = [
        make_location(1, "A", first_led=0, led_count=1),
        make_location(2, "B", first_led=2, led_count=1),
    ]
    manager.set_search([1], [SpoolRef(1, 1, None)], locations)
    assert await wait_for(lambda: bool(recorder.led_frames))
    await asyncio.sleep(0.11)
    manager.set_search([2], [SpoolRef(2, 2, None)], locations)
    assert await wait_for(lambda: len(recorder.led_frames) >= 2)
    await asyncio.sleep(0.1)  # 0.21 s after the first search, 0.1 s after the second
    assert manager.summary().active is True
    assert not any(state == {"seg": [{"id": 0, "frz": False}]} for state in recorder.states)
    assert await wait_for(
        lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]},
        timeout=1.0,
    )


async def test_manager_does_not_expire_without_timer_config(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder, expiry_seconds=0)
    manager.configure(make_config())
    manager.set_search([1], [SpoolRef(1, 1, None)], [make_location()])
    assert await wait_for(lambda: bool(recorder.led_frames))
    await asyncio.sleep(0.05)
    assert manager.summary().active is True
    manager.clear()
    assert await wait_for(lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]})


async def test_manager_retries_after_backoff_and_recovers(make_manager):
    recorder = Recorder(fail_first=2)
    manager = make_manager(recorder, retry_seconds=0.2)
    manager.configure(make_config())
    manager.set_search([1], [SpoolRef(1, 1, None)], [make_location()])

    assert await wait_for(lambda: len(recorder.requests) == 1)
    assert "http://wled.local" in manager._unreachable
    await asyncio.sleep(0.05)
    assert len(recorder.requests) == 1  # still inside the 0.2 s retry window
    assert await wait_for(lambda: len(recorder.requests) == 2, timeout=1.0)
    assert await wait_for(lambda: len(recorder.requests) >= 3, timeout=2.0)
    assert "http://wled.local" not in manager._unreachable

    frames_before_clear = len(recorder.states)
    manager.clear()
    assert await wait_for(
        lambda: any(state == {"seg": [{"id": 0, "frz": False}]} for state in recorder.states[frames_before_clear:])
    )

    # An unreachable controller does not raise out of set_search/clear.
    offline = Recorder(status=503)
    manager2 = make_manager(offline, retry_seconds=0.04)
    manager2.configure(make_config())
    assert manager2.set_search([1], [SpoolRef(1, 1, None)], [make_location()]).active is True
    assert await wait_for(lambda: len(offline.requests) >= 1)
    manager2.clear()
    await asyncio.sleep(0.03)


async def test_manager_configure_recomputes_and_disable_unfreezes(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config())
    location = make_location()
    manager.set_search([1], [SpoolRef(1, 1, None)], [location])
    assert await wait_for(lambda: bool(recorder.led_frames))
    assert {"on": True, "tt": 0} in recorder.states

    # Changing colour re-renders the active highlight without a new search.
    frames_before = len(recorder.led_frames)
    manager.configure(make_config(color="#FF0000"))
    assert await wait_for(lambda: len(recorder.led_frames) > frames_before)
    assert recorder.led_values(0)[1] == "FF0000"

    disabled = manager.configure(make_config(enabled=False))
    assert disabled.enabled is False
    assert await wait_for(lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]})
    assert manager.summary().active is False

    # Re-enabling recomputes from the remembered spools and locations.
    frames_before = len(recorder.led_frames)
    manager.configure(make_config(enabled=True))
    assert await wait_for(lambda: len(recorder.led_frames) > frames_before)
    assert manager.summary().active is True


async def test_manager_reset_returns_to_defaults(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(make_config())
    manager.set_search([1], [SpoolRef(1, 1, None)], [make_location()])
    assert await wait_for(lambda: bool(recorder.led_frames))

    manager.reset()
    assert manager.config.enabled is False
    assert manager.config == WLEDSpoolSearchConfig()
    assert manager.summary().active is False
    assert await wait_for(lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]})


async def test_manager_get_info_and_errors(make_manager):
    recorder = Recorder(info={"name": " Kitchen ", "ver": "0.15.0", "leds": {"count": 300, "maxseg": 16}})
    manager = make_manager(recorder)

    info = await manager.get_info("http://wled.local")
    assert info.model_dump() == {"name": "Kitchen", "version": "0.15.0", "leds": 300, "max_segments": 16}
    assert recorder.requests == [("GET", "/json/info", None)]

    async def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    client = httpx.AsyncClient(transport=httpx.MockTransport(bad_json))
    bad_manager = WLEDSpoolSearchManager(client=client)
    with pytest.raises(WLEDResponseError):
        await bad_manager.get_info("http://wled.local")
    await client.aclose()

    failing_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(502, json={})))
    failing_manager = WLEDSpoolSearchManager(client=failing_client)
    with pytest.raises(httpx.HTTPStatusError):
        await failing_manager.get_info("http://wled.local")
    await failing_client.aclose()


async def test_manager_shutdown_unfreezes_and_keeps_injected_client_open(make_manager):
    recorder = Recorder()
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    manager = WLEDSpoolSearchManager(client=client, debounce_seconds=0.01, tick_seconds=0.01)
    manager.configure(make_config())
    manager.set_search([1], [SpoolRef(1, 1, None)], [make_location()])
    assert await wait_for(lambda: bool(recorder.led_frames))
    assert manager._touched

    await manager.shutdown()
    assert client.is_closed is False
    assert recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]}
    assert manager._touched == set()
    assert manager.summary().active is False
    await client.aclose()
