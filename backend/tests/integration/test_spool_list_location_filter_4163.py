"""#4163: the spool lists can be narrowed to storage locations.

A small device (ESPoolBuddy) showing one shelf shouldn't have to read the
whole inventory. ``location_id`` (repeatable) and ``no_location`` filter both
the built-in and the Spoolman list; without them nothing changes.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.location import Location
from backend.app.models.spool import Spool

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture
async def shelves(db_session: AsyncSession):
    top = Location(name="Shelf top", name_key="shelf top")
    box = Location(name="Drybox", name_key="drybox")
    db_session.add_all([top, box])
    await db_session.commit()
    return top, box


@pytest.fixture
async def built_in(db_session: AsyncSession, shelves):
    top, box = shelves
    spools = {
        "top": Spool(material="PLA", label_weight=1000, weight_used=0, location_id=top.id),
        "box": Spool(material="PETG", label_weight=1000, weight_used=0, location_id=box.id),
        "loose": Spool(material="ABS", label_weight=1000, weight_used=0),
    }
    db_session.add_all(spools.values())
    await db_session.commit()
    return {name: spool.id for name, spool in spools.items()}


async def _ids(async_client: AsyncClient, url: str) -> set[int]:
    response = await async_client.get(url)
    assert response.status_code == 200, response.text
    return {spool["id"] for spool in response.json()}


class TestBuiltIn:
    async def test_without_a_filter_all_come_back(self, async_client, built_in):
        assert await _ids(async_client, "/api/v1/inventory/spools") == set(built_in.values())

    async def test_one_location(self, async_client, built_in, shelves):
        top, _ = shelves
        assert await _ids(async_client, f"/api/v1/inventory/spools?location_id={top.id}") == {built_in["top"]}

    async def test_several_locations(self, async_client, built_in, shelves):
        top, box = shelves
        url = f"/api/v1/inventory/spools?location_id={top.id}&location_id={box.id}"
        assert await _ids(async_client, url) == {built_in["top"], built_in["box"]}

    async def test_no_location(self, async_client, built_in):
        assert await _ids(async_client, "/api/v1/inventory/spools?no_location=true") == {built_in["loose"]}

    async def test_a_location_or_none(self, async_client, built_in, shelves):
        _, box = shelves
        url = f"/api/v1/inventory/spools?location_id={box.id}&no_location=true"
        assert await _ids(async_client, url) == {built_in["box"], built_in["loose"]}

    async def test_an_unknown_location_is_empty(self, async_client, built_in):
        assert await _ids(async_client, "/api/v1/inventory/spools?location_id=9999") == set()

    async def test_archived_stay_out(self, async_client, built_in, shelves, db_session):
        from datetime import datetime

        top, _ = shelves
        spool = await db_session.get(Spool, built_in["top"])
        spool.archived_at = datetime(2026, 12, 28)
        await db_session.commit()
        assert await _ids(async_client, f"/api/v1/inventory/spools?location_id={top.id}") == set()


def _spoolman_spool(spool_id: int, location: str | None) -> dict:
    return {
        "id": spool_id,
        "filament": {"id": 7, "name": "PLA Basic", "material": "PLA", "color_hex": "FF0000", "weight": 1000},
        "remaining_weight": 750.0,
        "used_weight": 250.0,
        "location": location,
        "registered": "2024-01-01T00:00:00+00:00",
        "archived": False,
        "extra": {},
    }


@pytest.fixture
async def spoolman(db_session: AsyncSession, shelves):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="spoolman_enabled", value="true"))
    db_session.add(Settings(key="spoolman_url", value="http://localhost:7912"))
    await db_session.commit()
    client = MagicMock()
    client.base_url = "http://localhost:7912"
    client.health_check = AsyncMock(return_value=True)
    client.get_distinct_locations = AsyncMock(return_value=[])
    client.get_all_spools = AsyncMock(
        return_value=[_spoolman_spool(1, "Shelf top"), _spoolman_spool(2, "drybox"), _spoolman_spool(3, None)]
    )
    with (
        patch("backend.app.api.routes.spoolman_inventory.get_spoolman_client", AsyncMock(return_value=client)),
        patch("backend.app.api.routes.spoolman_inventory.init_spoolman_client", AsyncMock(return_value=client)),
    ):
        yield client


class TestSpoolman:
    async def test_without_a_filter_all_come_back(self, async_client, spoolman):
        assert await _ids(async_client, "/api/v1/spoolman/inventory/spools") == {1, 2, 3}

    async def test_one_location(self, async_client, spoolman, shelves):
        top, _ = shelves
        assert await _ids(async_client, f"/api/v1/spoolman/inventory/spools?location_id={top.id}") == {1}

    async def test_several_locations(self, async_client, spoolman, shelves):
        top, box = shelves
        url = f"/api/v1/spoolman/inventory/spools?location_id={top.id}&location_id={box.id}"
        assert await _ids(async_client, url) == {1, 2}

    async def test_no_location(self, async_client, spoolman):
        assert await _ids(async_client, "/api/v1/spoolman/inventory/spools?no_location=true") == {3}

    async def test_a_location_or_none(self, async_client, spoolman, shelves):
        _, box = shelves
        url = f"/api/v1/spoolman/inventory/spools?location_id={box.id}&no_location=true"
        assert await _ids(async_client, url) == {2, 3}

    async def test_an_unknown_location_is_empty(self, async_client, spoolman):
        assert await _ids(async_client, "/api/v1/spoolman/inventory/spools?location_id=9999") == set()

    async def test_the_filtered_spools_keep_their_details(self, async_client, spoolman, shelves):
        top, _ = shelves
        response = await async_client.get(f"/api/v1/spoolman/inventory/spools?location_id={top.id}")
        [spool] = response.json()
        assert spool["location_id"] == top.id
        assert spool["k_profiles"] == []
        assert spool["suppliers"] == []
