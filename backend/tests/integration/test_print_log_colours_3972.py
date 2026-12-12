"""A run keeps its archive's colour list, however many colours (#3972).

PostgreSQL enforces VARCHAR lengths, SQLite does not: at 50 characters a
print with seven colours lost its Print Log run there. These run on both
databases (the gate's pg-suite runs them on PostgreSQL).
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text

from backend.app.core.database import _widen_postgres_columns
from backend.app.models.archive import PrintArchive
from backend.app.models.print_log import PrintLogEntry
from backend.app.services.print_log import open_run, write_log_entry

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

START = datetime(2026, 12, 11, 16, 0)
# 25 colours, the most the archive's 200 characters hold: 199 characters.
COLOURS = ",".join(f"#{i:02X}{i:02X}{i:02X}" for i in range(25))


@pytest.fixture
async def archive(db_session, printer_factory):
    printer = await printer_factory(name="H3C")
    row = PrintArchive(
        printer_id=printer.id,
        filename="many.3mf",
        file_path="many.3mf",
        file_size=1,
        status="printing",
        started_at=START,
        filament_type="PLA",
        filament_color=COLOURS,
    )
    db_session.add(row)
    await db_session.commit()
    return row


async def test_the_colour_list_fits_the_archive_column():
    assert len(COLOURS) == 199
    assert PrintLogEntry.__table__.c.filament_color.type.length == PrintArchive.__table__.c.filament_color.type.length


async def test_a_finished_run_with_many_colours_is_written(db_session, archive):
    await write_log_entry(
        db_session,
        status="completed",
        archive_id=archive.id,
        printer_id=archive.printer_id,
        started_at=START,
        completed_at=START + timedelta(hours=1),
        filament_color=archive.filament_color,
    )
    await db_session.commit()

    assert (await db_session.scalar(select(PrintLogEntry.filament_color))) == COLOURS


async def test_a_started_run_with_many_colours_is_written(db_session, archive):
    assert await open_run(db_session, archive, printer_id=archive.printer_id) is not None
    await db_session.commit()

    # An open run is left out of ordinary reads unless asked for.
    stored = await db_session.scalar(select(PrintLogEntry.filament_color).execution_options(include_open_runs=True))
    assert stored == COLOURS


async def test_an_upgraded_postgres_column_is_widened(db_session):
    if db_session.bind.dialect.name != "postgresql":
        pytest.skip("SQLite does not enforce VARCHAR lengths")
    conn = await db_session.connection()
    await conn.execute(text("ALTER TABLE print_log_entries ALTER COLUMN filament_color TYPE VARCHAR(50)"))

    await _widen_postgres_columns(conn)

    width = await conn.scalar(
        text(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_name = 'print_log_entries' AND column_name = 'filament_color'"
        )
    )
    assert width == 200
