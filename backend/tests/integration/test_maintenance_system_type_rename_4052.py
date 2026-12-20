"""A default maintenance type keeps its name, so its tracking survives (#4052).

Default types are known by their name: renaming one made the next load treat it
as an old default and replace it, together with every printer's tracking of it.
"""

import pytest
from httpx import AsyncClient


async def _performed_default_item(async_client: AsyncClient, printer_factory) -> dict:
    printer = await printer_factory(name="Rename Guard Printer")
    overview = (await async_client.get(f"/api/v1/maintenance/printers/{printer.id}")).json()
    item = overview["maintenance_items"][0]
    performed = await async_client.post(f"/api/v1/maintenance/items/{item['id']}/perform", json={"notes": "done"})
    assert performed.status_code == 200
    return {"printer_id": printer.id, **performed.json()}


def _item(overview: dict, item_id: int) -> dict | None:
    return next((i for i in overview["maintenance_items"] if i["id"] == item_id), None)


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("field", ["name", "description"])
async def test_renaming_a_default_type_is_refused_and_its_tracking_is_kept(
    async_client: AsyncClient, printer_factory, field
):
    item = await _performed_default_item(async_client, printer_factory)
    type_id = item["maintenance_type_id"]

    response = await async_client.patch(f"/api/v1/maintenance/types/{type_id}", json={field: "Renamed"})

    assert response.status_code == 400
    overview = (await async_client.get(f"/api/v1/maintenance/printers/{item['printer_id']}")).json()
    kept = _item(overview, item["id"])
    assert kept is not None
    assert kept["maintenance_type_id"] == type_id
    assert kept["maintenance_type_name"] == item["maintenance_type_name"]
    assert kept["last_performed_at"] is not None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_default_type_takes_its_own_name_and_other_fields(async_client: AsyncClient, printer_factory):
    item = await _performed_default_item(async_client, printer_factory)
    types = (await async_client.get("/api/v1/maintenance/types")).json()
    current = next(t for t in types if t["id"] == item["maintenance_type_id"])

    response = await async_client.patch(
        f"/api/v1/maintenance/types/{current['id']}",
        json={"name": current["name"], "description": current["description"], "default_interval_hours": 321.0},
    )

    assert response.status_code == 200
    assert response.json()["default_interval_hours"] == 321.0


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_custom_type_can_still_be_renamed(async_client: AsyncClient):
    created = await async_client.post(
        "/api/v1/maintenance/types",
        json={"name": "My Task", "default_interval_hours": 10.0, "interval_type": "hours"},
    )
    type_id = created.json()["id"]

    response = await async_client.patch(
        f"/api/v1/maintenance/types/{type_id}", json={"name": "My Renamed Task", "description": "x"}
    )

    assert response.status_code == 200
    assert response.json()["name"] == "My Renamed Task"
