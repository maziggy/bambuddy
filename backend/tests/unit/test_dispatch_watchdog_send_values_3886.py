"""The dispatch reads the start watchdog's send-time values before the send (#3886).

A printer can answer the print command with FAILED before the watchdog task
runs, and that answer sets the MQTT client's ``_completion_triggered``. The
dispatch therefore reads the flag, and the send time, just before
``start_print`` and hands both to the watchdog.
"""

import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit.test_library_dispatch_reuses_archive import _clean_print_state, case  # noqa: F401


async def _dispatch(case, client, start_print):
    """Dispatch a queue item; return the arguments the watchdog was spawned with."""
    scheduler = PrintScheduler()
    watchdog_args = []

    def spawn(coro, **_):
        if coro.cr_code.co_name == "_watchdog_print_start":
            watchdog_args.append(dict(coro.cr_frame.f_locals))
        coro.close()
        return MagicMock()

    status = MagicMock(state="FINISH", subtask_id="OLD_SUBTASK", gcode_file="/old.3mf", hms_errors=[])
    patches = [
        patch("backend.app.services.archive.ArchiveService.archive_print", new=AsyncMock()),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)),
        patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
        patch("backend.app.services.print_scheduler.printer_manager.start_print", MagicMock(side_effect=start_print)),
        patch("backend.app.services.print_scheduler.printer_manager.set_awaiting_plate_clear", MagicMock()),
        patch(
            "backend.app.services.print_scheduler.get_ftp_retry_settings", AsyncMock(return_value=(False, 0, 0, 1.0))
        ),
        patch("backend.app.services.print_scheduler.delete_file_async", AsyncMock(return_value=True)),
        patch("backend.app.services.print_scheduler.upload_file_async", AsyncMock(return_value=True)),
        patch("backend.app.services.print_scheduler.cache_3mf_download", MagicMock()),
        patch("backend.app.services.print_scheduler.spawn_background_task", side_effect=spawn),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_started", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_failed", AsyncMock()),
        patch("backend.app.services.mqtt_relay.mqtt_relay.on_queue_job_started", AsyncMock()),
        patch.object(scheduler, "_propagate_owner_to_printer_manager", AsyncMock()),
        patch.object(scheduler, "_power_off_if_needed", AsyncMock()),
    ]
    await case.archive()  # the file's archive, which the dispatch reuses
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        async with case.session_maker() as db:
            item = await db.get(PrintQueueItem, await case.item())
            await scheduler._start_print(db, item)
    assert len(watchdog_args) == 1, "the dispatch spawns one start watchdog"
    return watchdog_args[0]


@pytest.mark.asyncio
async def test_a_failed_in_answer_does_not_change_the_completion_flag_the_watchdog_gets(case):
    """After a restart the flag is False, so completion closes a PREPARE -> FAILED.
    A FAILED in answer to the send sets it True; the watchdog must still get
    the value from before the send."""
    client = MagicMock(_completion_triggered=False)
    sent = {}

    def start_print(*_args, **_kwargs):
        sent["at"] = time.monotonic()
        client._completion_triggered = True  # the printer's FAILED in answer
        return True

    args = await _dispatch(case, client, start_print)

    assert args["completion_pending"] is True
    assert args["sent_at"] is not None and args["sent_at"] <= sent["at"], "read before the send"


@pytest.mark.asyncio
async def test_after_a_finished_print_completion_is_not_pending(case):
    client = MagicMock(_completion_triggered=True)

    args = await _dispatch(case, client, lambda *_a, **_k: True)

    assert args["completion_pending"] is False
