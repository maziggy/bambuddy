"""#4164: storage locations can sit inside other locations.

A shelf in a rack, a rack in a room. Names stay unique across the catalog;
a nested location's path ("Garage / Rack 1 / Shelf 2") is what Spoolman's
single text field holds, and every lookup by name also takes the path.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.spool import Spool

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

URL = "/api/v1/inventory/locations"


async def _create(async_client: AsyncClient, name: str, parent: dict | None = None) -> dict:
    body = {"name": name} | ({"parent_id": parent["id"]} if parent else {})
    response = await async_client.post(URL, json=body)
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
async def tree(async_client):
    garage = await _create(async_client, "Garage")
    rack = await _create(async_client, "Rack 1", garage)
    shelf = await _create(async_client, "Shelf 2", rack)
    office = await _create(async_client, "Office")
    return {"garage": garage, "rack": rack, "shelf": shelf, "office": office}


async def _listed(async_client) -> dict[str, dict]:
    return {loc["name"]: loc for loc in (await async_client.get(URL)).json()}


class TestTheCatalog:
    async def test_a_nested_location_has_its_parent_and_path(self, async_client, tree):
        assert tree["shelf"]["parent_id"] == tree["rack"]["id"]
        assert tree["shelf"]["path"] == "Garage / Rack 1 / Shelf 2"
        assert tree["garage"]["parent_id"] is None
        assert tree["garage"]["path"] == "Garage"

    async def test_the_list_is_in_path_order(self, async_client, tree):
        paths = [loc["path"] for loc in (await async_client.get(URL)).json()]
        assert paths == ["Garage", "Garage / Rack 1", "Garage / Rack 1 / Shelf 2", "Office"]

    async def test_an_unknown_parent_is_refused(self, async_client):
        response = await async_client.post(URL, json={"name": "Shelf", "parent_id": 999})
        assert response.status_code == 404

    async def test_a_move_changes_the_path_of_everything_below(self, async_client, tree):
        response = await async_client.patch(f"{URL}/{tree['rack']['id']}", json={"parent_id": tree["office"]["id"]})
        assert response.status_code == 200, response.text
        assert response.json()["path"] == "Office / Rack 1"
        assert (await _listed(async_client))["Shelf 2"]["path"] == "Office / Rack 1 / Shelf 2"

    async def test_null_moves_it_to_the_top_and_leaving_it_out_keeps_it(self, async_client, tree):
        kept = await async_client.patch(f"{URL}/{tree['shelf']['id']}", json={"max_spools": 4})
        assert kept.json()["parent_id"] == tree["rack"]["id"]
        top = await async_client.patch(f"{URL}/{tree['shelf']['id']}", json={"parent_id": None})
        assert top.json()["parent_id"] is None
        assert top.json()["path"] == "Shelf 2"

    @pytest.mark.parametrize("target", ["garage", "shelf"])
    async def test_a_location_cannot_sit_inside_itself(self, async_client, tree, target):
        response = await async_client.patch(f"{URL}/{tree['garage']['id']}", json={"parent_id": tree[target]["id"]})
        assert response.status_code == 400
        assert (await _listed(async_client))["Garage"]["parent_id"] is None

    async def test_a_path_that_is_another_locations_name_is_refused(self, async_client, tree):
        await _create(async_client, "Office / Desk")
        desk = await _create(async_client, "Desk")
        response = await async_client.patch(f"{URL}/{desk['id']}", json={"parent_id": tree["office"]["id"]})
        assert response.status_code == 409
        assert (await _listed(async_client))["Desk"]["parent_id"] is None

    async def test_a_new_location_whose_path_is_taken_is_refused(self, async_client, tree):
        await _create(async_client, "Office / Desk")
        response = await async_client.post(URL, json={"name": "Desk", "parent_id": tree["office"]["id"]})
        assert response.status_code == 409
        assert "Desk" not in await _listed(async_client)

    async def test_a_move_to_an_unknown_parent_is_refused(self, async_client, tree):
        response = await async_client.patch(f"{URL}/{tree['office']['id']}", json={"parent_id": 999})
        assert response.status_code == 404
        assert (await _listed(async_client))["Office"]["parent_id"] is None

    async def test_a_name_that_is_another_locations_path_is_refused(self, async_client, tree):
        response = await async_client.post(URL, json={"name": "garage / rack 1"})
        assert response.status_code == 409

    async def test_a_rename_reaches_the_paths_below(self, async_client, tree):
        await async_client.patch(f"{URL}/{tree['garage']['id']}", json={"name": "Workshop"})
        assert (await _listed(async_client))["Shelf 2"]["path"] == "Workshop / Rack 1 / Shelf 2"

    async def test_deleting_one_moves_its_children_up(self, async_client, tree):
        response = await async_client.delete(f"{URL}/{tree['rack']['id']}")
        assert response.status_code == 200, response.text
        shelf = (await _listed(async_client))["Shelf 2"]
        assert shelf["parent_id"] == tree["garage"]["id"]
        assert shelf["path"] == "Garage / Shelf 2"


class TestTheSpoolList:
    @pytest.fixture
    async def spools(self, db_session: AsyncSession, tree):
        made = {
            name: Spool(material="PLA", label_weight=1000, weight_used=0, location_id=tree[name]["id"])
            for name in ("garage", "rack", "shelf", "office")
        }
        db_session.add_all(made.values())
        await db_session.commit()
        return {name: spool.id for name, spool in made.items()}

    async def _ids(self, async_client, query: str) -> set[int]:
        response = await async_client.get(f"/api/v1/inventory/spools?{query}")
        assert response.status_code == 200, response.text
        return {s["id"] for s in response.json()}

    async def test_include_children_takes_the_whole_branch(self, async_client, tree, spools):
        query = f"location_id={tree['rack']['id']}&include_children=true"
        assert await self._ids(async_client, query) == {spools["rack"], spools["shelf"]}

    async def test_without_it_only_that_location(self, async_client, tree, spools):
        assert await self._ids(async_client, f"location_id={tree['rack']['id']}") == {spools["rack"]}


@pytest.fixture
async def spoolman_on(db_session: AsyncSession):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="spoolman_enabled", value="true"))
    db_session.add(Settings(key="spoolman_url", value="http://localhost:7912"))
    await db_session.commit()


class TestSpoolman:
    async def test_a_spool_gets_the_full_path(self, async_client, tree, db_session):
        from backend.app.services.location_service import resolve_spoolman_location_string

        text, changed = await resolve_spoolman_location_string(
            db_session, location_id=tree["shelf"]["id"], fields_set={"location_id"}
        )
        assert (text, changed) == ("Garage / Rack 1 / Shelf 2", True)

    async def test_its_path_and_its_bare_name_both_find_it(self, async_client, tree, db_session):
        from backend.app.services.location_service import enrich_spool_dicts_with_location_id

        spools = [{"storage_location": "Garage / Rack 1 / Shelf 2"}, {"storage_location": "shelf 2"}, {}]
        await enrich_spool_dicts_with_location_id(db_session, spools)
        assert [s["location_id"] for s in spools] == [tree["shelf"]["id"], tree["shelf"]["id"], None]

    async def test_a_name_with_a_slash_is_not_split(self, async_client, db_session):
        from backend.app.services.location_service import enrich_spool_dicts_with_location_id

        flat = await _create(async_client, "Box A / B")
        spools = [{"storage_location": "Box A / B"}, {"storage_location": "Box A"}]
        await enrich_spool_dicts_with_location_id(db_session, spools)
        assert [s["location_id"] for s in spools] == [flat["id"], None]

    async def test_the_sync_does_not_import_a_known_path(self, async_client, tree, db_session):
        from backend.app.services.location_service import sync_locations_from_spoolman

        client = MagicMock()
        client.get_distinct_locations = AsyncMock(return_value=["Garage / Rack 1 / Shelf 2", "Attic"])
        assert await sync_locations_from_spoolman(db_session, client) is True
        await db_session.commit()
        names = set(await _listed(async_client))
        assert names == {"Garage", "Rack 1", "Shelf 2", "Office", "Attic"}

    async def test_spools_count_by_path_and_name(self, async_client, tree, spoolman_on):
        client = MagicMock()
        client.get_all_spools = AsyncMock(
            return_value=[
                {"id": 1, "location": "Garage / Rack 1 / Shelf 2"},
                {"id": 2, "location": "Shelf 2"},
                {"id": 3, "location": "Garage"},
            ]
        )
        client.get_distinct_locations = AsyncMock(return_value=[])
        with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
            listed = await _listed(async_client)
        assert listed["Shelf 2"]["spool_count"] == 2
        assert listed["Garage"]["spool_count"] == 1
        assert listed["Rack 1"]["spool_count"] == 0

    async def test_a_move_rewrites_spoolmans_strings_below(self, async_client, tree, spoolman_on):
        client = MagicMock()
        client.rename_location = AsyncMock(return_value=0)
        client.get_all_spools = AsyncMock(return_value=[])
        with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
            response = await async_client.patch(f"{URL}/{tree['rack']['id']}", json={"parent_id": tree["office"]["id"]})
        assert response.status_code == 200, response.text
        moves = {call.args for call in client.rename_location.await_args_list}
        assert moves == {
            ("Garage / Rack 1", "Office / Rack 1"),
            ("Rack 1", "Office / Rack 1"),
            ("Garage / Rack 1 / Shelf 2", "Office / Rack 1 / Shelf 2"),
            ("Shelf 2", "Office / Rack 1 / Shelf 2"),
        }

    async def test_a_move_to_the_top_sends_no_rename_to_the_same_string(self, async_client, tree, spoolman_on):
        client = MagicMock()
        client.rename_location = AsyncMock(return_value=0)
        client.get_all_spools = AsyncMock(return_value=[])
        with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
            await async_client.patch(f"{URL}/{tree['rack']['id']}", json={"parent_id": None})
        moves = {call.args for call in client.rename_location.await_args_list}
        assert moves == {
            ("Garage / Rack 1", "Rack 1"),
            ("Garage / Rack 1 / Shelf 2", "Rack 1 / Shelf 2"),
            ("Shelf 2", "Rack 1 / Shelf 2"),
        }

    async def test_a_rename_of_a_top_level_one_moves_its_bare_name(self, async_client, tree, spoolman_on):
        client = MagicMock()
        client.rename_location = AsyncMock(return_value=0)
        client.get_all_spools = AsyncMock(return_value=[])
        with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
            await async_client.patch(f"{URL}/{tree['office']['id']}", json={"name": "Study"})
        assert [call.args for call in client.rename_location.await_args_list] == [("Office", "Study")]

    async def test_a_spoolman_failure_rolls_the_move_back(self, async_client, tree, spoolman_on):
        client = MagicMock()
        client.rename_location = AsyncMock(side_effect=ConnectionError("refused"))
        client.get_all_spools = AsyncMock(return_value=[])
        with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
            response = await async_client.patch(f"{URL}/{tree['rack']['id']}", json={"parent_id": None})
        assert response.status_code == 502
        assert (await _listed(async_client))["Rack 1"]["parent_id"] == tree["garage"]["id"]

    async def test_a_failure_part_way_undoes_the_renames_already_made(self, async_client, tree, spoolman_on):
        client = MagicMock()
        calls: list[tuple[str, str]] = []

        async def rename(old, new):
            calls.append((old, new))
            if old == "Shelf 2":
                raise ConnectionError("timed out")
            return 0

        client.rename_location = AsyncMock(side_effect=rename)
        client.get_all_spools = AsyncMock(return_value=[])
        with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
            response = await async_client.patch(f"{URL}/{tree['rack']['id']}", json={"name": "Rack A"})
        assert response.status_code == 502
        failed_at = calls.index(("Shelf 2", "Garage / Rack A / Shelf 2"))
        made = calls[:failed_at]
        assert calls[failed_at + 1 :] == [(new, old) for old, new in reversed(made)]
        assert made  # something was taken back
        assert (await _listed(async_client))["Rack 1"]["path"] == "Garage / Rack 1"

    async def test_deleting_one_moves_its_childrens_strings(self, async_client, tree, spoolman_on):
        client = MagicMock()
        client.rename_location = AsyncMock(return_value=0)
        client.get_all_spools = AsyncMock(return_value=[])
        with patch("backend.app.api.routes.inventory._ensure_spoolman_client", AsyncMock(return_value=client)):
            response = await async_client.delete(f"{URL}/{tree['garage']['id']}")
        assert response.status_code == 200, response.text
        moves = {call.args for call in client.rename_location.await_args_list}
        assert ("Garage / Rack 1", "Rack 1") in moves
        assert ("Garage / Rack 1 / Shelf 2", "Rack 1 / Shelf 2") in moves

    async def test_the_spoolman_list_takes_include_children(self, async_client, tree, spoolman_on):
        client = MagicMock()
        client.base_url = "http://localhost:7912"
        client.health_check = AsyncMock(return_value=True)
        client.get_distinct_locations = AsyncMock(return_value=[])

        def spool(spool_id, location):
            return {
                "id": spool_id,
                "filament": {"id": 7, "name": "PLA", "material": "PLA", "color_hex": "FF0000", "weight": 1000},
                "remaining_weight": 750.0,
                "used_weight": 250.0,
                "location": location,
                "registered": "2024-01-01T00:00:00+00:00",
                "archived": False,
                "extra": {},
            }

        client.get_all_spools = AsyncMock(
            return_value=[spool(1, "Garage / Rack 1"), spool(2, "Garage / Rack 1 / Shelf 2"), spool(3, "Office")]
        )
        with (
            patch("backend.app.api.routes.spoolman_inventory.get_spoolman_client", AsyncMock(return_value=client)),
            patch("backend.app.api.routes.spoolman_inventory.init_spoolman_client", AsyncMock(return_value=client)),
        ):
            response = await async_client.get(
                f"/api/v1/spoolman/inventory/spools?location_id={tree['garage']['id']}&include_children=true"
            )
        assert response.status_code == 200, response.text
        assert {s["id"] for s in response.json()} == {1, 2}


class TestTheTreeHelpers:
    """A loop can't be made through the API, but a database edit could make one."""

    @staticmethod
    def _locations():
        from backend.app.models.location import Location

        a = Location(id=1, name="A", name_key="a", parent_id=2)
        b = Location(id=2, name="B", name_key="b", parent_id=1)
        c = Location(id=3, name="C", name_key="c", parent_id=2)
        return [a, b, c]

    async def test_a_loop_ends_the_path(self):
        from backend.app.services.location_service import location_paths

        assert location_paths(self._locations()) == {1: "B / A", 2: "A / B", 3: "A / B / C"}

    async def test_a_loop_ends_the_branch(self):
        from backend.app.services.location_service import descendant_ids

        assert descendant_ids(self._locations(), {1}) == {1, 2, 3}
