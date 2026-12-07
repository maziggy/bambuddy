"""Caching an Orca base profile survives a concurrent lookup of the same name (#3769).

The spool dialog's preset lookup runs ``fetch_and_cache_base_profile`` on every
preset pick, so on a cold cache (a fresh install, or after the 7-day expiry) two
lookups of one name can race. The cache name is unique: the lookup that loses
must leave the session usable, not break the request that shares it.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.orca_base_cache import OrcaBaseProfile
from backend.app.models.settings import Settings
from backend.app.services.orca_profiles import fetch_and_cache_base_profile

PROFILE = {"name": "Bambu PLA Basic @base", "nozzle_temperature_range_low": ["190"]}


def _github(profile: dict):
    """An httpx client that answers every request with ``profile``."""
    response = MagicMock(status_code=200)
    response.json.return_value = profile
    client = MagicMock()
    client.get = MagicMock(side_effect=lambda url: _awaited(response))
    client.__aenter__ = MagicMock(side_effect=lambda: _awaited(client))
    client.__aexit__ = MagicMock(side_effect=lambda *a: _awaited(None))
    return client


async def _awaited(value):
    return value


async def test_a_cold_name_is_fetched_and_cached(db_session: AsyncSession):
    with patch("backend.app.services.orca_profiles.httpx.AsyncClient", return_value=_github(PROFILE)):
        data = await fetch_and_cache_base_profile("Bambu PLA Basic @base", "filament", db_session)
    await db_session.commit()

    assert data == PROFILE
    count = await db_session.scalar(select(func.count()).select_from(OrcaBaseProfile))
    assert count == 1


async def test_a_lookup_that_loses_the_race_leaves_the_session_usable(db_session: AsyncSession):
    """The other lookup cached the name first, after this one found the cache empty."""
    db_session.add(OrcaBaseProfile(name="Bambu PLA Basic @base", profile_type="filament", setting="{}"))
    await db_session.commit()

    real_execute = db_session.execute

    async def blind_to_the_cache(statement, *args, **kwargs):
        if "orca_base_profiles" in str(statement):
            miss = MagicMock()
            miss.scalar_one_or_none.return_value = None
            return miss
        return await real_execute(statement, *args, **kwargs)

    with (
        patch.object(db_session, "execute", new=blind_to_the_cache),
        patch("backend.app.services.orca_profiles.httpx.AsyncClient", return_value=_github(PROFILE)),
    ):
        data = await fetch_and_cache_base_profile("Bambu PLA Basic @base", "filament", db_session)

    # The profile still comes back, and the session still reads and commits.
    assert data == PROFILE
    db_session.add(Settings(key="after_the_race", value="ok"))
    await db_session.commit()
    count = await db_session.scalar(select(func.count()).select_from(OrcaBaseProfile))
    assert count == 1
