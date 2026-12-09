"""Color catalog sync from FilamentColors.xyz, all manufacturers or a selection.

FilamentColors.xyz is replaced by an httpx mock transport, so the tests see
exactly which requests the sync makes and what the catalog ends up holding.
"""

import json
from unittest.mock import patch

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes import inventory
from backend.app.models.color_catalog import ColorCatalogEntry

SYNC = "/api/v1/inventory/colors/sync"
MANUFACTURERS = "/api/v1/inventory/colors/sync/manufacturers"


def _swatch(manufacturer: str, color: str, hex_color: str = "ff0000", material: str = "PLA") -> dict:
    return {
        "manufacturer": {"id": 1, "name": manufacturer},
        "filament_type": {"name": material},
        "color_name": color,
        "hex_color": hex_color,
    }


class FilamentColorsStub:
    """Stands in for filamentcolors.xyz/api: serves pages and records the requests made."""

    def __init__(self, swatches_by_manufacturer: dict[int, list[dict]], page_size: int = 100):
        self.swatches = swatches_by_manufacturer
        self.manufacturers = [{"id": i, "name": f"Maker {i}", "website": ""} for i in swatches_by_manufacturer]
        self.page_size_cap = page_size
        self.requests: list[httpx.Request] = []
        # Answer these requests (in order) with 429 before behaving normally.
        self.throttle_next = 0
        # Answer the first try of every distinct request with 429, the retry normally.
        self.throttle_first_try_of_each = False
        self.retry_after = "0"
        self._seen: set[str] = set()

    def _paginate(self, items: list[dict], request: httpx.Request, default_size: int) -> httpx.Response:
        params = request.url.params
        page = int(params.get("page", 1))
        size = min(int(params.get("page_size", default_size)), self.page_size_cap)
        chunk = items[(page - 1) * size : page * size]
        has_next = page * size < len(items)
        return httpx.Response(
            200,
            json={
                "count": len(items),
                "next": f"{request.url}&page={page + 1}" if has_next else None,
                "results": chunk,
            },
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        first_try = str(request.url) not in self._seen
        self._seen.add(str(request.url))
        if self.throttle_next > 0 or (self.throttle_first_try_of_each and first_try):
            self.throttle_next = max(self.throttle_next - 1, 0)
            return httpx.Response(429, headers={"Retry-After": self.retry_after}, json={"detail": "throttled"})

        path = request.url.path
        params = request.url.params
        if path.endswith("/manufacturer/"):
            return self._paginate(self.manufacturers, request, default_size=2)
        if path.endswith("/swatch/"):
            if "manufacturer__id" in params:
                items = self.swatches.get(int(params["manufacturer__id"]), [])
            else:
                items = [swatch for group in self.swatches.values() for swatch in group]
            return self._paginate(items, request, default_size=15)
        return httpx.Response(404)

    def swatch_requests(self) -> list[httpx.QueryParams]:
        return [r.url.params for r in self.requests if r.url.path.endswith("/swatch/")]


@pytest.fixture
def stub():
    """Two manufacturers; Maker 1 has three swatches, Maker 2 two."""
    return FilamentColorsStub(
        {
            1: [_swatch("Maker 1", "Red"), _swatch("Maker 1", "Blue", "0000ff"), _swatch("Maker 1", "Green", "00ff00")],
            2: [_swatch("Maker 2", "Black", "000000"), _swatch("Maker 2", "White", "ffffff")],
        }
    )


@pytest.fixture(autouse=True)
def reset_manufacturer_cache():
    inventory._filamentcolors_manufacturers_cache = None
    yield
    inventory._filamentcolors_manufacturers_cache = None


@pytest.fixture
def filamentcolors(stub):
    def make_client():
        return httpx.AsyncClient(transport=httpx.MockTransport(stub.handler))

    with patch.object(inventory, "_filamentcolors_client", new=make_client):
        yield stub


def _events(response) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in response.text.splitlines() if line.startswith("data: ")]


async def _catalog(db_session: AsyncSession) -> set[tuple[str, str]]:
    rows = await db_session.execute(select(ColorCatalogEntry.manufacturer, ColorCatalogEntry.color_name))
    return {(m, c) for m, c in rows.all()}


@pytest.fixture
async def auth_on(db_session: AsyncSession):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="auth_enabled", value="true"))
    await db_session.commit()


# ---- POST /colors/sync -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_without_body_fetches_every_manufacturer_in_big_pages(async_client: AsyncClient, filamentcolors):
    response = await async_client.post(SYNC)

    assert response.status_code == 200
    events = _events(response)
    assert events[-1] == {
        "type": "complete",
        "added": 5,
        "skipped": 0,
        "total_fetched": 5,
        "total_available": 5,
    }
    (request,) = filamentcolors.swatch_requests()
    assert request["page_size"] == "100"
    assert "manufacturer__id" not in request


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_without_manufacturer_ids_is_the_same_as_no_body(async_client: AsyncClient, filamentcolors):
    for body in ({}, {"manufacturer_ids": None}, {"manufacturer_ids": []}):
        filamentcolors.requests.clear()
        response = await async_client.post(SYNC, json=body)

        assert _events(response)[-1]["total_fetched"] == 5
        assert all("manufacturer__id" not in p for p in filamentcolors.swatch_requests())


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_with_manufacturer_ids_asks_only_for_those_manufacturers(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    response = await async_client.post(SYNC, json={"manufacturer_ids": [2]})

    assert response.status_code == 200
    assert [p["manufacturer__id"] for p in filamentcolors.swatch_requests()] == ["2"]
    assert await _catalog(db_session) == {("Maker 2", "Black"), ("Maker 2", "White")}
    assert _events(response)[-1]["added"] == 2


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_with_several_manufacturers_reports_progress_against_the_whole_selection(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    response = await async_client.post(SYNC, json={"manufacturer_ids": [1, 2, 2]})

    events = _events(response)
    progress = [e for e in events if e["type"] == "progress"]
    # The selection's total is known from the first event on, and a repeated id is asked for once.
    assert {e["total_available"] for e in events} == {5}
    assert [e["total_fetched"] for e in progress] == [3, 5]
    assert events[-1]["type"] == "complete"
    assert sorted(p["manufacturer__id"] for p in filamentcolors.swatch_requests()) == ["1", "2"]
    assert len(await _catalog(db_session)) == 5


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_follows_the_pages_of_a_big_manufacturer(async_client: AsyncClient, db_session: AsyncSession):
    big = FilamentColorsStub({7: [_swatch("Big", f"Color {i}") for i in range(250)]})

    with patch.object(
        inventory, "_filamentcolors_client", new=lambda: httpx.AsyncClient(transport=httpx.MockTransport(big.handler))
    ):
        response = await async_client.post(SYNC, json={"manufacturer_ids": [7]})

    assert [p["page"] for p in big.swatch_requests()] == ["1", "2", "3"]
    assert _events(response)[-1] == {
        "type": "complete",
        "added": 250,
        "skipped": 0,
        "total_fetched": 250,
        "total_available": 250,
    }
    assert len(await _catalog(db_session)) == 250


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_skips_colors_the_catalog_already_has(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    db_session.add(ColorCatalogEntry(manufacturer="Maker 1", color_name="Red", hex_color="#112233", material="PLA"))
    await db_session.commit()

    response = await async_client.post(SYNC, json={"manufacturer_ids": [1]})

    assert _events(response)[-1]["added"] == 2
    assert _events(response)[-1]["skipped"] == 1
    # The user's own entry is left as it was.
    red = (
        await db_session.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.color_name == "Red"))
    ).scalar_one()
    assert red.hex_color == "#112233"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_stores_colors_as_upper_case_hex_with_a_hash(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    await async_client.post(SYNC, json={"manufacturer_ids": [1]})

    blue = (
        await db_session.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.color_name == "Blue"))
    ).scalar_one()
    assert blue.hex_color == "#0000FF"
    assert blue.material == "PLA"
    assert blue.is_default is False


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_waits_out_a_throttled_answer_and_goes_on(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    filamentcolors.throttle_next = 2

    response = await async_client.post(SYNC)

    assert _events(response)[-1]["type"] == "complete"
    assert len(filamentcolors.requests) == 3
    assert len(await _catalog(db_session)) == 5


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_that_stays_throttled_ends_with_an_error_event(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    filamentcolors.throttle_next = 99

    response = await async_client.post(SYNC)

    events = _events(response)
    assert [e["type"] for e in events] == ["error"]
    assert "429" in events[0]["error"]
    # One try and two retries, then it gives up instead of hammering the API.
    assert len(filamentcolors.requests) == 3
    assert await _catalog(db_session) == set()


@pytest.fixture
def sleeps():
    """Record the waits instead of sitting them out."""
    waited: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waited.append(seconds)

    with patch.object(inventory.asyncio, "sleep", new=fake_sleep):
        yield waited


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_waits_for_the_time_the_throttled_answer_names(async_client: AsyncClient, filamentcolors, sleeps):
    filamentcolors.throttle_next = 1
    filamentcolors.retry_after = "30"

    response = await async_client.post(SYNC)

    assert _events(response)[-1]["type"] == "complete"
    assert sleeps == [30.0]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_gives_up_when_the_waits_add_up_past_the_budget(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors, sleeps
):
    # Every request is throttled with a 65 s wait (the cap per wait): the first wait fits
    # into the 120 s budget, the second does not, so the sync stops instead of hanging.
    filamentcolors.throttle_next = 99
    filamentcolors.retry_after = "500"

    response = await async_client.post(SYNC)

    events = _events(response)
    assert [e["type"] for e in events] == ["error"]
    assert "keeps throttling" in events[0]["error"]
    assert sleeps == [inventory.FILAMENT_COLORS_MAX_RETRY_WAIT]
    assert len(filamentcolors.requests) == 2
    assert await _catalog(db_session) == set()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_wait_budget_is_shared_by_all_pages_of_a_sync(async_client: AsyncClient, sleeps):
    # Three pages, each throttled once for 50 s: 50 + 50 fit into 120 s, the third wait does not.
    paged = FilamentColorsStub({1: [_swatch("Maker 1", f"Color {i}") for i in range(5)]}, page_size=2)
    paged.throttle_first_try_of_each = True
    paged.retry_after = "50"

    with patch.object(
        inventory, "_filamentcolors_client", new=lambda: httpx.AsyncClient(transport=httpx.MockTransport(paged.handler))
    ):
        response = await async_client.post(SYNC)

    events = _events(response)
    assert [e["type"] for e in events] == ["progress", "progress", "error"]
    assert "keeps throttling" in events[-1]["error"]
    assert sleeps == [50.0, 50.0]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_sync_requires_the_update_permission(async_client: AsyncClient, auth_on, filamentcolors):
    response = await async_client.post(SYNC, json={"manufacturer_ids": [1]})

    assert response.status_code == 401
    assert filamentcolors.requests == []


# ---- GET /colors/sync/manufacturers -----------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_manufacturer_list_merges_every_page_sorted_by_name(async_client: AsyncClient):
    many = FilamentColorsStub({i: [] for i in (3, 1, 5, 2, 4)})
    many.manufacturers = [{"id": i, "name": n, "website": ""} for i, n in [(3, "cherry"), (1, "Zeta"), (5, "Alpha")]]
    many.manufacturers += [{"id": 2, "name": "beta", "website": ""}, {"id": 4, "name": "Delta", "website": ""}]

    with patch.object(
        inventory, "_filamentcolors_client", new=lambda: httpx.AsyncClient(transport=httpx.MockTransport(many.handler))
    ):
        response = await async_client.get(MANUFACTURERS)

    assert response.status_code == 200
    assert [m["name"] for m in response.json()] == ["Alpha", "beta", "cherry", "Delta", "Zeta"]
    assert [m["id"] for m in response.json()] == [5, 2, 3, 4, 1]
    assert len(many.requests) == 3  # five entries, two per page


@pytest.mark.asyncio
@pytest.mark.integration
async def test_manufacturer_list_marks_the_ones_already_in_the_catalog(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    db_session.add(ColorCatalogEntry(manufacturer="maker 2", color_name="Black", hex_color="#000000"))
    await db_session.commit()

    response = await async_client.get(MANUFACTURERS)

    assert {m["name"]: m["in_catalog"] for m in response.json()} == {"Maker 1": False, "Maker 2": True}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_manufacturer_list_is_cached_but_in_catalog_is_not(
    async_client: AsyncClient, db_session: AsyncSession, filamentcolors
):
    first = await async_client.get(MANUFACTURERS)
    requests_after_first = len(filamentcolors.requests)

    db_session.add(ColorCatalogEntry(manufacturer="Maker 1", color_name="Red", hex_color="#FF0000"))
    await db_session.commit()
    second = await async_client.get(MANUFACTURERS)

    assert len(filamentcolors.requests) == requests_after_first
    assert [m["name"] for m in second.json()] == [m["name"] for m in first.json()]
    assert {m["name"]: m["in_catalog"] for m in second.json()}["Maker 1"] is True


@pytest.mark.asyncio
@pytest.mark.integration
async def test_manufacturer_list_is_a_bad_gateway_when_filamentcolors_fails(async_client: AsyncClient):
    def down(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    with patch.object(
        inventory, "_filamentcolors_client", new=lambda: httpx.AsyncClient(transport=httpx.MockTransport(down))
    ):
        response = await async_client.get(MANUFACTURERS)

    assert response.status_code == 502


@pytest.mark.asyncio
@pytest.mark.integration
async def test_manufacturer_list_is_a_bad_gateway_when_it_stays_throttled(
    async_client: AsyncClient, filamentcolors, sleeps
):
    filamentcolors.throttle_next = 99
    filamentcolors.retry_after = "500"

    response = await async_client.get(MANUFACTURERS)

    assert response.status_code == 502
    assert sleeps == [inventory.FILAMENT_COLORS_MAX_RETRY_WAIT]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_manufacturer_list_requires_a_login_when_auth_is_on(async_client: AsyncClient, auth_on, filamentcolors):
    response = await async_client.get(MANUFACTURERS)

    assert response.status_code == 401
    assert filamentcolors.requests == []
