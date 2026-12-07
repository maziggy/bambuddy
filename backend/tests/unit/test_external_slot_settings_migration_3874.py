"""An existing SQLite database gets the external_slot_settings table at startup (#3874).

init_db runs create_all before run_migrations; create_all adds a table that is
missing and leaves the others alone. This builds a database as an install from
before #3874 has it and runs the same two steps.
"""

from __future__ import annotations

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import load_all_models, run_migrations


@pytest.fixture(autouse=True)
def force_sqlite_dialect(monkeypatch):
    from backend.app.core import database as database_module, db_dialect

    monkeypatch.setattr(db_dialect, "is_sqlite", lambda: True)
    monkeypatch.setattr(db_dialect, "is_postgres", lambda: False)
    monkeypatch.setattr(database_module, "is_sqlite", lambda: True)


async def test_table_is_added_to_an_existing_database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/old.db")
    try:
        metadata = load_all_models()
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.execute(text("DROP TABLE external_slot_settings"))
            await conn.execute(
                metadata.tables["printers"]
                .insert()
                .values(name="A1", serial_number="S1", ip_address="1", access_code="c")
            )

        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await run_migrations(conn)

        async with engine.begin() as conn:
            columns = await conn.run_sync(
                lambda sync: {c["name"] for c in inspect(sync).get_columns("external_slot_settings")}
            )
            unique = await conn.run_sync(
                lambda sync: [u["column_names"] for u in inspect(sync).get_unique_constraints("external_slot_settings")]
            )
            await conn.execute(
                text("INSERT INTO external_slot_settings (printer_id, tray_id, name, link) VALUES (1, 255, 'F', NULL)")
            )
            printers = (await conn.execute(text("SELECT count(*) FROM printers"))).scalar()
        assert {"printer_id", "tray_id", "name", "link"} <= columns
        assert ["printer_id", "tray_id"] in unique
        assert printers == 1  # existing data untouched
    finally:
        await engine.dispose()
