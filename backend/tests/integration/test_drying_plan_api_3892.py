"""GET /printers/{id}/ams/{ams_id}/drying-plan: the plan auto-drying starts from, for the popover (#3892)."""

import json
from unittest.mock import MagicMock, patch

import pytest
from httpx import AsyncClient

from backend.app.models.settings import Settings

AMS3H = {
    "id": 32,
    "module_type": "n10a",
    "dry_zone_slots": [5, 7],
    "tray": [
        {"id": "0", "tray_type": "TPU", "tray_info_idx": "GFU06"},
        *({"id": str(slot), "tray_type": ""} for slot in range(1, 5)),
        {"id": "5", "tray_type": "PETG", "tray_info_idx": "GFG00"},
        {"id": "6", "tray_type": ""},
        {"id": "7", "tray_type": "PLA", "tray_info_idx": "GFA00"},
        {"id": "8", "tray_type": ""},
    ],
}
AMS2PRO = {"id": 0, "module_type": "n3f", "tray": [{"id": "0", "tray_type": "PA6-CF"}]}
AMS1 = {"id": 1, "module_type": "ams", "tray": []}


@pytest.fixture
def live_state():
    state = MagicMock()
    state.raw_data = {"ams": [AMS3H, AMS2PRO, AMS1]}
    with (
        patch("backend.app.services.printer_manager.printer_manager.get_status", new=MagicMock(return_value=state)),
        patch(
            "backend.app.services.printer_manager.printer_manager.is_print_active", new=MagicMock(return_value=False)
        ) as active,
    ):
        yield active


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_ams_3h_plan_names_its_dryer_slots_and_limiting_spool(
    async_client: AsyncClient, printer_factory, live_state
):
    printer = await printer_factory(model="H3C")

    response = await async_client.get(f"/api/v1/printers/{printer.id}/ams/32/drying-plan")

    assert response.status_code == 200
    plan = response.json()
    assert {k: plan[k] for k in ("dryer", "printing", "dryer_slots", "temp", "hours", "filament")} == {
        "dryer": "n10a",
        "printing": False,
        "dryer_slots": [5, 7],
        "temp": 55,
        "hours": 12,
        "filament": "PLA",
    }
    assert plan["limiting_slots"] == [7]
    assert (plan["inlet_safe_temp"], plan["pull_out_slots"]) == (55, [])
    assert [(t["slot"], t["name"], t["source"], t["temp"], t["limiting"]) for t in plan["trays"]] == [
        (5, "Bambu PETG Basic", "studio", 65, False),
        (7, "Bambu PLA Basic", "studio", 55, True),
    ]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_printing_follows_the_printer_unless_asked(async_client: AsyncClient, printer_factory, live_state):
    printer = await printer_factory(model="H3C")
    live_state.return_value = True

    following = (await async_client.get(f"/api/v1/printers/{printer.id}/ams/0/drying-plan")).json()
    asked = (await async_client.get(f"/api/v1/printers/{printer.id}/ams/0/drying-plan?printing=false")).json()

    # PA6-CF has no filament_id: the material table's PA row, capped mid-print.
    assert (following["printing"], following["temp"]) == (True, 60)
    assert (asked["printing"], asked["temp"], asked["filament"]) == (False, 65, "PA")
    assert asked["dryer_slots"] is None
    assert asked["trays"][0]["source"] == "material"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_users_material_table_is_read(async_client: AsyncClient, printer_factory, live_state, db_session):
    printer = await printer_factory(model="H3C")
    table = {"PA": {"n3f": 60, "n3s": 80, "n3f_hours": 10, "n3s_hours": 10}}
    db_session.add(Settings(key="drying_presets", value=json.dumps(table)))
    await db_session.commit()

    plan = (await async_client.get(f"/api/v1/printers/{printer.id}/ams/0/drying-plan?printing=false")).json()

    assert (plan["temp"], plan["hours"]) == (60, 10)


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(("ams_id", "status"), [(1, 400), (5, 404)])
async def test_a_unit_that_cannot_dry_or_does_not_exist(
    async_client: AsyncClient, printer_factory, live_state, ams_id, status
):
    printer = await printer_factory(model="H3C")
    response = await async_client.get(f"/api/v1/printers/{printer.id}/ams/{ams_id}/drying-plan")
    assert response.status_code == status


@pytest.mark.asyncio
@pytest.mark.integration
async def test_an_unknown_printer(async_client: AsyncClient, live_state):
    response = await async_client.get("/api/v1/printers/9999/ams/32/drying-plan")
    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_user_without_printers_read_is_refused(async_client: AsyncClient, printer_factory, live_state):
    printer = await printer_factory(model="H3C")
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "dryadmin", "admin_password": "AdminPass1!"},
    )
    login = await async_client.post("/api/v1/auth/login", json={"username": "dryadmin", "password": "AdminPass1!"})
    admin = {"Authorization": f"Bearer {login.json()['access_token']}"}

    async def user(name: str, permissions: list[str]) -> dict:
        group = await async_client.post(
            "/api/v1/groups/", headers=admin, json={"name": f"{name}-group", "permissions": permissions}
        )
        assert group.status_code in (200, 201), group.text
        created = await async_client.post(
            "/api/v1/users/",
            headers=admin,
            json={"username": name, "password": "Testpass1!", "group_ids": [group.json()["id"]]},
        )
        assert created.status_code in (200, 201), created.text
        token = await async_client.post("/api/v1/auth/login", json={"username": name, "password": "Testpass1!"})
        return {"Authorization": f"Bearer {token.json()['access_token']}"}

    url = f"/api/v1/printers/{printer.id}/ams/32/drying-plan"
    without = await user("nodryread", ["queue:read_own"])
    reader = await user("dryreader", ["printers:read"])

    assert (await async_client.get(url, headers=without)).status_code == 403
    assert (await async_client.get(url, headers=reader)).status_code == 200
    assert (await async_client.get(url)).status_code == 401
