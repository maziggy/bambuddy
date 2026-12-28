import asyncio
import json

import httpx
import pytest

from backend.app.schemas.wled_spool_search import (
    LocationFormatError,
    WLEDSpoolSearchConfig,
    WLEDSpoolShelfConfig,
    compile_location_format,
)
from backend.app.services.wled import WLEDResponseError
from backend.app.services.wled_spool_search import (
    PULSE_MIN_FACTOR,
    SpoolRef,
    WLEDSpoolSearchManager,
    build_frame_payloads,
    build_highlight_plan,
    cell_first_led,
    parse_hex_color,
    parse_spool_location,
    pulse_factor,
    render_channel_leds,
)

# ── Location parsing ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Billy-01 Row 4 Col 1", ("Billy-01", 4, 1)),
        ("  billy-01   row4   col 3  ", ("billy-01", 4, 3)),
        ("BILLY-01 ROW 2 COL 5", ("BILLY-01", 2, 5)),
        ("Billy 01 Row 1 Col 2", ("Billy 01", 1, 2)),
        ("Billy-01 Row 999 Col 999", ("Billy-01", 999, 999)),
        ("", None),
        (None, None),
        ("Billy-01", None),
        ("Billy-01 Row 4", None),
        ("Billy-01 Row 0 Col 1", None),
        ("Billy-01 Row 4 Col 1 extra", None),
        ("Billy-01 Row 1000 Col 1", None),
        ("Billy-01 Row4 Col", None),
        ("Row 1 Col 1", None),
    ],
)
def test_parse_spool_location_default_format(location, expected):
    assert parse_spool_location(location) == expected


@pytest.mark.parametrize(
    ("fmt", "location", "expected"),
    [
        ("{shelf}/{row}/{col}", "Billy-01/4/3", ("Billy-01", 4, 3)),
        ("{row}-{col}@{shelf}", "4-3@Billy-01", ("Billy-01", 4, 3)),
        ("Regal {shelf} Reihe {row} Spalte {col}", "Regal Billy-01 Reihe 4 Spalte 3", ("Billy-01", 4, 3)),
        ("{col}:{row}:{shelf}", "2:5:Shelf A", ("Shelf A", 5, 2)),
        ("{shelf}/{row}/{col}", "Billy-01 Row 4 Col 3", None),
    ],
)
def test_parse_spool_location_custom_format(fmt, location, expected):
    assert parse_spool_location(location, fmt) == expected


def test_parse_spool_location_falls_back_to_default_format():
    assert parse_spool_location("Billy-01 Row 1 Col 2", "invalid") == ("Billy-01", 1, 2)


@pytest.mark.parametrize(
    "fmt",
    [
        "",
        "   ",
        "{shelf} Row {row}",
        "{shelf} {shelf} {row} {col}",
        "{shelf} {row} {col} {other}",
        "{shelf} {row} {col",
        "{shelf} {row} } {col}",
    ],
)
def test_compile_location_format_rejects_invalid_templates(fmt):
    with pytest.raises(LocationFormatError):
        compile_location_format(fmt)


# ── Shelf grid mapping ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("row", "col", "rows", "cols", "pixels", "expected"),
    [
        (1, 1, 4, 5, 2, 0),
        (1, 2, 4, 5, 2, 2),
        (2, 5, 4, 5, 2, 10),
        (2, 1, 4, 5, 2, 18),
        (3, 1, 4, 5, 2, 20),
        (4, 1, 4, 5, 2, 38),
        (4, 5, 4, 5, 2, 30),
        (2, 1, 3, 3, 1, 5),
        (2, 3, 3, 3, 1, 3),
        (1, 1, 1, 1, 8, 0),
        (0, 1, 4, 5, 2, None),
        (5, 1, 4, 5, 2, None),
        (1, 0, 4, 5, 2, None),
        (1, 6, 4, 5, 2, None),
        (1, 1, 4, 5, 0, None),
    ],
)
def test_cell_first_led_zigzag_mapping(row, col, rows, cols, pixels, expected):
    assert cell_first_led(row, col, rows, cols, pixels) == expected


# ── Colours and pulse ────────────────────────────────────────────────────────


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


def test_pulse_factor_matches_buddyssearch_curve():
    assert pulse_factor(False, 0.0) == 1.0
    assert pulse_factor(False, 12.3) == 1.0
    assert pulse_factor(True, 0.0) == pytest.approx(PULSE_MIN_FACTOR)
    assert pulse_factor(True, 0.8) == pytest.approx(1.0)
    assert pulse_factor(True, 1.6) == pytest.approx(PULSE_MIN_FACTOR)
    values = [pulse_factor(True, t / 20) for t in range(20)]
    assert min(values) >= PULSE_MIN_FACTOR - 1e-9
    assert max(values) <= 1.0 + 1e-9
    assert len(set(values)) > 5


# ── Configuration schema ─────────────────────────────────────────────────────


def _shelf(**overrides) -> WLEDSpoolShelfConfig:
    values = {
        "name": "Billy-01",
        "enabled": True,
        "url": "http://wled.local",
        "segment_id": 0,
        "rows": 4,
        "cols": 5,
        "pixels_per_spool": 2,
    }
    values.update(overrides)
    return WLEDSpoolShelfConfig(**values)


def _config(**overrides) -> WLEDSpoolSearchConfig:
    values = {"enabled": True, "pulse": False, "shelves": [_shelf()]}
    values.update(overrides)
    return WLEDSpoolSearchConfig(**values)


def test_config_defaults_and_normalisation():
    default = WLEDSpoolSearchConfig()
    assert default.enabled is False
    assert default.location_format == "{shelf} Row {row} Col {col}"
    assert default.brightness == 100
    assert default.color == "#00E676"
    assert default.pulse is True
    assert default.spool_color is False
    assert default.shelves == []

    config = WLEDSpoolSearchConfig(
        color="#00e676",
        shelves=[{"name": "  Billy-01  ", "url": " http://wled.local/ ", "enabled": True}],
    )
    assert config.color == "#00E676"
    assert config.shelves[0].name == "Billy-01"
    assert config.shelves[0].url == "http://wled.local"
    assert config.shelves[0].led_count == 40


@pytest.mark.parametrize(
    "url",
    [
        "ftp://wled.local",
        "http://169.254.169.254",
        "http://user:pass@wled.local",
        "http://2130706433",
        "javascript:alert(1)",
    ],
)
def test_config_rejects_unsafe_wled_urls(url):
    with pytest.raises(ValueError):
        _shelf(url=url)


def test_config_requires_url_only_for_enabled_shelves():
    disabled = _shelf(enabled=False, url=None)
    assert disabled.url is None
    with pytest.raises(ValueError, match="WLED URL is required"):
        _shelf(enabled=True, url=None)


def test_config_validation_of_names_endpoints_and_limits():
    with pytest.raises(ValueError):
        _shelf(name="   ")
    with pytest.raises(ValueError):
        _config(shelves=[_shelf(name="Billy-01"), _shelf(name="billy-01", segment_id=1)])
    # Same controller and segment twice is ambiguous, a second segment is fine.
    with pytest.raises(ValueError, match="already used"):
        _config(shelves=[_shelf(name="A"), _shelf(name="B")])
    two_segments = _config(shelves=[_shelf(name="A"), _shelf(name="B", segment_id=1)])
    assert len(two_segments.shelves) == 2
    # A disabled shelf does not reserve its endpoint.
    mixed = _config(shelves=[_shelf(name="A"), _shelf(name="B", enabled=False)])
    assert len(mixed.shelves) == 2
    with pytest.raises(ValueError):
        WLEDSpoolSearchConfig(shelves=[_shelf(name=f"S{i}", url=f"http://wled{i}.local") for i in range(5)])
    with pytest.raises(ValueError):
        _shelf(rows=12, cols=12, pixels_per_spool=8)  # 1152 LEDs > 300
    with pytest.raises(ValueError):
        _shelf(rows=13)
    with pytest.raises(ValueError):
        _shelf(segment_id=32)
    with pytest.raises(ValueError):
        WLEDSpoolSearchConfig(color="00E676")
    with pytest.raises(ValueError):
        WLEDSpoolSearchConfig(brightness=101)
    with pytest.raises(ValueError):
        WLEDSpoolSearchConfig(location_format="{shelf} {row}")


# ── Highlight plan ───────────────────────────────────────────────────────────


def test_build_highlight_plan_maps_spools_and_ignores_unplaced_ones():
    config = _config(
        shelves=[
            _shelf(name="Billy-01", url="http://wled-a.local", segment_id=0, rows=4, cols=5, pixels_per_spool=2),
            _shelf(name="Billy-02", url="http://wled-b.local", segment_id=1, rows=2, cols=3, pixels_per_spool=1),
            _shelf(name="Disabled", enabled=False, url=None),
        ]
    )
    spools = [
        SpoolRef(1, "billy-01 row 2 col 5", "112233FF"),
        SpoolRef(2, "Billy-02 Row 1 Col 1", "AABBCCFF"),
        SpoolRef(3, "Billy-01 Row 9 Col 1", "FF0000FF"),  # row outside the grid
        SpoolRef(4, None, "00FF00FF"),
        SpoolRef(5, "Other Row 1 Col 1", "0000FFFF"),
        SpoolRef(6, "Disabled Row 1 Col 1", "FFFFFFFF"),  # shelf disabled
    ]
    plan = build_highlight_plan(config, spools)

    assert plan.located_spools == 2
    assert plan.shelf_hits == [("Billy-01", 1), ("Billy-02", 1)]
    channel_a = plan.channels_by_url["http://wled-a.local"][0]
    assert channel_a.segment_id == 0
    assert channel_a.led_count == 40
    assert [(p.first_led, p.pixels, p.rgb) for p in channel_a.placements] == [(10, 2, (0, 230, 118))]
    channel_b = plan.channels_by_url["http://wled-b.local"][0]
    assert channel_b.segment_id == 1
    assert channel_b.led_count == 6
    assert [(p.first_led, p.pixels, p.rgb) for p in channel_b.placements] == [(0, 1, (0, 230, 118))]


def test_build_highlight_plan_spool_color_uses_rgba_with_fallback():
    config = _config(spool_color=True)
    spools = [
        SpoolRef(1, "Billy-01 Row 1 Col 1", "112233FF"),
        SpoolRef(2, "Billy-01 Row 1 Col 2", None),
        SpoolRef(3, "Billy-01 Row 1 Col 3", "nope"),
    ]
    plan = build_highlight_plan(config, spools)
    channel = plan.channels_by_url["http://wled.local"][0]
    assert [p.rgb for p in channel.placements] == [(17, 34, 51), (0, 230, 118), (0, 230, 118)]
    assert [p.first_led for p in channel.placements] == [0, 2, 4]


def test_build_highlight_plan_groups_shared_controller_segments():
    config = _config(
        shelves=[
            _shelf(name="A", url="http://shared.local", segment_id=0),
            _shelf(name="B", url="http://shared.local", segment_id=2, rows=1, cols=2, pixels_per_spool=1),
        ]
    )
    plan = build_highlight_plan(
        config,
        [SpoolRef(1, "A Row 1 Col 1", None), SpoolRef(2, "B Row 1 Col 2", None)],
    )
    channels = plan.channels_by_url["http://shared.local"]
    assert [(c.segment_id, c.shelf_name) for c in channels] == [(0, "A"), (2, "B")]
    assert plan.shelf_hits == [("A", 1), ("B", 1)]


def test_build_highlight_plan_returns_empty_without_matches_or_when_disabled():
    spools = [SpoolRef(1, "Billy-01 Row 1 Col 1", None)]
    assert build_highlight_plan(_config(), []).channels_by_url == {}
    assert build_highlight_plan(_config(), [SpoolRef(1, "nope", None)]).channels_by_url == {}
    disabled = build_highlight_plan(_config(enabled=False), spools)
    assert disabled.channels_by_url == {}
    assert disabled.located_spools == 0
    assert disabled.shelf_hits == []


def test_build_highlight_plan_uses_custom_location_format():
    config = _config(location_format="Regal {shelf} Reihe {row} Spalte {col}")
    plan = build_highlight_plan(config, [SpoolRef(1, "Regal Billy-01 Reihe 2 Spalte 1", None)])
    channel = plan.channels_by_url["http://wled.local"][0]
    assert channel.placements[0].first_led == 18


# ── WLED payloads ────────────────────────────────────────────────────────────


def test_render_channel_leds_scales_brightness_and_fills_full_segment():
    config = _config(brightness=50)
    plan = build_highlight_plan(config, [SpoolRef(1, "Billy-01 Row 2 Col 5", None)])
    channel = plan.channels_by_url["http://wled.local"][0]
    leds = render_channel_leds(channel, config, 1.0)
    assert len(leds) == 40
    # The default highlight colour halved: 0x00, 0x73, 0x3B.
    assert leds[10] == "00733B"
    assert leds[11] == "00733B"
    assert leds[9] == "000000"
    assert leds[12] == "000000"


def test_build_frame_payloads_combines_segments_of_one_controller():
    config = _config(
        spool_color=True,
        brightness=100,
        shelves=[
            _shelf(name="A", url="http://shared.local", segment_id=0, rows=1, cols=2, pixels_per_spool=1),
            _shelf(name="B", url="http://shared.local", segment_id=3, rows=1, cols=1, pixels_per_spool=1),
        ],
    )
    plan = build_highlight_plan(
        config,
        [SpoolRef(1, "A Row 1 Col 2", "FF0000FF"), SpoolRef(2, "B Row 1 Col 1", "0000FFFF")],
    )
    payloads = build_frame_payloads(plan.channels_by_url["http://shared.local"], config, 1.0)
    assert payloads == [
        {
            "seg": [
                {"id": 0, "i": ["000000", "FF0000"]},
                {"id": 3, "i": ["0000FF"]},
            ]
        }
    ]


def test_build_frame_payloads_chunks_large_shelves_at_256_leds():
    config = _config(shelves=[_shelf(rows=5, cols=12, pixels_per_spool=5)])  # 300 LEDs
    plan = build_highlight_plan(config, [SpoolRef(1, "Billy-01 Row 1 Col 1", None)])
    channel = plan.channels_by_url["http://wled.local"][0]
    assert channel.led_count == 300
    payloads = build_frame_payloads([channel], config, 1.0)
    assert len(payloads) == 2
    first = payloads[0]["seg"][0]
    second = payloads[1]["seg"][0]
    assert first["id"] == 0 and second["id"] == 0
    assert len(first["i"]) == 256
    assert first["i"][0] == "00E676" and first["i"][4] == "00E676" and first["i"][5] == "000000"
    assert len(second["i"]) == 45 and second["i"][0] == 256
    assert second["i"][1:] == ["000000"] * 44


def test_build_frame_payloads_splits_separate_controllers_across_chunks():
    config = _config(
        shelves=[
            _shelf(name="A", url="http://a.local", segment_id=0, rows=5, cols=12, pixels_per_spool=5),
            _shelf(name="B", url="http://b.local", segment_id=1, rows=1, cols=2, pixels_per_spool=1),
        ]
    )
    plan = build_highlight_plan(
        config,
        [SpoolRef(1, "A Row 1 Col 1", None), SpoolRef(2, "B Row 1 Col 1", None)],
    )
    # A single call only gets A's channels; the manager slices per URL.
    payloads_a = build_frame_payloads(plan.channels_by_url["http://a.local"], config, 1.0)
    assert [len(p["seg"]) for p in payloads_a] == [1, 1]
    payloads_b = build_frame_payloads(plan.channels_by_url["http://b.local"], config, 1.0)
    assert payloads_b == [{"seg": [{"id": 1, "i": ["00E676", "000000"]}]}]


# ── Manager behaviour ────────────────────────────────────────────────────────


class Recorder:
    def __init__(self, *, fail_first: int = 0, status: int = 200, info: dict | None = None):
        self.requests: list[tuple[str, dict]] = []
        self.fail_first = fail_first
        self.status = status
        self.info = info or {"name": "Shelf LEDs", "ver": "0.15.0", "leds": {"count": 40, "maxseg": 16}}

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        self.requests.append((request.url.path, payload))
        if request.url.path == "/json/info":
            return httpx.Response(200, json=self.info)
        if self.fail_first > 0:
            self.fail_first -= 1
            raise httpx.ConnectError("offline", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"})
        return httpx.Response(200, json={"success": True})

    @property
    def frames(self) -> list[dict]:
        return [payload for path, payload in self.requests if path == "/json/state"]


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
            **overrides,
        )
        created.append((manager, client))
        return manager

    yield _make
    for manager, client in created:
        await manager.shutdown()
        await client.aclose()


async def test_manager_highlights_leds_then_unfreezes_on_clear(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(_config(pulse=False))

    summary = manager.set_search([1], [SpoolRef(1, "Billy-01 Row 4 Col 1", None)])
    assert summary.active is True
    assert summary.matched_spools == 1
    assert summary.located_spools == 1
    assert [(hit.name, hit.count) for hit in summary.shelves] == [("Billy-01", 1)]

    await asyncio.sleep(0.05)
    frames = recorder.frames
    assert frames
    # WLED has to be switched on before per-LED data is sent.
    assert frames[0] == {"on": True, "tt": 0}
    leds = frames[-1]["seg"][0]["i"]
    assert len(leds) == 40
    assert leds[38] == "00E676" and leds[39] == "00E676"
    assert leds[0] == "000000" and leds[37] == "000000"
    assert frames[-1]["seg"][0]["id"] == 0

    cleared = manager.set_search([], [])
    assert cleared.active is False
    await asyncio.sleep(0.04)
    assert recorder.frames[-1] == {"seg": [{"id": 0, "frz": False}]}
    # Nothing left to highlight or unfreeze, so the worker stops sending.
    assert sorted(manager._touched) == []
    count = len(recorder.requests)
    await asyncio.sleep(0.04)
    assert len(recorder.requests) == count


async def test_manager_pulse_sends_varying_frames(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder, tick_seconds=0.02)
    manager.configure(_config(pulse=True, color="#FFFFFF"))
    manager.set_search([1], [SpoolRef(1, "Billy-01 Row 1 Col 1", None)])
    await asyncio.sleep(0.075)

    assert recorder.frames[0] == {"on": True, "tt": 0}
    colors = [frame["seg"][0]["i"][0] for frame in recorder.frames if "seg" in frame]
    assert len(colors) >= 2
    assert len(set(colors)) >= 2
    values = [int(color[:2], 16) for color in colors]
    assert all(value <= 255 for value in values)
    assert min(values) >= int(255 * PULSE_MIN_FACTOR) - 2


async def test_manager_ignores_spools_without_a_placed_location(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(_config())

    summary = manager.set_search([7], [SpoolRef(7, "Basement", None)])
    assert summary.active is True
    assert summary.located_spools == 0
    assert summary.shelves == []
    await asyncio.sleep(0.04)
    assert recorder.requests == []

    manager.clear()
    await asyncio.sleep(0.04)
    assert recorder.requests == []


async def test_manager_switches_segments_and_only_unfreezes_the_old_one(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    config = _config(
        shelves=[
            _shelf(name="A", url="http://shared.local", segment_id=0, rows=1, cols=2, pixels_per_spool=1),
            _shelf(name="B", url="http://shared.local", segment_id=1, rows=1, cols=2, pixels_per_spool=1),
        ]
    )
    manager.configure(config)

    manager.set_search([1], [SpoolRef(1, "A Row 1 Col 1", None)])
    await asyncio.sleep(0.04)
    assert any(frame.get("seg", [{}])[0].get("id") == 0 for frame in recorder.frames)

    manager.set_search([2], [SpoolRef(2, "B Row 1 Col 2", None)])
    await asyncio.sleep(0.04)
    assert {"seg": [{"id": 0, "frz": False}]} in recorder.frames
    assert any(frame.get("seg", [{}])[0].get("id") == 1 for frame in recorder.frames)
    assert sorted(manager._touched) == [("http://shared.local", 1)]

    before = len(recorder.frames)
    manager.clear()
    await asyncio.sleep(0.04)
    unfreezes = recorder.frames[before:]
    assert any(frame == {"seg": [{"id": 1, "frz": False}]} for frame in unfreezes)
    assert {"seg": [{"id": 0, "frz": False}]} not in unfreezes
    assert manager._touched == set()


async def test_manager_retries_after_backoff_and_recovers(make_manager):
    recorder = Recorder(fail_first=2)
    manager = make_manager(recorder, retry_seconds=0.2)
    manager.configure(_config())

    manager.set_search([1], [SpoolRef(1, "Billy-01 Row 1 Col 1", None)])
    await asyncio.sleep(0.05)
    assert len(recorder.requests) == 1  # initial attempt failed
    assert "http://wled.local" in manager._unreachable
    await asyncio.sleep(0.05)
    assert len(recorder.requests) == 1  # still inside the retry window
    await asyncio.sleep(0.17)
    assert len(recorder.requests) == 2  # second failed attempt, doubled backoff
    await asyncio.sleep(0.5)
    assert len(recorder.requests) >= 3
    assert "http://wled.local" not in manager._unreachable

    manager.clear()
    await asyncio.sleep(0.04)
    assert recorder.frames[-1] == {"seg": [{"id": 0, "frz": False}]}

    # Unreachable controller does not raise out of set_search/clear.
    offline = Recorder(status=503)
    manager2 = make_manager(offline, retry_seconds=0.04)
    manager2.configure(_config())
    assert manager2.set_search([1], [SpoolRef(1, "Billy-01 Row 1 Col 1", None)]).active is True
    await asyncio.sleep(0.05)
    assert len(offline.requests) >= 1
    manager2.clear()
    await asyncio.sleep(0.03)


async def test_manager_configure_while_active_recomputes_and_unfreezes(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(_config())

    manager.set_search([1], [SpoolRef(1, "Billy-01 Row 1 Col 1", None)])
    await asyncio.sleep(0.04)
    assert any(frame.get("seg", [{}])[0].get("i") for frame in recorder.frames)
    assert {"on": True, "tt": 0} in recorder.frames

    # Disabling releases the segment and reports the search as inactive.
    disabled = manager.configure(_config(enabled=False))
    assert disabled.enabled is False
    await asyncio.sleep(0.04)
    assert recorder.frames[-1] == {"seg": [{"id": 0, "frz": False}]}
    assert manager.summary().active is False

    # Re-enabling recomputes from the remembered spools without a new search.
    manager.configure(_config(enabled=True))
    await asyncio.sleep(0.04)
    assert any(frame.get("seg", [{}])[0].get("i") for frame in recorder.frames)
    assert manager.summary().active is True


async def test_manager_reset_returns_to_defaults(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder)
    manager.configure(_config())
    manager.set_search([1], [SpoolRef(1, "Billy-01 Row 1 Col 1", None)])
    await asyncio.sleep(0.04)

    manager.reset()
    assert manager.config.enabled is False
    assert manager.config.shelves == []
    summary = manager.summary()
    assert summary.active is False
    await asyncio.sleep(0.04)
    assert recorder.frames[-1] == {"seg": [{"id": 0, "frz": False}]}


async def test_manager_get_info_and_errors(make_manager):
    recorder = Recorder(info={"name": " Kitchen ", "ver": "0.15.0", "leds": {"count": 300, "maxseg": 16}})
    manager = make_manager(recorder)

    info = await manager.get_info("http://wled.local")
    assert info.model_dump() == {"name": "Kitchen", "version": "0.15.0", "leds": 300, "max_segments": 16}
    assert recorder.requests == [("/json/info", None)]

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


async def test_manager_debounces_rapid_search_changes(make_manager):
    recorder = Recorder()
    manager = make_manager(recorder, debounce_seconds=0.05)
    manager.configure(_config())

    for spool_id, col in [(1, 1), (2, 2), (3, 3)]:
        manager.set_search([spool_id], [SpoolRef(spool_id, f"Billy-01 Row 1 Col {col}", None)])
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.08)

    highlighted = [frame for frame in recorder.frames if "seg" in frame and "i" in frame["seg"][0]]
    assert highlighted
    assert recorder.frames.count({"on": True, "tt": 0}) == 1
    # Only the last search in the burst reached WLED (LED index 4 = col 3).
    for frame in highlighted:
        assert frame["seg"][0]["i"][4] == "00E676"
        assert frame["seg"][0]["i"][0] == "000000"


async def test_manager_shutdown_unfreezes_and_keeps_injected_client_open(make_manager):
    recorder = Recorder()
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    manager = WLEDSpoolSearchManager(client=client, debounce_seconds=0.01, tick_seconds=0.01)
    manager.configure(_config())
    manager.set_search([1], [SpoolRef(1, "Billy-01 Row 1 Col 1", None)])
    await asyncio.sleep(0.04)
    assert manager._touched

    await manager.shutdown()
    assert client.is_closed is False
    assert recorder.frames[-1] == {"seg": [{"id": 0, "frz": False}]}
    assert manager._touched == set()
    await client.aclose()
