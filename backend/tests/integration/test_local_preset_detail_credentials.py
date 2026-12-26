"""A local preset's detail and its printer connection credentials.

The detail of a local preset is for those who may change presets, and the
connection credentials it can hold are shown as the placeholder. Saving a
preset read that way keeps the stored credentials.
"""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.local_preset import LocalPreset
from backend.app.services.secret_fields import SECRET_PLACEHOLDER

CONNECTION = {
    "printhost_apikey": "12345678",
    "printhost_password": "printer-password",
    "printhost_user": "bambu",
    "print_host": "http://bambu:url-password@192.0.2.10",
}


@pytest.fixture
async def tokens(db_session):
    from backend.app.core.auth import create_access_token, get_password_hash
    from backend.app.models.group import Group
    from backend.app.models.settings import Settings
    from backend.app.models.user import User

    db_session.add(Settings(key="auth_enabled", value="true"))
    await db_session.commit()

    tokens = {}
    for group_name in ("Administrators", "Viewers"):
        group = (await db_session.execute(select(Group).where(Group.name == group_name))).scalar_one()
        user = User(
            username=f"preset_{group_name.lower()}", password_hash=get_password_hash("password"), is_active=True
        )
        user.groups.append(group)
        db_session.add(user)
        await db_session.commit()
        tokens[group_name] = {"Authorization": f"Bearer {create_access_token(data={'sub': user.username})}"}
    return tokens


@pytest.fixture
async def preset(db_session):
    row = LocalPreset(
        name="Lab printer",
        preset_type="printer",
        source="manual",
        setting=json.dumps({"name": "Lab printer", "nozzle_diameter": ["0.4"], **CONNECTION}),
    )
    db_session.add(row)
    await db_session.commit()
    return row


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_reader_can_list_but_not_open_a_preset(async_client: AsyncClient, tokens, preset):
    viewer = tokens["Viewers"]

    listed = await async_client.get("/api/v1/local-presets/", headers=viewer)
    assert listed.status_code == 200
    assert [p["id"] for p in listed.json()["printer"]] == [preset.id]
    assert "setting" not in listed.json()["printer"][0]

    detail = await async_client.get(f"/api/v1/local-presets/{preset.id}", headers=viewer)
    assert detail.status_code == 403


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_detail_shows_credentials_as_the_placeholder(async_client: AsyncClient, tokens, preset):
    detail = await async_client.get(f"/api/v1/local-presets/{preset.id}", headers=tokens["Administrators"])

    assert detail.status_code == 200
    setting = detail.json()["setting"]
    assert setting["printhost_apikey"] == SECRET_PLACEHOLDER
    assert setting["printhost_password"] == SECRET_PLACEHOLDER
    assert setting["printhost_user"] == SECRET_PLACEHOLDER
    assert "url-password" not in setting["print_host"]
    assert setting["nozzle_diameter"] == ["0.4"]
    assert "12345678" not in detail.text and "printer-password" not in detail.text


@pytest.mark.asyncio
@pytest.mark.integration
async def test_saving_what_was_read_keeps_the_credentials(async_client: AsyncClient, tokens, preset, db_session):
    admin = tokens["Administrators"]
    setting = (await async_client.get(f"/api/v1/local-presets/{preset.id}", headers=admin)).json()["setting"]
    setting["nozzle_diameter"] = ["0.6"]

    saved = await async_client.put(f"/api/v1/local-presets/{preset.id}", json={"setting": setting}, headers=admin)

    assert saved.status_code == 200, saved.text
    await db_session.refresh(preset)
    stored = json.loads(preset.setting)
    assert stored["nozzle_diameter"] == ["0.6"]
    for key, value in CONNECTION.items():
        assert stored[key] == value, key


@pytest.mark.asyncio
@pytest.mark.integration
async def test_new_credentials_are_saved(async_client: AsyncClient, tokens, preset, db_session):
    admin = tokens["Administrators"]
    setting = (await async_client.get(f"/api/v1/local-presets/{preset.id}", headers=admin)).json()["setting"]
    setting["printhost_apikey"] = "87654321"

    saved = await async_client.put(f"/api/v1/local-presets/{preset.id}", json={"setting": setting}, headers=admin)

    assert saved.status_code == 200, saved.text
    await db_session.refresh(preset)
    stored = json.loads(preset.setting)
    assert stored["printhost_apikey"] == "87654321"
    assert stored["printhost_password"] == "printer-password"
