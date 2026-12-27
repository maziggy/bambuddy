"""A runout to the external holder does not book the emptied trays on top (#627, case 2).

Upstream #3860: 428.5 g booked for a 293.6 g print on an X2D. The print started on
AMS tray 0, ran out, continued on tray 1, and finally reported ``tray_now 254`` (the
external holder). At completion the mapping pointed at 254, so the 3MF path:

* found no split — the change log ``[(0, 0), (1, 20), (254, 40)]`` starts on trays no
  slot maps to, and the splitter gives up on the leading layers;
* booked its whole 293.6 g estimate to the external holder and claimed only that tray.

The remain% fallback then reached trays 0 and 1, unclaimed, and booked the filament
they had lost — 134.9 g of them. Same print, two readings, added together.
"""

import re
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.usage_tracker import PrintSession, _active_sessions, on_print_complete
from backend.tests.unit.test_usage_tracker import _make_archive, _make_spool

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PRINTED_GRAMS = 293.6
STARTED_SPOOL = 21  # AMS0-T0, ran out at layer 20
BACKUP_SPOOL = 22  # AMS0-T1, fed until layer 40
EXTERNAL_SPOOL = 23  # the external holder, tray_now 254


def _literal(statement) -> str:
    try:
        return str(statement.compile(compile_kwargs={"literal_binds": True}))
    except Exception:  # pragma: no cover - DML with clauses SQLAlchemy cannot inline
        return str(statement)


class _FakeDb:
    def __init__(self, archive):
        self.archive = archive
        self.added: list = []
        self.spools = {spool_id: _make_spool(spool_id) for spool_id in (STARTED_SPOOL, BACKUP_SPOOL, EXTERNAL_SPOOL)}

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
    archive = _make_archive(archive_id=63)
    archive.filename = "Holder.3mf"
    archive.print_name = "Holder"
    archive.filament_used_grams = PRINTED_GRAMS
    return archive


def _status() -> SimpleNamespace:
    return SimpleNamespace(
        progress=100,
        layer_num=100,
        total_layers=100,
        tray_now=254,
        last_loaded_tray=254,
        tray_change_log=[(0, 0), (1, 20), (254, 40)],
        spool_change_log=[],
        raw_data={
            "ams": [
                {
                    "id": 0,
                    "tray": [
                        {"id": 0, "remain": 0, "tray_type": "PLA"},
                        {"id": 1, "remain": 85, "tray_type": "PLA"},
                    ],
                }
            ],
            "vt_tray": [{"id": 254, "remain": 60, "tray_type": "PLA"}],
        },
    )


async def _spool_for_tray(*, ams_id, tray_id, **_kwargs):
    return {(0, 0): STARTED_SPOOL, (0, 1): BACKUP_SPOOL, (255, 0): EXTERNAL_SPOOL}.get((ams_id, tray_id))


async def _complete(status: SimpleNamespace | None = None) -> list[dict]:
    _active_sessions[1] = PrintSession(
        printer_id=1,
        print_name="Holder",
        started_at=datetime.now(timezone.utc),
        tray_remain_start={(0, 0): 15, (0, 1): 100, (255, 0): 100},
        tray_now_at_start=0,
        ams_mapping=[254],
    )
    db = _FakeDb(_archive())
    printer_manager = MagicMock()
    printer_manager.get_status.return_value = status if status is not None else _status()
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
            archive_id=63,
            ams_mapping=[254],
        )


class TestARunoutToTheExternalHolder:
    @pytest.fixture(autouse=True)
    def _clean(self):
        _active_sessions.clear()
        yield
        _active_sessions.clear()

    async def test_the_print_books_its_printed_amount_once(self):
        results = await _complete()

        total = sum(row["weight_used"] for row in results)
        assert total == pytest.approx(PRINTED_GRAMS, abs=1.0), (
            f"the print booked {total} g for {PRINTED_GRAMS} g of filament: {results}"
        )

    async def test_every_tray_that_fed_carries_its_share(self):
        results = await _complete()

        trays = {(row["ams_id"], row["tray_id"]) for row in results}
        assert (255, 0) in trays, f"the holder the print ended on is not booked: {results}"
        assert (0, 0) in trays or (0, 1) in trays, f"the trays that fed before it are not booked: {results}"

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "recorded gap: the split books the trays the log names, the holder that "
            "only reports tray_now 254 stays unclaimed, and the remain fallback then "
            "adds its drop (693.6 g for 293.6 g). Closing it means capping the "
            "reading against the slicer estimate, which touches every fallback path "
            "- see #627."
        ),
    )
    async def test_the_holder_is_not_charged_twice_when_the_log_never_names_it(self):
        """The holder reports the runout, but no change entry points at it."""
        status = _status()
        status.tray_change_log = [(0, 0), (1, 20)]
        status.tray_now = 254
        status.last_loaded_tray = 254

        results = await _complete(status)

        total = sum(row["weight_used"] for row in results)
        assert total == pytest.approx(PRINTED_GRAMS, abs=1.0), (
            f"the print booked {total} g for {PRINTED_GRAMS} g of filament: {results}"
        )
