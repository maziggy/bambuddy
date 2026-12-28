"""Archive search finds an archive that has a creator (#4132).

The response names the creator, so the search has to load them with the
archives, on the full-text path and on its LIKE fallback alike.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from backend.app.core.db_dialect import is_sqlite
from backend.app.models.archive import PrintArchive
from backend.app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture
async def helmet(db_session):
    creator = User(username="maker4132", password_hash="x", role="user")
    db_session.add(creator)
    await db_session.flush()
    db_session.add(
        PrintArchive(
            filename="helmet.3mf",
            file_path="archives/t/helmet.3mf",
            file_size=1,
            print_name="Helmet",
            created_by_id=creator.id,
        )
    )
    if is_sqlite():
        # The test schema has no full-text table; the app's migration makes it.
        await db_session.execute(
            text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS archive_fts USING fts5(print_name, filename, tags, notes, "
                "designer, filament_type, content='print_archives', content_rowid='id')"
            )
        )
        await db_session.execute(text("INSERT INTO archive_fts(archive_fts) VALUES('rebuild')"))
    await db_session.commit()


async def _search(async_client):
    response = await async_client.get("/api/v1/archives/search", params={"q": "Helmet"})
    assert response.status_code == 200, response.text
    return [(a["print_name"], a["created_by_username"]) for a in response.json()]


async def test_search_finds_an_archive_with_a_creator(async_client, helmet, caplog):
    assert await _search(async_client) == [("Helmet", "maker4132")]
    assert "falling back" not in caplog.text  # the full-text path, not the fallback


async def test_the_like_fallback_finds_it_too(async_client, helmet, monkeypatch):
    execute = AsyncSession.execute

    async def no_full_text(self, statement, *args, **kwargs):
        # Fails before the database sees it, so no dialect aborts the transaction.
        if isinstance(statement, TextClause):
            raise RuntimeError("full-text search unavailable")
        return await execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", no_full_text)
    assert await _search(async_client) == [("Helmet", "maker4132")]
