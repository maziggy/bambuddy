"""An Orca Cloud profile is resolved for callers without a sign-in (#4167).

With login on, each user links Orca Cloud on their own. An RFID auto-assign or
a replay acts for nobody, so the lookup took the shared Orca Cloud sign-in,
which is empty there: "401: Orca Cloud is not connected", and the slot kept the
tag's factory filament. As for a Bambu Cloud preset (#3514), the profile is now
looked up with the connection of whoever resolved it last, and the id it
resolved to is used when no lookup is possible.
"""

from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.slicer_preset_resolution import SlicerPresetResolution
from backend.app.services.slicer_filament_resolver import (
    OrcaFilamentLookup,
    remember_preset,
    resolve_slicer_filament,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

ORCA = "3f2b6c1e-8a4d-4f0e-9b7a-1c2d3e4f5a6b"
FOUND = OrcaFilamentLookup("Pd13bf36", "My PETG @Bambu Lab P2S 0.4 nozzle", "PETG", source="own")


def _only_for(user_id: int | None):
    """lookup_orca_filament_id stand-in: only that user's connection finds the profile."""
    seen: list = []

    async def lookup(_db, user, _profile_id):
        seen.append(user.id if user is not None else None)
        if (user.id if user is not None else None) == user_id:
            return FOUND
        return OrcaFilamentLookup(reason="lookup_failed")

    return lookup, seen


async def _resolve(db: AsyncSession, lookup, current_user=None) -> tuple:
    with patch("backend.app.services.slicer_filament_resolver.lookup_orca_filament_id", lookup):
        return await resolve_slicer_filament(
            db=db, current_user=current_user, slicer_filament=ORCA, slicer_filament_name=None, material="PETG"
        )


@pytest.fixture
async def auth_on(db_session: AsyncSession):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="auth_enabled", value="true"))
    await db_session.commit()


async def _user(db: AsyncSession, name: str, role: str = "admin"):
    from backend.app.models.user import User

    user = User(username=name, password_hash="x", role=role, is_active=True)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def test_with_login_on_the_owners_connection_looks_it_up(db_session: AsyncSession, auth_on):
    owner = await _user(db_session, "orcaowner")
    await remember_preset(db_session, ORCA, user_id=owner.id)
    await db_session.commit()
    lookup, seen = _only_for(owner.id)

    tray_info_idx, _setting_id, sub_brand, filament_type = await _resolve(db_session, lookup)

    assert seen == [owner.id]
    assert (tray_info_idx, sub_brand, filament_type) == ("Pd13bf36", "My PETG", "PETG")


async def test_a_signed_in_lookup_records_its_owner_and_answer(db_session: AsyncSession, auth_on):
    owner = await _user(db_session, "orcaowner")
    lookup, _seen = _only_for(owner.id)

    await _resolve(db_session, lookup, current_user=owner)
    await db_session.commit()

    row = await db_session.get(SlicerPresetResolution, ORCA)
    assert (row.user_id, row.tray_info_idx, row.sub_brand, row.filament_type) == (
        owner.id,
        "Pd13bf36",
        "My PETG",
        "PETG",
    )


async def test_without_a_lookup_the_earlier_answer_is_used(db_session: AsyncSession, auth_on):
    owner = await _user(db_session, "orcaowner")
    await _resolve(db_session, _only_for(owner.id)[0], current_user=owner)
    await db_session.commit()

    # The owner's connection no longer works (unlinked, Orca Cloud down).
    tray_info_idx, _setting_id, sub_brand, filament_type = await _resolve(db_session, _only_for(-1)[0])

    assert (tray_info_idx, sub_brand, filament_type) == ("Pd13bf36", "My PETG", "PETG")


async def test_an_owner_without_orca_cloud_permission_is_not_used(db_session: AsyncSession, auth_on):
    """The real lookup refuses a user without orca_cloud:auth; the earlier answer stands in."""
    viewer = await _user(db_session, "orcaviewer", role="user")
    await remember_preset(db_session, ORCA, user_id=viewer.id, tray_info_idx="Pd13bf36")
    await db_session.commit()

    with patch("backend.app.api.routes.orca_cloud._build_authenticated_service") as build:
        tray_info_idx, *_ = await resolve_slicer_filament(
            db=db_session, current_user=None, slicer_filament=ORCA, slicer_filament_name=None, material="PETG"
        )

    build.assert_not_called()
    assert tray_info_idx == "Pd13bf36"


async def test_without_any_earlier_lookup_nothing_is_made_up(db_session: AsyncSession, auth_on):
    tray_info_idx, *_ = await _resolve(db_session, _only_for(-1)[0])

    assert tray_info_idx == ""


async def test_with_login_off_the_shared_sign_in_is_used(db_session: AsyncSession):
    """An owner kept from when login was on doesn't replace the shared sign-in."""
    owner = await _user(db_session, "orcaowner")
    await remember_preset(db_session, ORCA, user_id=owner.id)
    await db_session.commit()
    lookup, seen = _only_for(None)

    tray_info_idx, *_ = await _resolve(db_session, lookup)
    await db_session.commit()

    assert seen == [None]
    assert tray_info_idx == "Pd13bf36"
    # A lookup for nobody keeps the owner it had.
    row = await db_session.get(SlicerPresetResolution, ORCA, populate_existing=True)
    assert (row.user_id, row.tray_info_idx) == (owner.id, "Pd13bf36")


async def test_an_owner_that_cannot_be_read_leaves_the_shared_sign_in(db_session: AsyncSession, auth_on):
    lookup, seen = _only_for(None)

    with patch(
        "backend.app.services.slicer_filament_resolver._preset_owner", side_effect=RuntimeError("database gone")
    ):
        tray_info_idx, *_ = await _resolve(db_session, lookup)

    assert seen == [None]
    assert tray_info_idx == "Pd13bf36"
