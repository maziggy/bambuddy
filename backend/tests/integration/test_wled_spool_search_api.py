"""Integration tests for /inventory/wled-search and the WLED settings on storage locations."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from httpx import AsyncClient

from backend.app.api.routes import wled_spool_search as wled_routes
from backend.app.services.wled_spool_search import WLEDSpoolSearchManager

BASE = "/api/v1/inventory/wled-search"
LOCATIONS = "/api/v1/inventory/locations"


class Recorder:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        self.fail = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        self.requests.append((request.method, str(request.url), payload))
        if self.fail:
            raise httpx.ConnectError("offline", request=request)
        if request.url.path == "/json/info":
            return httpx.Response(
                200,
                json={"name": "Shelf LEDs", "ver": "0.15.0", "leds": {"count": 300, "maxseg": 16}},
            )
        return httpx.Response(200, json={"success": True})

    @property
    def states(self) -> list[dict]:
        return [payload for method, url, payload in self.requests if method == "POST" and url.endswith("/json/state")]

    @property
    def led_frames(self) -> list[dict]:
        return [frame for frame in self.states if any("i" in seg for seg in frame.get("seg", []))]

    def led_values(self, segment_id: int = 0, *, host: str | None = None) -> list[str | int]:
        frames = [
            payload
            for method, url, payload in self.requests
            if method == "POST"
            and url.endswith("/json/state")
            and any("i" in seg for seg in payload.get("seg", []))
            and (host is None or host in url)
        ]
        frame = frames[-1]
        for seg in frame["seg"]:
            if seg.get("id") == segment_id:
                return seg["i"]
        raise AssertionError(f"segment {segment_id} not in {frame}")


async def wait_for(predicate, timeout: float = 2.0, interval: float = 0.01) -> bool:
    """Poll *predicate* until true; avoids flaky fixed sleeps under load."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if predicate():
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval)


@pytest.fixture
async def wled(monkeypatch):
    recorder = Recorder()
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    manager = WLEDSpoolSearchManager(
        client=client,
        debounce_seconds=0.005,
        tick_seconds=0.01,
        retry_seconds=0.05,
        expiry_seconds=60.0,
    )
    monkeypatch.setattr(wled_routes, "wled_spool_search_manager", manager)
    yield manager, recorder
    await manager.shutdown()
    await client.aclose()


def config_payload(**overrides) -> dict:
    payload = {
        "enabled": True,
        "brightness": 100,
        "color": "#00E676",
        "spool_color": False,
    }
    payload.update(overrides)
    return payload


def wled_settings(**overrides) -> dict:
    values = {"url": "http://wled.local", "segment": 0, "first_led": 0, "led_count": 4}
    values.update(overrides)
    return values


async def create_location(
    client: AsyncClient, name: str, wled_config: dict | None = None, parent_id: int | None = None
):
    body: dict = {"name": name}
    if wled_config is not None:
        body["wled_config"] = wled_config
    if parent_id is not None:
        body["parent_id"] = parent_id
    response = await client.post(LOCATIONS, json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def create_spool(
    client: AsyncClient,
    material: str = "PLA",
    location_id: int | None = None,
    rgba: str = "FFFFFFFF",
):
    response = await client.post(
        "/api/v1/inventory/spools",
        json={"material": material, "location_id": location_id, "rgba": rgba},
    )
    assert response.status_code == 200, response.text
    return response.json()


# ── Global search configuration ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.integration
async def test_config_defaults_validation_and_persistence(async_client: AsyncClient, wled):
    manager, _recorder = wled

    defaults = await async_client.get(f"{BASE}/config")
    assert defaults.status_code == 200
    assert defaults.json() == {
        "enabled": False,
        "brightness": 100,
        "color": "#00E676",
        "spool_color": False,
    }

    payload = config_payload(brightness=60, color="#ff0000", spool_color=True)
    saved = await async_client.put(f"{BASE}/config", json=payload)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body == {"enabled": True, "brightness": 60, "color": "#FF0000", "spool_color": True}
    assert manager.config.model_dump() == body

    reloaded = await async_client.get(f"{BASE}/config")
    assert reloaded.status_code == 200
    assert reloaded.json() == body


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("overrides", "message_part"),
    [
        ({"color": "green"}, "#RRGGBB"),
        ({"color": "#12345"}, "#RRGGBB"),
        ({"brightness": 101}, "less than or equal to 100"),
        ({"brightness": -1}, "greater than or equal to 0"),
    ],
)
async def test_config_rejects_invalid_payloads(async_client: AsyncClient, wled, overrides, message_part):
    _manager, _recorder = wled
    response = await async_client.put(f"{BASE}/config", json=config_payload(**overrides))
    assert response.status_code == 422
    assert message_part in response.text

    # Nothing was stored by the rejected request.
    current = await async_client.get(f"{BASE}/config")
    assert current.json()["enabled"] is False


# ── WLED settings on storage locations ───────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.integration
async def test_location_wled_config_create_read_update_clear(async_client: AsyncClient, wled):
    _manager, _recorder = wled

    created = await create_location(
        async_client,
        "Billy-01 R4C1",
        wled_config=wled_settings(url=" http://192.168.1.50/ ", segment=2, first_led=10, led_count=5),
    )
    assert created["name"] == "Billy-01 R4C1"
    assert created["path"] == "Billy-01 R4C1"
    assert created["wled_config"] == {
        "url": "http://192.168.1.50",
        "segment": 2,
        "first_led": 10,
        "led_count": 5,
    }

    without = await create_location(async_client, "Drybox")
    assert without["wled_config"] is None

    listed = await async_client.get(LOCATIONS)
    assert listed.status_code == 200
    by_id = {loc["id"]: loc for loc in listed.json()}
    assert by_id[created["id"]]["wled_config"] == created["wled_config"]
    assert by_id[without["id"]]["wled_config"] is None

    # Renaming keeps the WLED settings when wled_config is left out.
    renamed = await async_client.patch(f"{LOCATIONS}/{created['id']}", json={"name": "Billy-01 R4C2"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Billy-01 R4C2"
    assert renamed.json()["wled_config"] == created["wled_config"]

    # Updating the WLED settings keeps the rest of the location.
    updated = await async_client.patch(
        f"{LOCATIONS}/{created['id']}",
        json={"wled_config": wled_settings(segment=3, first_led=0, led_count=12)},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["wled_config"] == {
        "url": "http://wled.local",
        "segment": 3,
        "first_led": 0,
        "led_count": 12,
    }
    assert updated.json()["name"] == "Billy-01 R4C2"

    # An explicit null clears the WLED settings.
    cleared = await async_client.patch(f"{LOCATIONS}/{created['id']}", json={"wled_config": None})
    assert cleared.status_code == 200
    assert cleared.json()["wled_config"] is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_location_wled_config_works_with_nested_locations(async_client: AsyncClient, wled):
    """Nested storage locations (#4164) can carry WLED settings too."""
    _manager, _recorder = wled
    rack = await create_location(async_client, "Rack 1")
    shelf = await create_location(
        async_client,
        "Shelf 2",
        wled_config=wled_settings(first_led=4, led_count=6),
        parent_id=rack["id"],
    )
    assert shelf["parent_id"] == rack["id"]
    assert shelf["path"] == "Rack 1 / Shelf 2"
    assert shelf["wled_config"]["led_count"] == 6

    moved = await async_client.patch(f"{LOCATIONS}/{shelf['id']}", json={"parent_id": None})
    assert moved.status_code == 200
    assert moved.json()["path"] == "Shelf 2"
    assert moved.json()["wled_config"] == shelf["wled_config"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_location_wled_config_validation(async_client: AsyncClient, wled):
    _manager, _recorder = wled

    invalid_payloads = [
        {"url": "ftp://wled.local", "led_count": 4},
        {"url": "http://169.254.169.254", "led_count": 4},
        {"url": "http://user:pass@wled.local", "led_count": 4},
        {"url": "http://wled.local"},  # led_count missing
        {"url": "http://wled.local", "led_count": 0},
        {"url": "http://wled.local", "led_count": 1201},
        {"url": "http://wled.local", "led_count": 4, "segment": 32},
        {"url": "http://wled.local", "led_count": 4, "first_led": 1198},
    ]
    for index, wled_config in enumerate(invalid_payloads):
        response = await async_client.post(LOCATIONS, json={"name": f"Bad {index}", "wled_config": wled_config})
        assert response.status_code == 422, f"{wled_config}: {response.text}"

    created = await create_location(async_client, "Valid")
    for wled_config in invalid_payloads:
        response = await async_client.patch(f"{LOCATIONS}/{created['id']}", json={"wled_config": wled_config})
        assert response.status_code == 422, f"{wled_config}: {response.text}"

    # The invalid patches left the location untouched.
    listed = await async_client.get(LOCATIONS)
    stored = next(loc for loc in listed.json() if loc["id"] == created["id"])
    assert stored["wled_config"] is None


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    "bad_config",
    [
        {"url": "ftp://wled.local", "segment": 99, "first_led": -1, "led_count": 0},
        "not-a-config",
    ],
)
async def test_invalid_stored_location_wled_config_is_ignored(async_client: AsyncClient, wled, db_session, bad_config):
    _manager, recorder = wled
    from sqlalchemy import select

    from backend.app.models.location import Location

    location = await create_location(async_client, "Broken WLED")
    spool = await create_spool(async_client, "PLA", location["id"])
    row = (await db_session.execute(select(Location).where(Location.id == location["id"]))).scalar_one()
    row.wled_config = bad_config
    await db_session.commit()

    listed = await async_client.get(LOCATIONS)
    assert listed.status_code == 200
    stored = next(loc for loc in listed.json() if loc["id"] == location["id"])
    assert stored["wled_config"] is None

    saved = await async_client.put(f"{BASE}/config", json=config_payload())
    assert saved.status_code == 200
    response = await async_client.post(
        f"{BASE}/highlight",
        json={"spools": [{"id": spool["id"], "location_id": location["id"], "rgba": "FF0000FF"}]},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "active": False,
        "matched_spools": 1,
        "located_spools": 0,
        "locations": [],
    }
    await asyncio.sleep(0.04)
    assert recorder.requests == []


# ── Highlighting ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_lights_configured_locations_and_clear_unfreezes(async_client: AsyncClient, wled):
    manager, recorder = wled

    first = await create_location(async_client, "Billy-01 R4C1", wled_settings(segment=0, first_led=10, led_count=2))
    second = await create_location(async_client, "Billy-01 R4C2", wled_settings(segment=0, first_led=20, led_count=2))
    plain = await create_location(async_client, "Billy-01 R4C3")  # no WLED settings

    spool_a = await create_spool(async_client, "PLA", first["id"], "FF0000FF")
    spool_b = await create_spool(async_client, "PETG", second["id"], "00FF00FF")
    spool_c = await create_spool(async_client, "ABS", plain["id"], "0000FFFF")
    spool_d = await create_spool(async_client, "TPU", None, "FFFFFFFF")

    saved = await async_client.put(f"{BASE}/config", json=config_payload())
    assert saved.status_code == 200

    response = await async_client.post(
        f"{BASE}/highlight",
        json={
            "spools": [
                {"id": spool_a["id"], "location_id": first["id"], "rgba": "FF0000FF"},
                {"id": spool_b["id"], "location_id": second["id"], "rgba": "00FF00FF"},
                {"id": spool_c["id"], "location_id": plain["id"], "rgba": "0000FFFF"},
                {"id": spool_d["id"], "location_id": None, "rgba": "FFFFFFFF"},
                {"id": spool_a["id"], "location_id": first["id"], "rgba": "FF0000FF"},  # duplicate
                {"id": -5, "location_id": first["id"], "rgba": "FF0000FF"},  # invalid id
            ]
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "active": True,
        "matched_spools": 4,
        "located_spools": 2,
        "locations": [
            {"location_id": first["id"], "name": "Billy-01 R4C1", "count": 1},
            {"location_id": second["id"], "name": "Billy-01 R4C2", "count": 1},
        ],
    }

    assert await wait_for(lambda: bool(recorder.led_frames))
    # WLED is switched on first, then both ranges of segment 0 are lit in one frame:
    # LEDs 10..11 (R4C1), 12..19 black (gap), LEDs 20..21 (R4C2).
    assert recorder.states[0] == {"on": True, "tt": 0}
    assert recorder.led_values(0) == [10, "00E676", "00E676", *["000000"] * 8, "00E676", "00E676"]
    assert manager.summary().active is True

    cleared = await async_client.post(f"{BASE}/highlight", json={"spools": []})
    assert cleared.status_code == 200
    assert cleared.json() == {"active": False, "matched_spools": 0, "located_spools": 0, "locations": []}
    assert await wait_for(lambda: bool(recorder.states) and recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]})
    assert await wait_for(lambda: manager._touched == set())

    # The explicit clear endpoint is idempotent.
    again = await async_client.post(f"{BASE}/clear")
    assert again.status_code == 200
    assert again.json()["active"] is False


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_spool_colour_and_fixed_colour_for_shared_location(async_client: AsyncClient, wled):
    _manager, recorder = wled
    shared = await create_location(async_client, "Cell A", wled_settings(first_led=0, led_count=2))
    single = await create_location(async_client, "Cell B", wled_settings(first_led=4, led_count=2))

    first = await create_spool(async_client, "PLA", shared["id"], "FF0000FF")
    second = await create_spool(async_client, "PLA", shared["id"], "00FF00FF")
    third = await create_spool(async_client, "PETG", single["id"], "3366CCFF")

    saved = await async_client.put(f"{BASE}/config", json=config_payload(spool_color=True, brightness=50))
    assert saved.status_code == 200

    response = await async_client.post(
        f"{BASE}/highlight",
        json={
            "spools": [
                {"id": first["id"], "location_id": shared["id"], "rgba": "FF0000FF"},
                {"id": second["id"], "location_id": shared["id"], "rgba": "00FF00FF"},
                {"id": third["id"], "location_id": single["id"], "rgba": "3366CCFF"},
            ]
        },
    )
    assert response.status_code == 200
    assert response.json()["locations"] == [
        {"location_id": shared["id"], "name": "Cell A", "count": 2},
        {"location_id": single["id"], "name": "Cell B", "count": 1},
    ]
    assert response.json()["located_spools"] == 3

    assert await wait_for(lambda: bool(recorder.led_frames))
    # Two matches in Cell A -> fixed highlight colour (half brightness);
    # one match in Cell B -> its spool colour (half brightness).
    assert recorder.led_values(0) == [0, "00733B", "00733B", "000000", "000000", "1A3366", "1A3366"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_spool_ids_fallback_uses_database_and_skips_archived(async_client: AsyncClient, wled):
    _manager, recorder = wled
    location = await create_location(async_client, "Shelf", wled_settings(first_led=2, led_count=2))
    active_spool = await create_spool(async_client, "PLA", location["id"], "FF0000FF")
    archived_spool = await create_spool(async_client, "PLA", location["id"], "00FF00FF")
    archived_resp = await async_client.post(f"/api/v1/inventory/spools/{archived_spool['id']}/archive")
    assert archived_resp.status_code == 200

    saved = await async_client.put(f"{BASE}/config", json=config_payload(spool_color=True))
    assert saved.status_code == 200

    response = await async_client.post(
        f"{BASE}/highlight",
        json={"spool_ids": [active_spool["id"], archived_spool["id"], 99999]},
    )
    assert response.status_code == 200
    assert response.json() == {
        "active": True,
        "matched_spools": 1,
        "located_spools": 1,
        "locations": [{"location_id": location["id"], "name": "Shelf", "count": 1}],
    }
    assert await wait_for(lambda: bool(recorder.led_frames))
    assert recorder.led_values(0) == [2, "FF0000", "FF0000"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_on_shared_controller_unfreezes_old_segment_and_keeps_others(async_client: AsyncClient, wled):
    _manager, recorder = wled
    first = await create_location(async_client, "Shelf A", wled_settings(segment=0, first_led=0, led_count=2))
    second = await create_location(async_client, "Shelf B", wled_settings(segment=1, first_led=0, led_count=2))
    spool_a = await create_spool(async_client, "PLA", first["id"])
    spool_b = await create_spool(async_client, "PLA", second["id"])
    await async_client.put(f"{BASE}/config", json=config_payload())

    await async_client.post(
        f"{BASE}/highlight",
        json={"spools": [{"id": spool_a["id"], "location_id": first["id"], "rgba": None}]},
    )
    assert await wait_for(lambda: bool(recorder.led_frames))

    await async_client.post(
        f"{BASE}/highlight",
        json={"spools": [{"id": spool_b["id"], "location_id": second["id"], "rgba": None}]},
    )
    assert await wait_for(
        lambda: (
            {"seg": [{"id": 0, "frz": False}]} in recorder.states
            and any(seg.get("id") == 1 for frame in recorder.led_frames for seg in frame["seg"])
        )
    )
    # Segment 0 is released, segment 1 is lit and the controller is only switched on once.
    assert recorder.states.count({"on": True, "tt": 0}) == 1

    before_clear = len(recorder.states)
    await async_client.post(f"{BASE}/clear")
    assert await wait_for(lambda: {"seg": [{"id": 1, "frz": False}]} in recorder.states[before_clear:])
    assert {"seg": [{"id": 0, "frz": False}]} not in recorder.states[before_clear:]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_supports_multiple_controllers(async_client: AsyncClient, wled):
    _manager, recorder = wled
    first = await create_location(
        async_client, "A", wled_settings(url="http://wled-a.local", segment=0, first_led=0, led_count=1)
    )
    second = await create_location(
        async_client, "B", wled_settings(url="http://wled-b.local", segment=2, first_led=3, led_count=2)
    )
    spool_a = await create_spool(async_client, "PLA", first["id"])
    spool_b = await create_spool(async_client, "PLA", second["id"])
    await async_client.put(f"{BASE}/config", json=config_payload())

    response = await async_client.post(
        f"{BASE}/highlight",
        json={
            "spools": [
                {"id": spool_a["id"], "location_id": first["id"], "rgba": None},
                {"id": spool_b["id"], "location_id": second["id"], "rgba": None},
            ]
        },
    )
    assert response.status_code == 200
    assert [hit["name"] for hit in response.json()["locations"]] == ["A", "B"]
    assert await wait_for(lambda: len(recorder.led_frames) == 2)
    assert recorder.led_values(0, host="wled-a.local") == [0, "00E676"]
    assert recorder.led_values(2, host="wled-b.local") == [3, "00E676", "00E676"]
    assert any("wled-a.local" in url for _method, url, _payload in recorder.requests)
    assert any("wled-b.local" in url for _method, url, _payload in recorder.requests)

    await async_client.post(f"{BASE}/clear")
    assert await wait_for(
        lambda: (
            {"seg": [{"id": 0, "frz": False}]} in recorder.states
            and {"seg": [{"id": 2, "frz": False}]} in recorder.states
        )
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_when_disabled_does_not_touch_wled(async_client: AsyncClient, wled):
    _manager, recorder = wled
    location = await create_location(async_client, "Shelf", wled_settings())
    spool = await create_spool(async_client, "PLA", location["id"])

    response = await async_client.post(
        f"{BASE}/highlight",
        json={"spools": [{"id": spool["id"], "location_id": location["id"], "rgba": None}]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["active"] is False
    assert body["located_spools"] == 0
    assert body["locations"] == []
    await asyncio.sleep(0.04)
    assert recorder.requests == []


# ── Connection test / API keys ───────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.integration
async def test_test_connection_reads_wled_info_and_maps_failures(async_client: AsyncClient, wled):
    _manager, recorder = wled

    ok = await async_client.post(f"{BASE}/test-connection", json={"url": "http://wled.local/"})
    assert ok.status_code == 200
    assert ok.json() == {"name": "Shelf LEDs", "version": "0.15.0", "leds": 300, "max_segments": 16}
    assert recorder.requests == [("GET", "http://wled.local/json/info", None)]

    invalid = await async_client.post(f"{BASE}/test-connection", json={"url": "ftp://wled.local"})
    assert invalid.status_code == 422
    invalid_creds = await async_client.post(f"{BASE}/test-connection", json={"url": "http://a:b@wled.local"})
    assert invalid_creds.status_code == 422

    recorder.fail = True
    offline = await async_client.post(f"{BASE}/test-connection", json={"url": "http://wled.local"})
    assert offline.status_code == 502
    assert offline.json()["detail"] == "Could not connect to WLED"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_test_connection_reports_wled_http_errors(async_client: AsyncClient, monkeypatch, wled):
    manager, _recorder = wled
    manager._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503, json={})))

    response = await async_client.post(f"{BASE}/test-connection", json={"url": "http://wled.local"})
    assert response.status_code == 502
    assert response.json()["detail"] == "WLED returned HTTP 503"
    await manager._client.aclose()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_api_key_with_inventory_scope_can_manage_wled_config(async_client: AsyncClient, wled, db_session):
    """SpoolBuddy's standard API key (can_manage_inventory) can read/write config and test WLED."""
    from backend.app.core.auth import generate_api_key
    from backend.app.models.api_key import APIKey
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="auth_enabled", value="true"))
    full_key, key_hash, key_prefix = generate_api_key()
    db_session.add(
        APIKey(
            name="spoolbuddy",
            key_hash=key_hash,
            key_prefix=key_prefix,
            can_read_status=True,
            can_manage_inventory=True,
            enabled=True,
        )
    )
    await db_session.commit()
    headers = {"X-API-Key": full_key}

    config = await async_client.get(f"{BASE}/config", headers=headers)
    assert config.status_code == 200, config.text
    saved = await async_client.put(f"{BASE}/config", json=config_payload(), headers=headers)
    assert saved.status_code == 200, saved.text
    tested = await async_client.post(f"{BASE}/test-connection", json={"url": "http://wled.local"}, headers=headers)
    assert tested.status_code == 200, tested.text

    # The highlight endpoint only needs can_read_status.
    highlighted = await async_client.post(f"{BASE}/highlight", json={"spool_ids": []}, headers=headers)
    assert highlighted.status_code == 200, highlighted.text
