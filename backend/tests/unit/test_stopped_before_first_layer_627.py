"""A print stopped before its first layer charges nothing, also without a 3MF claim (#627, case 4).

``test_failed_print_bogus_remain_3511.py`` covers the reporter's shape: the 3MF
names a slot, works out 0 g at layer 0 and claims the tray, so the remain%
fallback never reads the AMS. That claim is the only thing that silences it.

Nothing gates the fallback itself. When the 3MF claims no tray — no mapping from
the dispatcher, no tray from the printer, nothing loaded — the legacy scan reaches
every tray of the session and charges the whole remain% drop. A print that failed
during pre-heat, levelling or filament load therefore books a full spool: the AMS
reading at the stop describes the printer's bookkeeping, not filament that left
the tray.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.usage_tracker import PrintSession, _active_sessions, on_print_complete
from backend.tests.unit.test_usage_tracker import _make_archive, _make_assignment, _make_spool

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class _FakeDb:
    """A session whose queries are answered by table, so the test does not depend
    on the order the tracker issues them in."""

    def __init__(self, *, archive, assignment=None, spool=None, stored_weight=1000.0):
        self.archive = archive
        self.assignment = assignment
        self.spool = spool
        self.stored_weight = stored_weight
        self.added: list = []
        self.charges: list[float] = []

    async def execute(self, statement, *args, **kwargs):
        text = str(statement)
        if "print_archives" in text:
            value = self.archive
        elif "spool_assignment" in text:
            value = self.assignment
        elif "spool" in text:
            value = self.spool
        else:
            value = None
        result = MagicMock()
        result.scalar_one_or_none.return_value = value
        result.scalar.return_value = None
        scalars = MagicMock()
        scalars.first.return_value = value
        scalars.all.return_value = [] if value is None else [value]
        result.scalars.return_value = scalars
        result.all.return_value = [] if value is None else [value]
        return result

    async def scalar(self, statement, *args, **kwargs):
        if "UPDATE" in str(statement).upper():
            return self.stored_weight
        return None

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _archive(archive_id: int = 41):
    """The archive mock, with the name fields the 3MF lookup reads as strings."""
    archive = _make_archive(archive_id=archive_id)
    archive.filename = "Bed level failed.3mf"
    archive.print_name = "Bed level failed"
    return archive


def _status(*, remain_at_stop: int, progress: float = 0.0, layer_num: int = 0) -> SimpleNamespace:
    """No mapping, no loaded tray, one AMS tray that reads `remain_at_stop` at the end."""
    return SimpleNamespace(
        progress=progress,
        layer_num=layer_num,
        total_layers=120,
        tray_now=255,
        last_loaded_tray=-1,
        tray_change_log=[],
        spool_change_log=[],
        raw_data={"ams": [{"id": 0, "tray": [{"id": 0, "remain": remain_at_stop, "tray_type": "PLA"}]}]},
    )


async def _complete(status: SimpleNamespace, data: dict, db: _FakeDb):
    printer_manager = MagicMock()
    printer_manager.get_status.return_value = status
    with (
        patch("backend.app.utils.threemf_tools.extract_filament_usage_from_3mf", return_value=None),
        patch("backend.app.utils.threemf_tools.extract_layer_filament_usage_from_3mf", return_value=None),
        patch("backend.app.api.routes.settings.get_setting", new_callable=AsyncMock, return_value=None),
    ):
        return await on_print_complete(
            printer_id=1,
            data=data,
            printer_manager=printer_manager,
            db=db,
            archive_id=41,
        )


def _session(print_name: str) -> PrintSession:
    return PrintSession(
        printer_id=1,
        print_name=print_name,
        started_at=datetime.now(timezone.utc),
        tray_remain_start={(0, 0): 100},
        tray_now_at_start=None,
        ams_mapping=None,
    )


class TestAStopBeforeTheFirstLayer:
    @pytest.fixture(autouse=True)
    def _clean(self):
        _active_sessions.clear()
        yield
        _active_sessions.clear()

    @pytest.mark.parametrize("outcome", ["failed", "cancelled", "aborted", "stopped"])
    async def test_the_remain_fallback_does_not_charge_a_spool(self, outcome):
        """The tray was never fed, so the 100 % → 0 % drop is not consumption.

        ``aborted`` is what the printer reports when it is stopped at its own
        screen and only the PrintOps path rewrites it to ``cancelled``; a run
        stopped that way before its first layer charges nothing either.
        """
        _active_sessions[1] = _session("Bed level failed")
        db = _FakeDb(archive=_archive(), assignment=_make_assignment(spool_id=12), spool=_make_spool(12))

        results = await _complete(_status(remain_at_stop=0), {"status": outcome, "last_progress": 0.0}, db)

        assert results == []
        assert db.added == []

    async def test_a_print_that_did_run_still_books_its_remain_drop(self):
        """Control: the gate must not silence an ordinary fallback booking."""
        _active_sessions[1] = _session("Ran for a while")
        db = _FakeDb(archive=_archive(), assignment=_make_assignment(spool_id=12), spool=_make_spool(12))

        results = await _complete(
            _status(remain_at_stop=88, progress=40.0, layer_num=48),
            {"status": "failed", "last_progress": 40.0, "last_layer_num": 48},
            db,
        )

        assert [row["weight_used"] for row in results] == [120.0]

    async def test_a_reconciled_run_without_telemetry_still_books_its_drop(self):
        """Absent progress fields are not a measured zero.

        ``print_reconciliation.reconciliation_payload`` reports an unreadable
        outcome as ``aborted`` and omits both progress fields on purpose. Treating
        that as "never printed" would drop the only accounting such a run has.
        """
        _active_sessions[1] = _session("Reconciled after a disconnect")
        db = _FakeDb(archive=_archive(), assignment=_make_assignment(spool_id=12), spool=_make_spool(12))

        results = await _complete(_status(remain_at_stop=88), {"status": "aborted", "_reconciled": True}, db)

        assert [row["weight_used"] for row in results] == [120.0]

    async def test_a_run_that_reports_no_progress_fields_at_all_is_left_alone(self):
        _active_sessions[1] = _session("No telemetry")
        db = _FakeDb(archive=_archive(), assignment=_make_assignment(spool_id=12), spool=_make_spool(12))

        results = await _complete(_status(remain_at_stop=88), {"status": "aborted"}, db)

        assert [row["weight_used"] for row in results] == [120.0]
