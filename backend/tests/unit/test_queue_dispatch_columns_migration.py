from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import _safe_execute
from backend.app.core.print_run_migrations import migrate_queue_dispatch_columns


async def test_legacy_queue_items_keep_unknown_approval_history():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE print_queue (id INTEGER PRIMARY KEY, manual_start BOOLEAN)"))
            await conn.execute(text("INSERT INTO print_queue (id, manual_start) VALUES (1, 0), (2, 1)"))
            for _ in range(2):
                await migrate_queue_dispatch_columns(conn, _safe_execute)
            rows = await conn.execute(
                text("SELECT manual_start, manual_start_approved, dispatching_at, label FROM print_queue ORDER BY id")
            )
            assert rows.all() == [(0, None, None, None), (1, None, None, None)]
    finally:
        await engine.dispose()
