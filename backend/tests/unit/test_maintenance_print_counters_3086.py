"""The printer's print counter for maintenance sees every print that ran (#3086).

A print without an archive (auto-archive off, or no archive found) has no run
in the print log, but it still ran on the printer. And two ends of one run that
overlap must count it once.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.tests._fixtures.background_tasks import MAIN_TARGET, discarding_spawn_patch


async def _complete_without_archive(subtask_name: str) -> AsyncMock:
    counted = AsyncMock()
    with (
        patch("backend.app.main.async_session") as mock_session_maker,
        patch("backend.app.main.ws_manager") as mock_ws,
        patch("backend.app.main.printer_manager") as mock_pm,
        patch("backend.app.main.mqtt_relay") as mock_relay,
        discarding_spawn_patch(MAIN_TARGET),
        patch("backend.app.main.clear_3mf_cache"),
        patch("backend.app.services.print_log.count_print_without_run", counted),
    ):
        mock_ws.send_print_complete = AsyncMock()
        mock_relay.on_print_complete = AsyncMock()
        mock_pm.get_printer = MagicMock(return_value=MagicMock(name="Test", serial_number="TEST123"))
        mock_pm.get_current_print_user = MagicMock(return_value=None)
        mock_pm.clear_current_print_user = MagicMock()
        mock_pm.set_awaiting_plate_clear = MagicMock()

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock()
        mock_session.execute = AsyncMock(
            return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None), scalars=MagicMock())
        )
        mock_session_maker.return_value = mock_session

        from backend.app.main import on_print_complete

        await on_print_complete(1, {"filename": "", "subtask_name": subtask_name, "status": "failed"})
    return counted


@pytest.mark.asyncio
async def test_a_print_without_an_archive_is_counted():
    counted = await _complete_without_archive("Benchy")

    counted.assert_awaited_once()
    assert counted.await_args.args[1:] == (1, "failed")


@pytest.mark.asyncio
async def test_the_printers_own_calibration_is_not_counted():
    counted = await _complete_without_archive("auto_pa_line_calib_mode")

    counted.assert_not_awaited()


@pytest.mark.asyncio
async def test_count_print_without_run_adds_a_print_and_no_grams(printer_factory, db_session):
    from backend.app.models.printer import Printer
    from backend.app.services.print_log import count_print_without_run

    printer = await printer_factory(name="No Archive")
    await count_print_without_run(db_session, printer.id, "completed")
    await count_print_without_run(db_session, printer.id, "skipped")
    await db_session.commit()

    row = await db_session.get(Printer, printer.id)
    await db_session.refresh(row)
    assert (row.print_count, row.filament_grams_total) == (1, 0.0)


@pytest.mark.asyncio
async def test_two_ends_of_one_run_count_it_once(printer_factory, archive_factory, db_session):
    """The second end still sees the run as printing, as it read it before the
    first committed; the run's row says otherwise, and it does not count again."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from backend.app.models.print_log import RUN_OPEN
    from backend.app.models.printer import Printer
    from backend.app.services import print_log
    from backend.app.utils.local_time import utcnow_naive

    printer = await printer_factory(name="Two Ends")
    started = utcnow_naive() - timedelta(minutes=30)
    archive = await archive_factory(printer.id, with_run=False, started_at=started)
    stale = await print_log.write_log_entry(
        db_session, status=RUN_OPEN, archive_id=archive.id, printer_id=printer.id, started_at=started
    )
    await db_session.commit()

    end = {
        "status": "completed",
        "archive_id": archive.id,
        "printer_id": printer.id,
        "started_at": started,
        "completed_at": utcnow_naive(),
        "filament_used_grams": 80.0,
        "replaces_offline_stop": True,
    }
    other = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with other() as first:
        await print_log.write_log_entry(first, **end)
        await first.commit()

    # This session still holds the run as it read it: printing.
    assert stale.status == RUN_OPEN
    with patch.object(print_log, "run_being_ended", AsyncMock(return_value=stale)):
        await print_log.write_log_entry(db_session, **end)
        await db_session.commit()

    row = await db_session.get(Printer, printer.id)
    await db_session.refresh(row)
    assert (row.print_count, row.filament_grams_total) == (1, 80.0)
