"""A cloud preset's lookup is remembered for callers without a sign-in (#3514).

With login on, each user signs in to Bambu Cloud separately. A tag read, a
SpoolBuddy replay or an API key without an owner acts for nobody, so a user's
own preset ("PFUS…") could not be looked up there: the slot got nothing or
Generic PLA. A lookup made with anyone's sign-in is now recorded and read back.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.slicer_preset_resolution import SlicerPresetResolution
from backend.app.services.slicer_filament_resolver import resolve_slicer_filament

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

PFUS = "PFUSb326759a8ec7a5"


def _cloud(filament_id: str, name: str = "Bambu PLA Matte @BBL H2C 0.4 nozzle (Custom)"):
    cloud = MagicMock()
    cloud.is_authenticated = True
    cloud.get_setting_detail = AsyncMock(
        return_value={"filament_id": filament_id, "name": name, "setting": {"filament_type": ["PLA"]}}
    )
    cloud.close = AsyncMock()
    return AsyncMock(return_value=cloud)


async def _resolve(db: AsyncSession, build) -> tuple:
    with patch("backend.app.api.routes.cloud.build_authenticated_cloud", build):
        return await resolve_slicer_filament(
            db=db, current_user=None, slicer_filament=PFUS, slicer_filament_name=None, material="PLA"
        )


async def test_a_lookup_with_a_sign_in_is_recorded(db_session: AsyncSession):
    tray_info_idx, setting_id, sub_brand, filament_type = await _resolve(db_session, _cloud("P4d64437"))
    await db_session.commit()

    assert (tray_info_idx, setting_id) == ("P4d64437", PFUS)
    row = await db_session.get(SlicerPresetResolution, PFUS)
    assert (row.tray_info_idx, row.sub_brand, row.filament_type) == ("P4d64437", sub_brand, filament_type)


async def test_without_a_sign_in_the_earlier_lookup_is_used(db_session: AsyncSession):
    await _resolve(db_session, _cloud("P4d64437"))
    await db_session.commit()

    tray_info_idx, setting_id, sub_brand, filament_type = await _resolve(db_session, AsyncMock(return_value=None))

    assert (tray_info_idx, setting_id) == ("P4d64437", PFUS)
    assert sub_brand == "Bambu PLA Matte"
    assert filament_type == "PLA"


async def test_without_any_earlier_lookup_nothing_is_made_up(db_session: AsyncSession):
    tray_info_idx, setting_id, _sub, _type = await _resolve(db_session, AsyncMock(return_value=None))

    assert (tray_info_idx, setting_id) == ("", PFUS)


async def test_a_live_lookup_wins_and_updates_the_record(db_session: AsyncSession):
    await _resolve(db_session, _cloud("P4d64437"))
    await db_session.commit()

    tray_info_idx, *_ = await _resolve(db_session, _cloud("P1111111"))
    await db_session.commit()

    assert tray_info_idx == "P1111111"
    row = await db_session.get(SlicerPresetResolution, PFUS, populate_existing=True)
    assert row.tray_info_idx == "P1111111"


async def test_an_official_preset_is_not_recorded(db_session: AsyncSession):
    with patch("backend.app.api.routes.cloud.build_authenticated_cloud", _cloud("GFA01")):
        await resolve_slicer_filament(
            db=db_session, current_user=None, slicer_filament="GFSA01", slicer_filament_name=None, material="PLA"
        )
    await db_session.commit()

    assert await db_session.get(SlicerPresetResolution, "GFSA01") is None


@pytest.fixture
async def auth_on(db_session: AsyncSession):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="auth_enabled", value="true"))
    await db_session.commit()


@pytest.fixture
async def owner(db_session: AsyncSession):
    from backend.app.models.user import User

    user = User(username="presetowner", password_hash="x", role="admin", is_active=True, cloud_token="tok")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


def _only_for(user_id: int, filament_id: str):
    """build_authenticated_cloud stand-in: only that user's sign-in finds the preset."""
    seen: list = []
    cloud = _cloud(filament_id).return_value

    async def build(_db, user):
        seen.append(user.id if user is not None else None)
        return cloud if user is not None and user.id == user_id else None

    return build, seen


async def test_with_login_on_the_owners_sign_in_looks_it_up(db_session: AsyncSession, auth_on, owner):
    from backend.app.services.slicer_filament_resolver import remember_preset

    await remember_preset(db_session, PFUS, user_id=owner.id)
    await db_session.commit()
    build, seen = _only_for(owner.id, "P4d64437")

    tray_info_idx, setting_id, *_ = await _resolve(db_session, build)

    assert seen == [owner.id]
    assert (tray_info_idx, setting_id) == ("P4d64437", PFUS)


async def test_the_last_answer_is_used_when_the_owners_sign_in_fails(db_session: AsyncSession, auth_on, owner):
    from backend.app.services.slicer_filament_resolver import remember_preset

    await remember_preset(db_session, PFUS, user_id=owner.id, tray_info_idx="P4d64437")
    await db_session.commit()

    tray_info_idx, *_ = await _resolve(db_session, AsyncMock(return_value=None))

    assert tray_info_idx == "P4d64437"


async def test_a_lookup_for_nobody_keeps_the_owner(db_session: AsyncSession, owner):
    from backend.app.services.slicer_filament_resolver import remember_preset

    await remember_preset(db_session, PFUS, user_id=owner.id)
    await db_session.commit()

    await _resolve(db_session, _cloud("P4d64437"))  # login off: the shared sign-in
    await db_session.commit()

    row = await db_session.get(SlicerPresetResolution, PFUS, populate_existing=True)
    assert (row.user_id, row.tray_info_idx) == (owner.id, "P4d64437")


async def test_the_preset_list_records_whose_each_preset_is(async_client, db_session: AsyncSession):
    cloud = MagicMock()
    cloud.is_authenticated = True
    cloud.close = AsyncMock()
    cloud.get_slicer_settings = AsyncMock(
        return_value={
            "filament": {
                "private": [
                    {
                        "setting_id": PFUS,
                        "name": "Bambu PLA Matte @BBL H2C 0.4 nozzle (Custom)",
                        "filament_id": "P4d64437",
                    }
                ],
                "public": [{"setting_id": "GFSA01", "name": "Bambu PLA Matte @BBL H2C", "filament_id": "GFA01"}],
            }
        }
    )
    with patch("backend.app.api.routes.cloud.build_authenticated_cloud", AsyncMock(return_value=cloud)):
        response = await async_client.get("/api/v1/cloud/settings")

    assert response.status_code == 200, response.text
    row = await db_session.get(SlicerPresetResolution, PFUS, populate_existing=True)
    assert (row.tray_info_idx, row.sub_brand) == ("P4d64437", "Bambu PLA Matte")
    assert await db_session.get(SlicerPresetResolution, "GFSA01") is None


async def test_with_login_off_the_shared_sign_in_is_used(db_session: AsyncSession, owner):
    """An owner kept from when login was on doesn't replace the shared sign-in."""
    from backend.app.services.slicer_filament_resolver import remember_preset

    await remember_preset(db_session, PFUS, user_id=owner.id)
    await db_session.commit()
    seen: list = []
    cloud = _cloud("P4d64437").return_value

    async def shared_only(_db, user):
        seen.append(user.id if user is not None else None)
        return cloud if user is None else None

    tray_info_idx, *_ = await _resolve(db_session, shared_only)

    assert seen == [None]
    assert tray_info_idx == "P4d64437"


async def test_a_sign_in_that_fails_falls_back_to_the_last_answer(db_session: AsyncSession):
    """A stored token Bambu rejects (expired), an outage or another account's
    token: the lookup errors out, and the last answer is still used."""
    from backend.app.services.slicer_filament_resolver import remember_preset

    await remember_preset(db_session, PFUS, tray_info_idx="P4d64437")
    await db_session.commit()
    cloud = MagicMock()
    cloud.is_authenticated = True
    cloud.get_setting_detail = AsyncMock(side_effect=RuntimeError("session expired"))
    cloud.close = AsyncMock()

    tray_info_idx, setting_id, *_ = await _resolve(db_session, AsyncMock(return_value=cloud))

    assert (tray_info_idx, setting_id) == ("P4d64437", PFUS)
