"""Startup cleanup for #3799: decimal scale weights stored as REAL.

update-spool-weight wrote the raw reading into ``spool.last_scale_weight``.
SQLite keeps 577.4 in that INTEGER column as a REAL, and the int response
field then failed every inventory list with a 500 until the row was fixed.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import load_all_models, run_migrations


@pytest.fixture(autouse=True)
def force_sqlite_dialect(monkeypatch):
    """settings.database_url may point at Postgres in dev configs; the test engine
    is SQLite, so force the dialect both places run_migrations reads it from."""
    from backend.app.core import database as database_module, db_dialect

    monkeypatch.setattr(db_dialect, "is_sqlite", lambda: True)
    monkeypatch.setattr(db_dialect, "is_postgres", lambda: False)
    monkeypatch.setattr(database_module, "is_sqlite", lambda: True)


@pytest.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        metadata = load_all_models()
        await conn.run_sync(metadata.create_all)
        spools = metadata.tables["spool"]
        for spool_id, weight in ((1, 577.4), (2, 576.5), (3, 750), (4, None)):
            await conn.execute(spools.insert().values(id=spool_id, material="PLA", last_scale_weight=weight))
    yield engine
    await engine.dispose()


async def _stored(conn) -> dict[int, tuple]:
    rows = await conn.execute(text("SELECT id, last_scale_weight, typeof(last_scale_weight) FROM spool ORDER BY id"))
    return {row[0]: (row[1], row[2]) for row in rows}


async def test_the_fixture_holds_reals(engine):
    """Sanity check so the assertions below can't pass by accident."""
    async with engine.begin() as conn:
        stored = await _stored(conn)
    assert stored[1] == (577.4, "real")
    assert stored[2] == (576.5, "real")


async def test_decimal_weights_are_rounded_to_whole_grams(engine):
    async with engine.begin() as conn:
        await run_migrations(conn)
    async with engine.begin() as conn:
        stored = await _stored(conn)
    assert stored == {
        1: (577, "integer"),
        2: (577, "integer"),  # half up, as the route rounds
        3: (750, "integer"),
        4: (None, "null"),
    }
