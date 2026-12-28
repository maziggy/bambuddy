"""Integration tests for /inventory/wled-search (WLED filament-search highlight)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from httpx import AsyncClient

from backend.app.api.routes import wled_spool_search as wled_routes
from backend.app.services.wled_spool_search import WLEDSpoolSearchManager

BASE = "/api/v1/inventory/wled-search"


class Recorder:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        self.fail = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, payload))
        if self.fail:
            raise httpx.ConnectError("offline", request=request)
        if request.url.path == "/json/info":
            return httpx.Response(
                200,
                json={"name": "Shelf LEDs", "ver": "0.15.0", "leds": {"count": 40, "maxseg": 16}},
            )
        return httpx.Response(200, json={"success": True})

    @property
    def states(self) -> list[dict]:
        return [payload for method, path, payload in self.requests if method == "POST" and path == "/json/state"]


@pytest.fixture
async def wled(monkeypatch):
    recorder = Recorder()
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    manager = WLEDSpoolSearchManager(client=client, debounce_seconds=0.005, tick_seconds=0.01, retry_seconds=0.05)
    monkeypatch.setattr(wled_routes, "wled_spool_search_manager", manager)
    yield manager, recorder
    await manager.shutdown()
    await client.aclose()


def config_payload(**overrides) -> dict:
    payload = {
        "enabled": True,
        "location_format": "{shelf} Row {row} Col {col}",
        "brightness": 100,
        "color": "#00E676",
        "pulse": False,
        "spool_color": False,
        "shelves": [
            {
                "name": "Billy-01",
                "enabled": True,
                "url": "http://wled.local",
                "segment_id": 0,
                "rows": 4,
                "cols": 5,
                "pixels_per_spool": 2,
            }
        ],
    }
    payload.update(overrides)
    return payload


async def create_spool(client: AsyncClient, material: str, storage_location: str | None = None, rgba: str = "FFFFFFFF"):
    response = await client.post(
        "/api/v1/inventory/spools",
        json={"material": material, "storage_location": storage_location, "rgba": rgba},
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_config_defaults_validation_and_persistence(async_client: AsyncClient, wled):
    manager, _recorder = wled

    defaults = await async_client.get(f"{BASE}/config")
    assert defaults.status_code == 200
    assert defaults.json() == {
        "enabled": False,
        "location_format": "{shelf} Row {row} Col {col}",
        "brightness": 100,
        "color": "#00E676",
        "pulse": True,
        "spool_color": False,
        "shelves": [],
    }

    payload = config_payload(
        brightness=60,
        color="#ff0000",
        pulse=True,
        spool_color=True,
        location_format="Regal {shelf} Reihe {row} Spalte {col}",
        shelves=[
            {
                "name": "  Billy-01 ",
                "enabled": True,
                "url": " http://192.168.1.50/ ",
                "segment_id": 0,
                "rows": 4,
                "cols": 5,
                "pixels_per_spool": 2,
            },
            {
                "name": "Billy-02",
                "enabled": True,
                "url": "http://192.168.1.50",
                "segment_id": 1,
                "rows": 2,
                "cols": 3,
                "pixels_per_spool": 1,
            },
        ],
    )
    saved = await async_client.put(f"{BASE}/config", json=payload)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["color"] == "#FF0000"
    assert body["brightness"] == 60
    assert body["spool_color"] is True
    assert body["shelves"][0]["name"] == "Billy-01"
    assert body["shelves"][0]["url"] == "http://192.168.1.50"
    assert manager.config.model_dump() == body

    reloaded = await async_client.get(f"{BASE}/config")
    assert reloaded.status_code == 200
    assert reloaded.json() == body


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("overrides", "message_part"),
    [
        ({"shelves": [{"name": "Billy-01", "enabled": True, "url": "http://wled.local"}] * 2}, "used more than once"),
        ({"location_format": "{shelf} {row}"}, "must contain {shelf}, {row} and {col}"),
        ({"shelves": [{"name": "Billy-01", "enabled": True, "url": None}]}, "WLED URL is required"),
        ({"shelves": [{"name": "Billy-01", "enabled": True, "url": "ftp://wled.local"}]}, "WLED URL"),
        (
            {
                "shelves": [
                    {
                        "name": "B",
                        "enabled": True,
                        "url": "http://wled.local",
                        "rows": 12,
                        "cols": 12,
                        "pixels_per_spool": 8,
                    }
                ]
            },
            "at most 300",
        ),
        ({"color": "green"}, "#RRGGBB"),
        (
            {"shelves": [{"name": f"S{i}", "enabled": True, "url": f"http://wled{i}.local"} for i in range(5)]},
            "at most 4",
        ),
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


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_maps_matching_spools_and_clear_unfreezes(async_client: AsyncClient, wled):
    manager, recorder = wled

    first = await create_spool(async_client, "PLA", "Billy-01 Row 2 Col 5", "FF0000FF")
    second = await create_spool(async_client, "PETG", "Billy-01 Row 1 Col 2", "00FF00FF")
    unplaced = await create_spool(async_client, "ABS", None)
    archived = await create_spool(async_client, "TPU", "Billy-01 Row 4 Col 1", "0000FFFF")
    archived_resp = await async_client.post(f"/api/v1/inventory/spools/{archived['id']}/archive")
    assert archived_resp.status_code == 200

    saved = await async_client.put(f"{BASE}/config", json=config_payload())
    assert saved.status_code == 200

    response = await async_client.post(
        f"{BASE}/highlight",
        json={"spool_ids": [first["id"], second["id"], unplaced["id"], archived["id"], 99999, first["id"], -5]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "active": True,
        "matched_spools": 3,
        "located_spools": 2,
        "shelves": [{"name": "Billy-01", "count": 2}],
    }

    await asyncio.sleep(0.05)
    assert recorder.states
    frame = recorder.states[-1]
    assert frame["seg"][0]["id"] == 0
    leds = frame["seg"][0]["i"]
    assert len(leds) == 40
    # Row 2 Col 5 -> LEDs 10, 11; Row 1 Col 2 -> LEDs 2, 3 (default highlight colour).
    assert leds[10] == leds[11] == "00E676"
    assert leds[2] == leds[3] == "00E676"
    # Archived spool at Row 4 Col 1 (LEDs 38, 39) is not highlighted.
    assert leds[38] == leds[39] == "000000"
    assert all(color == "000000" for index, color in enumerate(leds) if index not in {2, 3, 10, 11})

    cleared = await async_client.post(f"{BASE}/highlight", json={"spool_ids": []})
    assert cleared.status_code == 200
    assert cleared.json()["active"] is False
    await asyncio.sleep(0.04)
    assert recorder.states[-1] == {"seg": [{"id": 0, "frz": False}]}
    assert manager._touched == set()

    # The explicit clear endpoint is idempotent.
    again = await async_client.post(f"{BASE}/clear")
    assert again.status_code == 200
    assert again.json()["active"] is False


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_can_use_spool_colour_and_custom_format(async_client: AsyncClient, wled):
    _manager, recorder = wled
    spool = await create_spool(async_client, "PLA", "Regal Billy-01 Reihe 2 Spalte 1", "123456FF")

    saved = await async_client.put(
        f"{BASE}/config",
        json=config_payload(
            spool_color=True,
            brightness=50,
            location_format="Regal {shelf} Reihe {row} Spalte {col}",
        ),
    )
    assert saved.status_code == 200

    response = await async_client.post(f"{BASE}/highlight", json={"spool_ids": [spool["id"]]})
    assert response.status_code == 200
    assert response.json()["located_spools"] == 1
    await asyncio.sleep(0.05)
    leds = recorder.states[-1]["seg"][0]["i"]
    # Row 2 Col 1 -> LEDs 18, 19; spool colour 0x123456 at 50 % brightness.
    assert leds[18] == leds[19] == "091A2B"
    assert leds[16] == leds[17] == "000000"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_accepts_frontend_spool_payload_for_spoolman_mode(async_client: AsyncClient, wled):
    _manager, recorder = wled
    saved = await async_client.put(f"{BASE}/config", json=config_payload(spool_color=True))
    assert saved.status_code == 200

    response = await async_client.post(
        f"{BASE}/highlight",
        json={
            "spools": [
                # These IDs do not exist in Bambuddy's internal spool table (Spoolman IDs).
                {"id": 9001, "storage_location": "Billy-01 Row 1 Col 1", "rgba": "112233FF"},
                {"id": 9002, "storage_location": "Billy-01 Row 1 Col 2", "rgba": None},
                {"id": 9001, "storage_location": "Billy-01 Row 4 Col 1", "rgba": "FFFFFF00"},
                {"id": -3, "storage_location": "Billy-01 Row 2 Col 1", "rgba": None},
                {"id": 9003, "storage_location": None, "rgba": "AABBCCFF"},
            ]
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "active": True,
        "matched_spools": 3,
        "located_spools": 2,
        "shelves": [{"name": "Billy-01", "count": 2}],
    }

    await asyncio.sleep(0.05)
    leds = recorder.states[-1]["seg"][0]["i"]
    # Row 1 Col 1/2 -> LEDs 0..3. First entry wins for duplicate id 9001.
    assert leds[0] == leds[1] == "112233"
    assert leds[2] == leds[3] == "00E676"
    assert leds[38] == leds[39] == "000000"

    cleared = await async_client.post(f"{BASE}/highlight", json={"spools": []})
    assert cleared.status_code == 200
    assert cleared.json()["active"] is False


@pytest.mark.asyncio
@pytest.mark.integration
async def test_highlight_when_disabled_does_not_touch_wled(async_client: AsyncClient, wled):
    _manager, recorder = wled
    spool = await create_spool(async_client, "PLA", "Billy-01 Row 1 Col 1")

    response = await async_client.post(f"{BASE}/highlight", json={"spool_ids": [spool["id"]]})
    assert response.status_code == 200
    assert response.json() == {
        "active": False,
        "matched_spools": 0,
        "located_spools": 0,
        "shelves": [],
    }
    await asyncio.sleep(0.04)
    assert recorder.requests == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_test_connection_reads_wled_info_and_maps_failures(async_client: AsyncClient, wled):
    _manager, recorder = wled

    ok = await async_client.post(f"{BASE}/test-connection", json={"url": "http://wled.local/"})
    assert ok.status_code == 200
    assert ok.json() == {"name": "Shelf LEDs", "version": "0.15.0", "leds": 40, "max_segments": 16}
    assert recorder.requests == [("GET", "/json/info", None)]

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
