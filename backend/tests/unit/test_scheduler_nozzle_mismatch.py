"""Tests for the nozzle-diameter mismatch guard (#1899).

A file sliced for one nozzle size dispatched to a printer with a different
nozzle installed is rejected by the firmware with a cryptic HMS ("Failed to get
AMS mapping table" 0700_8012). The scheduler catches this before upload and
fails the queue item with an actionable message instead.

These cover the two pure helpers that make the decision. The guard is fail-safe
by construction: it only blocks on a POSITIVE mismatch, never on missing data.
"""

from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
import backend.app.services.print_scheduler as scheduler_module
from backend.app.core.database import Base
from backend.app.models.archive import PrintArchive
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import (
    PrintScheduler,
    _installed_nozzles,
    _nozzle_mismatch_message,
    _rack_nozzles,
)
from backend.tests._fixtures.background_tasks import discarding_spawn_patch


def _state(*diameters: str):
    """PrinterState-shaped namespace with the given nozzle diameter strings."""
    return SimpleNamespace(nozzles=[SimpleNamespace(nozzle_diameter=d) for d in diameters])


def _installed_diameters(status):
    return [diameter for diameter, _flow in _installed_nozzles(status)]


def _rack_diameters(status):
    return [diameter for diameter, _flow in _rack_nozzles(status)]


def _mismatch(sliced, installed, rack=None, sliced_flow=None):
    def _specs(items):
        return [item if isinstance(item, tuple) else (item, None) for item in (items or [])]

    return _nozzle_mismatch_message(sliced, _specs(installed), _specs(rack), sliced_flow=sliced_flow)


# ---------------------------------------------------------------------------
# _installed_nozzle_diameters
# ---------------------------------------------------------------------------


def test_installed_parses_single_nozzle():
    assert _installed_diameters(_state("0.6")) == [0.6]


def test_installed_parses_dual_nozzle():
    assert _installed_diameters(_state("0.4", "0.6")) == [0.4, 0.6]


def test_installed_skips_empty_default_stub():
    # Single-nozzle printers still emit a 2-entry array; the second is an
    # empty-string default until MQTT fills it in.
    assert _installed_diameters(_state("0.4", "")) == [0.4]


def test_installed_skips_unparseable_and_zero():
    assert _installed_diameters(_state("", "abc", "0", "0.4")) == [0.4]


def test_installed_handles_no_status_or_no_nozzles():
    assert _installed_diameters(None) == []
    assert _installed_diameters(SimpleNamespace()) == []
    assert _installed_diameters(SimpleNamespace(nozzles=[])) == []


# ---------------------------------------------------------------------------
# _nozzle_mismatch_message
# ---------------------------------------------------------------------------


def test_mismatch_blocks_single_nozzle():
    msg = _mismatch(0.6, [0.4])
    assert msg is not None
    assert "0.6mm" in msg
    assert "0.4mm" in msg


def test_match_single_nozzle_passes():
    assert _mismatch(0.4, [0.4]) is None


def test_match_within_float_tolerance_passes():
    # 0.4 slice vs a 0.40000001 reported diameter must not trip.
    assert _mismatch(0.4, [0.40000001]) is None


def test_dual_nozzle_match_on_either_passes():
    # 0.6 slice on a printer with a 0.4 and a 0.6 hotend is fine.
    assert _mismatch(0.6, [0.4, 0.6]) is None


def test_dual_nozzle_mismatch_on_both_blocks():
    msg = _mismatch(0.8, [0.4, 0.6])
    assert msg is not None
    assert "0.4mm / 0.6mm" in msg


def test_no_sliced_diameter_is_failsafe_none():
    # Slice didn't declare a nozzle diameter → never block.
    assert _mismatch(None, [0.4]) is None
    assert _mismatch(0.0, [0.4]) is None


def test_no_installed_nozzles_is_failsafe_none():
    # Printer hasn't reported nozzles → unknown, never block.
    assert _mismatch(0.6, []) is None


def test_adjacent_sizes_are_distinguished():
    # 0.2 gap between adjacent sizes stays well outside the 0.05 tolerance.
    assert _mismatch(0.4, [0.6]) is not None
    assert _mismatch(0.6, [0.8]) is not None


# ---------------------------------------------------------------------------
# Tool-changer rack (#2885)
#
# H2C-1's live telemetry, captured while it was sitting in the state that
# reproduces the bug: both hotends read 0.4 and R2 (id 17) is an empty dock and
# so absent from the payload. id 1 is the fixed left hotend: it has no chip, so
# it always reads max_temp 0 / serial "N/A" with a nozzle fitted (#3803).
# ---------------------------------------------------------------------------

H2C_NOZZLE_INFO = [
    {"id": 0, "diameter": "0.4", "wear": 128, "max_temp": 350, "serial_number": "20D06A611826266"},
    {"id": 1, "diameter": "0.4", "wear": 0, "max_temp": 0, "serial_number": "N/A"},
    {"id": 16, "diameter": "0.4", "wear": 128, "max_temp": 350, "serial_number": "20D06A630222856"},
    {"id": 18, "diameter": "0.4", "wear": 128, "max_temp": 350, "serial_number": "20D06A630227749"},
    {"id": 19, "diameter": "0.4", "wear": 128, "max_temp": 350, "serial_number": "20D06A630222810"},
    {"id": 20, "diameter": "0.6", "wear": 128, "max_temp": 350, "serial_number": "20D06A610707022"},
    {"id": 21, "diameter": "0.2", "wear": 128, "max_temp": 350, "serial_number": "20D06A5C2913952"},
]


def _h2c_state():
    return SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4"), SimpleNamespace(nozzle_diameter="0.4")],
        nozzle_rack=H2C_NOZZLE_INFO,
    )


def test_rack_reads_dock_positions_only():
    # ids 16-21 are the docks; 0/1 are the hotends and must not leak in.
    assert _rack_diameters(_h2c_state()) == [0.4, 0.4, 0.4, 0.6, 0.2]


def test_rack_empty_dock_is_absent_not_zero():
    # R2 (id 17) held no nozzle and the printer simply omitted it, so five
    # entries come back for a six-position rack.
    assert len(_rack_diameters(_h2c_state())) == 5


def test_rack_empty_on_printers_without_one():
    assert _rack_diameters(_state("0.4")) == []
    assert _rack_diameters(None) == []
    assert _rack_diameters(SimpleNamespace(nozzle_rack=[])) == []


def test_rack_ignores_unparseable_entries():
    status = SimpleNamespace(
        nozzle_rack=[
            {"id": 16, "diameter": ""},
            {"id": 17, "diameter": "0"},
            {"id": 18, "diameter": "abc"},
            {"id": 19, "diameter": "0.4"},
            "not-a-dict",
            {"id": "x", "diameter": "0.6"},
        ]
    )
    assert _rack_diameters(status) == [0.4]


def test_rack_accepts_the_serialised_key_name():
    # PrinterState says "diameter"; the REST schema says "nozzle_diameter".
    status = SimpleNamespace(nozzle_rack=[{"id": 21, "nozzle_diameter": "0.2"}])
    assert _rack_diameters(status) == [0.2]


def test_rack_reads_an_h3c_s_seventh_to_ninth_positions():
    # An H3C has nine rack positions, ids 16-24; the H2C's six stop at 21 (#3828).
    status = SimpleNamespace(
        nozzle_rack=[
            {"id": 0, "diameter": "0.4", "addr_id": 0},
            *({"id": i, "diameter": "0.4"} for i in range(17, 22)),
            {"id": 22, "diameter": "0.6"},
            {"id": 24, "diameter": "0.8"},
            {"id": 25, "diameter": "0.2"},
        ]
    )
    assert _rack_diameters(status) == [0.4] * 5 + [0.6, 0.8]


def test_a_rack_of_only_high_positions_is_still_a_rack():
    # Nozzles in positions 7 and 8 only: the parked carriage's stale size must not count.
    status = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4")],
        nozzle_rack=[
            {"id": 0, "diameter": "0.4", "max_temp": 0, "serial_number": "N/A"},
            {"id": 22, "diameter": "0.6", "max_temp": 350, "serial_number": "SN22"},
            {"id": 23, "diameter": "0.6", "max_temp": 350, "serial_number": "SN23"},
        ],
    )
    assert _installed_diameters(status) == []
    assert _rack_diameters(status) == [0.6, 0.6]


# A dock entry: what makes a machine a rack machine.
_DOCK = {"id": 16, "diameter": "0.4", "max_temp": 350, "serial_number": "20D06A630222856"}


def test_installed_keeps_the_h2c_fixed_hotend_without_a_chip():
    # id 1 reads max_temp 0 / serial "N/A" with a nozzle fitted: it can't park
    # its nozzle, so its diameter is real (#3803).
    assert _installed_diameters(_h2c_state()) == [0.4, 0.4]


def test_h2c_left_only_diameter_dispatches_3803():
    # The report: 0.6 HF on the fixed left hotend, 0.4 on the right, only 0.4 in
    # the rack. A 0.6 slice was refused because the left nozzle was skipped.
    status = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4"), SimpleNamespace(nozzle_diameter="0.6")],
        nozzle_rack=[
            {"id": 0, "diameter": "0.4", "max_temp": 350, "serial_number": "20D06A611826266"},
            {"id": 1, "diameter": "0.6", "max_temp": 0, "serial_number": "N/A"},
            {"id": 17, "diameter": "0.0", "max_temp": 0, "serial_number": "N/A"},
            *({"id": i, "diameter": "0.4", "max_temp": 350, "serial_number": f"SN{i}"} for i in range(18, 22)),
        ],
    )
    installed = _installed_diameters(status)
    rack = _rack_diameters(status)
    assert installed == [0.4, 0.6]
    assert _mismatch(0.6, installed, rack) is None
    # ...and a size the machine really lacks is still refused.
    assert _mismatch(0.8, installed, rack) is not None


def test_installed_drops_an_empty_rack_carriage():
    # The carriage hotend (id 0) can hand its nozzle back to the rack; with both
    # signals saying empty, its leftover diameter doesn't count.
    status = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4"), SimpleNamespace(nozzle_diameter="0.6")],
        nozzle_rack=[
            {"id": 0, "diameter": "0.4", "max_temp": 0, "serial_number": "N/A"},
            {"id": 1, "diameter": "0.6", "max_temp": 0, "serial_number": "N/A"},
            _DOCK,
        ],
    )
    assert _installed_diameters(status) == [0.6]


def test_installed_keeps_chipless_hotends_without_a_rack():
    # No dock ids: no hotend can park its nozzle, so "N/A" + 0 is a chipless
    # nozzle, not an empty one -- dropping both would switch the guard off.
    status = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4"), SimpleNamespace(nozzle_diameter="0.6")],
        nozzle_rack=[
            {"id": 0, "diameter": "0.4", "max_temp": 0, "serial_number": "N/A"},
            {"id": 1, "diameter": "0.6", "max_temp": 0, "serial_number": "N/A"},
        ],
    )
    assert _installed_diameters(status) == [0.4, 0.6]


def test_installed_keeps_hotends_when_no_nozzle_info_is_reported():
    # Printers that never send nozzle_info behave exactly as before.
    assert _installed_diameters(_state("0.4", "0.6")) == [0.4, 0.6]


def test_installed_keeps_a_hotend_when_only_one_signal_says_empty():
    # Conservative: the explicit "N/A" serial and a missing temperature rating
    # must BOTH be present before we discard a reported diameter, so a partial
    # payload can never invent a mismatch.
    only_serial_says_empty = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4")],
        nozzle_rack=[{"id": 0, "diameter": "0.4", "max_temp": 350, "serial_number": "N/A"}, _DOCK],
    )
    only_temp_says_empty = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4")],
        nozzle_rack=[{"id": 0, "diameter": "0.4", "max_temp": 0, "serial_number": "SN123"}, _DOCK],
    )
    assert _installed_diameters(only_serial_says_empty) == [0.4]
    assert _installed_diameters(only_temp_says_empty) == [0.4]


def test_installed_keeps_a_hotend_when_the_firmware_reports_neither_field():
    # A firmware that sends nozzle_info without max_temp/serial normalises to
    # max_temp 0 + serial "". That is "didn't say", not "empty" -- reading it as
    # empty would silently switch the #1899 guard off on that machine.
    quiet = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4"), SimpleNamespace(nozzle_diameter="0.6")],
        nozzle_rack=[
            {"id": 0, "diameter": "0.4", "max_temp": 0, "serial_number": ""},
            {"id": 1, "diameter": "0.6", "max_temp": 0, "serial_number": ""},
            _DOCK,
        ],
    )
    assert _installed_diameters(quiet) == [0.4, 0.6]
    # ...and the guard therefore still blocks a genuinely wrong slice.
    assert _mismatch(0.2, _installed_diameters(quiet), []) is not None


def test_installed_tolerates_a_non_numeric_max_temp():
    odd = SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4")],
        nozzle_rack=[{"id": 0, "diameter": "0.4", "max_temp": "hot", "serial_number": "N/A"}, _DOCK],
    )
    assert _installed_diameters(odd) == [0.4]


def test_docked_nozzle_counts_as_reachable():
    # The bug: a 0.2 slice was blocked while a 0.2 sat in R6.
    assert _mismatch(0.2, [0.4], [0.4, 0.6, 0.2]) is None
    # And it was never only about 0.2 -- a 0.6 in R5 was blocked the same way.
    assert _mismatch(0.6, [0.4], [0.4, 0.6, 0.2]) is None


def test_h2c_live_state_no_longer_blocks_any_stocked_diameter():
    status = _h2c_state()
    installed = _installed_diameters(status)
    rack = _rack_diameters(status)
    for sliced in (0.2, 0.4, 0.6):
        assert _mismatch(sliced, installed, rack) is None, sliced


def test_diameter_in_neither_hotend_nor_rack_still_blocks():
    msg = _mismatch(0.8, [0.4], [0.4, 0.6, 0.2])
    assert msg is not None
    assert "0.8mm" in msg
    assert "0.4mm installed" in msg
    # Deduplicated and rack-labelled, so the user can see what is actually there.
    assert "0.4mm / 0.6mm / 0.2mm in the nozzle rack" in msg


def test_message_names_an_empty_carriage_rather_than_claiming_a_size():
    msg = _mismatch(0.8, [], [0.4])
    assert msg is not None
    assert "no nozzle mounted" in msg


def test_rack_only_still_fail_safe_when_nothing_is_known():
    # No hotend and no rack -> unknown, never block.
    assert _mismatch(0.8, [], []) is None


# ---------------------------------------------------------------------------
# End-to-end: the guard fires inside _start_print BEFORE upload
# ---------------------------------------------------------------------------


@pytest.fixture
async def archive_case(tmp_path):
    """Build an archive-based queue item on a real in-memory DB + on-disk 3MF."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async def make_case(*, sliced_nozzle: float | None, sliced_flow: str | None = None):
        base_dir = tmp_path / "case"
        base_dir.mkdir(exist_ok=True)
        archive_rel = Path("archives") / "job.3mf"
        archive_abs = base_dir / archive_rel
        archive_abs.parent.mkdir(parents=True, exist_ok=True)
        archive_abs.write_bytes(b"sliced 3mf")

        async with session_maker() as db:
            printer = Printer(
                name="H2S",
                serial_number="SN-H2S",
                ip_address="127.0.0.1",
                access_code="ac",
                model="H2S",
            )
            db.add(printer)
            await db.flush()
            archive_kwargs = {
                "printer_id": printer.id,
                "filename": "job.3mf",
                "file_path": str(archive_rel),
                "file_size": archive_abs.stat().st_size,
                "nozzle_diameter": sliced_nozzle,
                "status": "completed",
            }
            if sliced_flow is not None:
                archive_kwargs["nozzle_volume_type"] = sliced_flow
            archive = PrintArchive(**archive_kwargs)
            db.add(archive)
            await db.flush()
            item = PrintQueueItem(
                printer_id=printer.id,
                archive_id=archive.id,
                status="pending",
                bed_levelling="on",
                flow_cali="off",
                vibration_cali=True,
                layer_inspect=False,
                timelapse=False,
                use_ams=True,
                nozzle_offset_cali="on",
            )
            db.add(item)
            await db.commit()
            return SimpleNamespace(
                session_maker=session_maker,
                base_dir=base_dir,
                archive_abs=archive_abs,
                printer_id=printer.id,
                queue_item_id=item.id,
                start_print=MagicMock(return_value=True),
                upload=AsyncMock(return_value=True),
            )

    try:
        yield make_case
    finally:
        await engine.dispose()


async def _run_start_print(ctx, *, installed_nozzles, nozzle_rack=None, nozzle_types=None):
    scheduler = PrintScheduler()
    types = list(nozzle_types) if nozzle_types is not None else [None] * len(installed_nozzles)
    status = SimpleNamespace(
        nozzles=[
            SimpleNamespace(nozzle_diameter=d, nozzle_type=t or "")
            for d, t in zip(installed_nozzles, types, strict=True)
        ],
        nozzle_rack=nozzle_rack or [],
    )
    # The mismatch case returns before the upload path; the match case drives it
    # to start_print, so mirror the post-guard dependency patches the
    # cleanup-library harness uses (get_ftp_retry_settings et al. open their own
    # DB session, not our in-memory one, so they must be stubbed).
    patches = [
        patch.object(scheduler_module.settings, "base_dir", ctx.base_dir),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)),
        patch("backend.app.services.print_scheduler.printer_manager.start_print", ctx.start_print),
        patch("backend.app.services.print_scheduler.printer_manager.set_awaiting_plate_clear", MagicMock()),
        patch("backend.app.services.print_scheduler.upload_file_async", ctx.upload),
        patch("backend.app.services.print_scheduler.delete_file_async", AsyncMock(return_value=True)),
        patch("backend.app.services.print_scheduler.cache_3mf_download", MagicMock()),
        discarding_spawn_patch(),
        patch(
            "backend.app.services.print_scheduler.get_ftp_retry_settings", AsyncMock(return_value=(False, 0, 0, 1.0))
        ),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_started", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_failed", AsyncMock()),
        patch("backend.app.services.mqtt_relay.mqtt_relay.on_queue_job_started", AsyncMock()),
        patch("backend.app.services.print_scheduler.ws_manager.send_queue_item_failed", AsyncMock()),
        patch.object(scheduler, "_preheat_and_soak", AsyncMock()),
        patch.object(scheduler, "_propagate_owner_to_printer_manager", AsyncMock()),
        patch.object(scheduler, "_power_off_if_needed", AsyncMock()),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
            await scheduler._start_print(db, item)


@pytest.mark.asyncio
async def test_start_print_blocks_on_nozzle_mismatch_before_upload(archive_case):
    """0.6 slice on a 0.4-only printer: item fails with an actionable message,
    and neither upload nor start_print is reached."""
    ctx = await archive_case(sliced_nozzle=0.6)
    await _run_start_print(ctx, installed_nozzles=["0.4"])

    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, ctx.queue_item_id)
    assert item.status == "failed"
    assert "0.6mm" in item.error_message and "0.4mm" in item.error_message
    ctx.upload.assert_not_called()
    ctx.start_print.assert_not_called()


@pytest.mark.asyncio
async def test_start_print_proceeds_when_nozzle_matches(archive_case):
    """0.6 slice on a 0.6 printer: the guard is a no-op and dispatch proceeds
    (item leaves 'pending', start_print is reached)."""
    ctx = await archive_case(sliced_nozzle=0.6)
    await _run_start_print(ctx, installed_nozzles=["0.6"])

    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, ctx.queue_item_id)
    assert item.status != "failed"
    ctx.start_print.assert_called_once()


@pytest.mark.asyncio
async def test_start_print_proceeds_when_the_nozzle_is_in_the_rack(archive_case):
    """#2885: a 0.2 slice dispatched to an H2C whose hotends both read 0.4 but
    whose rack holds a 0.2 must reach start_print. Before the fix the guard
    failed the item here, so the rack picker further down never ran and the
    user had to fetch the nozzle by hand on the printer's own UI."""
    ctx = await archive_case(sliced_nozzle=0.2)
    await _run_start_print(ctx, installed_nozzles=["0.4", "0.4"], nozzle_rack=H2C_NOZZLE_INFO)

    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, ctx.queue_item_id)
    assert item.status != "failed"
    ctx.start_print.assert_called_once()


@pytest.mark.asyncio
async def test_start_print_still_blocks_a_diameter_the_rack_lacks(archive_case):
    """The rack widens the guard, it does not disable it: 0.8 is in neither a
    hotend nor a dock, so the item still fails before upload."""
    ctx = await archive_case(sliced_nozzle=0.8)
    await _run_start_print(ctx, installed_nozzles=["0.4", "0.4"], nozzle_rack=H2C_NOZZLE_INFO)

    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, ctx.queue_item_id)
    assert item.status == "failed"
    assert "nozzle rack" in item.error_message
    ctx.upload.assert_not_called()
    ctx.start_print.assert_not_called()
