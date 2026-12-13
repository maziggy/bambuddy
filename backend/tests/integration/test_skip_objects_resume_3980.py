"""A print resumed on its subtask_id is the same print: reloading its objects
keeps what the printer reports skipped (#3980). A resume by name may be a new
print of the same file (Bambuddy's own reprint, #1807), so it starts empty."""

from unittest.mock import patch

import pytest

from backend.tests.integration.test_pause_load_paths_2984 import _start_from_cache
from backend.tests.integration.test_print_start_name_match_ap2 import (  # noqa: F401
    _clear_print_state,
    _stuck_archive,
)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resumed_on_its_subtask_id_keeps_the_skips(test_engine, db_session, printer_factory):
    printer = await printer_factory()
    await _stuck_archive(db_session, printer.id, "222")

    with patch("backend.app.main._load_objects_from_archive") as load:
        await _start_from_cache(test_engine, printer.id, None)

    load.assert_called_once()
    assert load.call_args.kwargs.get("keep_skipped") is True


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resumed_by_name_starts_empty(test_engine, db_session, printer_factory):
    printer = await printer_factory()
    await _stuck_archive(db_session, printer.id, None)

    with patch("backend.app.main._load_objects_from_archive") as load:
        await _start_from_cache(test_engine, printer.id, None)

    load.assert_called_once()
    assert not load.call_args.kwargs.get("keep_skipped")
