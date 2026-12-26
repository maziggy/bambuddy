"""Integration tests for /inventory/locations (#1004)."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.location import Location
from backend.app.services.location_service import assign_location_name


@pytest.mark.asyncio
@pytest.mark.integration
async def test_locations_crud_and_spool_link(async_client: AsyncClient, db_session: AsyncSession):
    create_resp = await async_client.post("/api/v1/inventory/locations", json={"name": "Shelf A"})
    assert create_resp.status_code == 201
    loc = create_resp.json()
    assert loc["name"] == "Shelf A"
    assert loc["spool_count"] == 0

    dup_resp = await async_client.post("/api/v1/inventory/locations", json={"name": "shelf a"})
    assert dup_resp.status_code == 409

    spool_resp = await async_client.post(
        "/api/v1/inventory/spools",
        json={"material": "PLA", "location_id": loc["id"]},
    )
    assert spool_resp.status_code == 200
    spool = spool_resp.json()
    assert spool["location_id"] == loc["id"]
    assert spool["storage_location"] == "Shelf A"

    list_resp = await async_client.get("/api/v1/inventory/locations")
    assert list_resp.status_code == 200
    listed = {item["id"]: item for item in list_resp.json()}
    assert listed[loc["id"]]["spool_count"] == 1

    delete_resp = await async_client.delete(f"/api/v1/inventory/locations/{loc['id']}")
    assert delete_resp.status_code == 409

    clear_resp = await async_client.patch(
        f"/api/v1/inventory/spools/{spool['id']}",
        json={"location_id": None},
    )
    assert clear_resp.status_code == 200

    delete_resp2 = await async_client.delete(f"/api/v1/inventory/locations/{loc['id']}")
    assert delete_resp2.status_code == 200


@pytest.mark.asyncio
@pytest.mark.integration
async def test_list_locations_sorts_naturally_not_lexicographically(async_client: AsyncClient):
    # Created out of order and with a name-shape ("Drybox N") that a plain
    # ORDER BY name would sort as "Drybox 1", "Drybox 10", "Drybox 2".
    for name in ["Drybox 10", "Drybox 2", "Drybox 1", "Shelf A"]:
        resp = await async_client.post("/api/v1/inventory/locations", json={"name": name})
        assert resp.status_code == 201, resp.text

    list_resp = await async_client.get("/api/v1/inventory/locations")
    assert list_resp.status_code == 200
    names = [loc["name"] for loc in list_resp.json()]
    assert names == ["Drybox 1", "Drybox 2", "Drybox 10", "Shelf A"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_rename_location_updates_spool_count(async_client: AsyncClient):
    create_resp = await async_client.post("/api/v1/inventory/locations", json={"name": "Old Name"})
    loc = create_resp.json()

    await async_client.post(
        "/api/v1/inventory/spools",
        json={"material": "PLA", "location_id": loc["id"]},
    )

    list_before = await async_client.get("/api/v1/inventory/locations")
    by_id = {item["id"]: item for item in list_before.json()}
    assert by_id[loc["id"]]["spool_count"] == 1

    rename_resp = await async_client.patch(
        f"/api/v1/inventory/locations/{loc['id']}",
        json={"name": "New Name"},
    )
    assert rename_resp.status_code == 200
    assert rename_resp.json()["name"] == "New Name"
    assert rename_resp.json()["spool_count"] == 1


@pytest.mark.asyncio
@pytest.mark.integration
async def test_rename_location_collision_returns_409(async_client: AsyncClient):
    first = await async_client.post("/api/v1/inventory/locations", json={"name": "Shelf A"})
    second = await async_client.post("/api/v1/inventory/locations", json={"name": "Shelf B"})
    assert first.status_code == 201
    assert second.status_code == 201

    collision = await async_client.patch(
        f"/api/v1/inventory/locations/{second.json()['id']}",
        json={"name": "Shelf A"},
    )
    assert collision.status_code == 409
    assert collision.json()["detail"] == "A location with this name already exists"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_create_location_duplicate_after_commit_returns_409(async_client: AsyncClient):
    """Second create with the same name_key must return 409, not 500."""
    first = await async_client.post("/api/v1/inventory/locations", json={"name": "Race Shelf"})
    second = await async_client.post("/api/v1/inventory/locations", json={"name": "race shelf"})
    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["detail"] == "A location with this name already exists"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_list_locations_is_read_only(async_client: AsyncClient, db_session: AsyncSession):
    """GET /locations is a pure read — no catalog rows appear without explicit writes."""
    from sqlalchemy import func, select

    loc = Location()
    assign_location_name(loc, "Local Only")
    db_session.add(loc)
    await db_session.commit()

    before = await db_session.scalar(select(func.count()).select_from(Location))
    resp = await async_client.get("/api/v1/inventory/locations")
    after = await db_session.scalar(select(func.count()).select_from(Location))

    assert resp.status_code == 200
    assert len(resp.json()) == 1
    assert before == after == 1


@pytest.mark.asyncio
@pytest.mark.integration
async def test_update_location_404_on_unknown_id(async_client: AsyncClient):
    resp = await async_client.patch(
        "/api/v1/inventory/locations/99999",
        json={"name": "Ghost"},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Location not found"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_delete_location_404_on_unknown_id(async_client: AsyncClient):
    resp = await async_client.delete("/api/v1/inventory/locations/99999")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Location not found"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_locations_routes_require_auth_when_enabled(async_client: AsyncClient):
    """All five /locations endpoints must return 401 when auth is enabled and
    no credentials are presented. Mirror of the pattern from
    test_queue_start_user_attribution._enable_auth_with_admin — required by
    project policy: every permission-gated route gets a fail-closed test on
    first ship, no follow-ups (the two CVSS 9.8/9.9 advisories shipped from
    this exact gap)."""
    await async_client.post(
        "/api/v1/auth/setup",
        json={
            "auth_enabled": True,
            "admin_username": "locations1505admin",
            "admin_password": "AdminPass1!",
        },
    )

    # GET /locations — read-gated
    list_resp = await async_client.get("/api/v1/inventory/locations")
    assert list_resp.status_code == 401, list_resp.text

    # POST /locations — write-gated
    create_resp = await async_client.post("/api/v1/inventory/locations", json={"name": "Locked"})
    assert create_resp.status_code == 401, create_resp.text

    # PATCH /locations/{id} — write-gated. Use a synthetic id; the auth gate
    # runs before the not-found check, so 401 is the correct expectation even
    # when the id doesn't exist.
    patch_resp = await async_client.patch("/api/v1/inventory/locations/99999", json={"name": "Locked2"})
    assert patch_resp.status_code == 401, patch_resp.text

    # DELETE /locations/{id} — write-gated
    delete_resp = await async_client.delete("/api/v1/inventory/locations/99999")
    assert delete_resp.status_code == 401, delete_resp.text


async def _spoolman_mode(db_session):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="spoolman_enabled", value="true"))
    db_session.add(Settings(key="spoolman_url", value="http://localhost:7912"))
    await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("spoolman", ["unreachable", "no client"])
async def test_spoolman_mode_refuses_a_delete_it_cannot_count_for(async_client: AsyncClient, db_session, spoolman):
    """SM-C13: the count fell back to the built-in table, which holds no
    Spoolman spools, so a location Spoolman spools still use was deleted."""
    from unittest.mock import AsyncMock, MagicMock, patch

    await _spoolman_mode(db_session)
    loc = (await async_client.post("/api/v1/inventory/locations", json={"name": "Shelf A"})).json()
    client = MagicMock()
    client.get_all_spools = AsyncMock(side_effect=ConnectionError("refused"))

    with patch(
        "backend.app.api.routes.inventory._ensure_spoolman_client",
        AsyncMock(return_value=client if spoolman == "unreachable" else None),
    ):
        resp = await async_client.delete(f"/api/v1/inventory/locations/{loc['id']}")

    assert resp.status_code == 503, resp.text
    names = [row["name"] for row in (await async_client.get("/api/v1/inventory/locations")).json()]
    assert "Shelf A" in names


@pytest.mark.asyncio
@pytest.mark.integration
async def test_spoolman_mode_deletes_a_location_no_spool_uses(async_client: AsyncClient, db_session):
    from unittest.mock import AsyncMock, MagicMock, patch

    await _spoolman_mode(db_session)
    loc = (await async_client.post("/api/v1/inventory/locations", json={"name": "Shelf A"})).json()
    client = MagicMock()
    client.get_all_spools = AsyncMock(return_value=[{"id": 1, "location": "Shelf B"}])

    with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
        resp = await async_client.delete(f"/api/v1/inventory/locations/{loc['id']}")

    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
@pytest.mark.integration
async def test_location_max_spools_create_update_and_clear(async_client: AsyncClient):
    created = await async_client.post("/api/v1/inventory/locations", json={"name": "Drybox 1", "max_spools": 6})
    assert created.status_code == 201, created.text
    loc = created.json()
    assert loc["max_spools"] == 6

    # A rename that leaves max_spools out keeps the limit.
    renamed = await async_client.patch(f"/api/v1/inventory/locations/{loc['id']}", json={"name": "Drybox 1b"})
    assert renamed.status_code == 200
    assert renamed.json()["max_spools"] == 6

    changed = await async_client.patch(f"/api/v1/inventory/locations/{loc['id']}", json={"max_spools": 8})
    assert changed.status_code == 200
    assert changed.json()["max_spools"] == 8

    # An explicit null removes the limit again.
    cleared = await async_client.patch(f"/api/v1/inventory/locations/{loc['id']}", json={"max_spools": None})
    assert cleared.status_code == 200
    assert cleared.json()["max_spools"] is None

    listed = {item["id"]: item for item in (await async_client.get("/api/v1/inventory/locations")).json()}
    assert listed[loc["id"]]["max_spools"] is None


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("bad", [0, -1, 1001])
async def test_location_max_spools_rejects_out_of_range(async_client: AsyncClient, bad: int):
    resp = await async_client.post("/api/v1/inventory/locations", json={"name": "Bad", "max_spools": bad})
    assert resp.status_code == 422


@pytest.mark.asyncio
@pytest.mark.integration
async def test_location_without_max_spools_has_no_limit(async_client: AsyncClient):
    resp = await async_client.post("/api/v1/inventory/locations", json={"name": "Shelf Z"})
    assert resp.status_code == 201
    assert resp.json()["max_spools"] is None


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("bad", [0, -1, 1001])
async def test_location_update_rejects_out_of_range_max_spools(async_client: AsyncClient, bad: int):
    created = await async_client.post("/api/v1/inventory/locations", json={"name": "Shelf R", "max_spools": 6})
    assert created.status_code == 201
    loc_id = created.json()["id"]

    resp = await async_client.patch(f"/api/v1/inventory/locations/{loc_id}", json={"max_spools": bad})
    assert resp.status_code == 422

    listed = {item["id"]: item for item in (await async_client.get("/api/v1/inventory/locations")).json()}
    assert listed[loc_id]["max_spools"] == 6
