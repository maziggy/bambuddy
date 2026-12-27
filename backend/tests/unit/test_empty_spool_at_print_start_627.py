"""A spool that was empty at the start is not charged on top of the backup spool (#627, case 1).

Upstream #3840: 221.52 g booked for a 111.52 g print. The AMS mapping pointed at a
tray whose spool was already empty, the print ran into it, switched to the backup
tray, and both readings were booked:

* the 3MF path attributed its whole estimate (111.52 g) to the mapped tray — the
  empty one — and claimed only that tray;
* the remain% fallback then reached the backup tray, which was not claimed, and
  booked the 11 % it had lost (0.11 × 1000 g = 110 g).

Nothing in the fallback knows the 111.52 g already describe this print's filament,
so the two readings add up instead of replacing each other.

The split machinery exists for exactly this and needs the switch to be honoured:
one change entry (``log=[(1, 20)]``, "tray 1 from layer 20 on") is a split, not the
start seed ``bambu_mqtt`` writes at layer 0.
"""

import re
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.usage_tracker import PrintSession, _active_sessions, on_print_complete
from backend.tests.unit.test_usage_tracker import _make_archive, _make_spool

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PRINTED_GRAMS = 111.52
EMPTY_SPOOL = 3  # on AMS0-T0, the tray the mapping names
BACKUP_SPOOL = 4  # on AMS0-T1, the tray the print switched to at layer 20


def _literal(statement) -> str:
    try:
        return str(statement.compile(compile_kwargs={"literal_binds": True}))
    except Exception:  # pragma: no cover - DML with clauses SQLAlchemy cannot inline
        return str(statement)


class _FakeDb:
    """A session that answers by table and by the spool id in the statement."""

    def __init__(self, archive):
        self.archive = archive
        self.added: list = []
        self.spools = {EMPTY_SPOOL: _make_spool(EMPTY_SPOOL), BACKUP_SPOOL: _make_spool(BACKUP_SPOOL)}

    @staticmethod
    def _result(value):
        result = MagicMock()
        result.scalar_one_or_none.return_value = value
        result.scalar.return_value = None
        scalars = MagicMock()
        scalars.first.return_value = value
        scalars.all.return_value = [] if value is None else [value]
        result.scalars.return_value = scalars
        result.all.return_value = [] if value is None else [value]
        return result

    async def execute(self, statement, *args, **kwargs):
        text = _literal(statement)
        if "print_archives" in text:
            return self._result(self.archive)
        if "spool" in text:
            match = re.search(r"spool\.id = (\d+)", text)
            return self._result(self.spools.get(int(match.group(1))) if match else None)
        return self._result(None)

    async def scalar(self, statement, *args, **kwargs):
        return 1000.0 if "UPDATE" in _literal(statement).upper() else None

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _archive():
    archive = _make_archive(archive_id=52)
    archive.filename = "Bench.3mf"
    archive.print_name = "Bench"
    archive.filament_used_grams = PRINTED_GRAMS
    return archive


def _status() -> SimpleNamespace:
    """Tray 0 was empty at the start and still is; the print moved to tray 1 at layer 20."""
    return SimpleNamespace(
        progress=100,
        layer_num=100,
        total_layers=100,
        tray_now=1,
        last_loaded_tray=1,
        tray_change_log=[(1, 20)],
        spool_change_log=[],
        raw_data={
            "ams": [
                {
                    "id": 0,
                    "tray": [
                        {"id": 0, "remain": 0, "tray_type": "PLA"},
                        {"id": 1, "remain": 89, "tray_type": "PLA"},
                    ],
                }
            ]
        },
    )


async def _spool_for_tray(*, ams_id, tray_id, **_kwargs):
    return {(0, 0): EMPTY_SPOOL, (0, 1): BACKUP_SPOOL}.get((ams_id, tray_id))


async def _complete() -> list[dict]:
    _active_sessions[1] = PrintSession(
        printer_id=1,
        print_name="Bench",
        started_at=datetime.now(timezone.utc),
        tray_remain_start={(0, 0): 0, (0, 1): 100},
        tray_now_at_start=0,
        ams_mapping=[0],
    )
    db = _FakeDb(_archive())
    printer_manager = MagicMock()
    printer_manager.get_status.return_value = _status()
    usage = [{"slot_id": 1, "used_g": PRINTED_GRAMS, "type": "PLA", "color": ""}]
    threemf = MagicMock()
    threemf.exists.return_value = True
    with (
        patch("backend.app.core.config.settings") as mock_settings,
        patch("backend.app.utils.threemf_tools.extract_filament_usage_from_3mf", return_value=usage),
        patch("backend.app.utils.threemf_tools.extract_layer_filament_usage_from_3mf", return_value=None),
        patch("backend.app.services.usage_tracker._resolve_spool_id_for_tray", new=_spool_for_tray),
        patch("backend.app.api.routes.settings.get_setting", new_callable=AsyncMock, return_value=None),
    ):
        mock_settings.base_dir.__truediv__ = MagicMock(return_value=threemf)
        return await on_print_complete(
            printer_id=1,
            data={"status": "completed", "last_progress": 100.0, "last_layer_num": 100},
            printer_manager=printer_manager,
            db=db,
            archive_id=52,
            ams_mapping=[0],
        )


class TestASpoolThatWasEmptyAtTheStart:
    @pytest.fixture(autouse=True)
    def _clean(self):
        _active_sessions.clear()
        yield
        _active_sessions.clear()

    async def test_the_print_books_its_printed_amount_once(self):
        results = await _complete()

        total = sum(row["weight_used"] for row in results)
        assert total == pytest.approx(PRINTED_GRAMS, abs=0.5), (
            f"the print booked {total} g for {PRINTED_GRAMS} g of filament: {results}"
        )

    async def test_the_backup_spool_carries_the_print_not_the_empty_one(self):
        results = await _complete()

        by_tray = {(row["ams_id"], row["tray_id"]): row["weight_used"] for row in results}
        assert by_tray.get((0, 1), 0.0) > PRINTED_GRAMS / 2, f"the backup spool fed the print: {results}"
        assert by_tray.get((0, 0), 0.0) < PRINTED_GRAMS / 4, f"the empty spool is charged: {results}"
