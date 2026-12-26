"""A start that sends nothing takes back the archive it created (#4110).

A File Manager file is archived before the dispatch's checks run. When a
check then failed (the nozzle size, the upload), only the queue job was
marked failed: the archive stayed as "Not printed", with no reason and its
file on disk, and nothing ever removed it once the file was re-sliced.

The dispatch is driven through ``_dispatch_one``, whose ``finally`` is where
the archive is removed, with the real ``_start_print`` inside it.
"""

import hashlib
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
import backend.app.services.print_scheduler as scheduler_module
from backend.app import main as main_module
from backend.app.core.database import Base
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests._fixtures.background_tasks import discarding_spawn_patch

CONTENT = b"sliced for 0.4"
HASH = hashlib.sha256(CONTENT).hexdigest()
MISMATCH = "File sliced for a 0.4mm nozzle, but the printer has 0.6mm installed."


@pytest.fixture(autouse=True)
def _clean_print_state():
    main_module._active_prints.clear()
    main_module._expected_prints.clear()
    yield
    main_module._active_prints.clear()
    main_module._expected_prints.clear()


@pytest.fixture
async def case(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    source = tmp_path / "library" / "part.3mf"
    source.parent.mkdir()
    source.write_bytes(CONTENT)
    async with session_maker() as db:
        printer = Printer(name="P2S", serial_number="SERIAL-1", ip_address="127.0.0.1", access_code="code", model="P2S")
        library_file = LibraryFile(
            filename="part.3mf",
            file_path=str(source),
            file_type="3mf",
            file_size=source.stat().st_size,
            file_hash=HASH,
        )
        db.add_all([printer, library_file])
        await db.commit()
        ctx = SimpleNamespace(
            session_maker=session_maker,
            base_dir=tmp_path,
            printer_id=printer.id,
            library_file_id=library_file.id,
        )

    async def item(**overrides) -> int:
        async with session_maker() as db:
            fields = {"printer_id": ctx.printer_id, "library_file_id": ctx.library_file_id, "status": "pending"}
            row = PrintQueueItem(**(fields | overrides))
            db.add(row)
            await db.commit()
            return row.id

    async def archive(name: str, **overrides) -> int:
        """An archive of the file in its own folder, as archive_print makes one."""
        rel = Path("archive") / str(ctx.printer_id) / name / "part.3mf"
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(CONTENT)
        async with session_maker() as db:
            fields = {
                "printer_id": ctx.printer_id,
                "filename": "part.3mf",
                "file_path": str(rel),
                "file_size": len(CONTENT),
                "content_hash": HASH,
                "status": "archived",
                "nozzle_diameter": 0.4,
                "library_file_id": ctx.library_file_id,
            }
            row = PrintArchive(**(fields | overrides))
            db.add(row)
            await db.commit()
            return row.id

    async def state(item_id: int, archive_id: int | None):
        async with session_maker() as db:
            row = await db.get(PrintQueueItem, item_id)
            kept = await db.get(PrintArchive, archive_id) if archive_id else None
            return row, kept

    ctx.item, ctx.archive, ctx.state = item, archive, state
    with (
        patch.object(scheduler_module.settings, "base_dir", tmp_path),
        patch.object(scheduler_module.settings, "archive_dir", tmp_path / "archive"),
    ):
        yield ctx
    await engine.dispose()


def _new_archive(case, created):
    """archive_print as it runs: a new archive of the file, in its own folder."""

    async def archive_print(self, **kwargs):
        rel = Path("archive") / str(case.printer_id) / "20261226_new" / "part.3mf"
        (case.base_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (case.base_dir / rel).write_bytes(CONTENT)
        row = PrintArchive(
            printer_id=kwargs["printer_id"],
            filename="part.3mf",
            file_path=str(rel),
            file_size=len(CONTENT),
            content_hash="not-the-files-hash",
            status="archived",
            nozzle_diameter=0.4,
            library_file_id=kwargs.get("library_file_id"),
        )
        self.db.add(row)
        await self.db.flush()
        created["id"] = row.id
        created["dir"] = (case.base_dir / rel).parent
        return row

    return archive_print


async def _dispatch(case, item_id, *, created=None, mismatch=True, sent=True, before_cleanup=None):
    """``before_cleanup`` runs in ``_dispatch_one``'s finally, just before the
    archive cleanup (it stands in for the budget release before it)."""
    scheduler = PrintScheduler()
    created = {} if created is None else created
    patches = [
        patch("backend.app.services.archive.ArchiveService.archive_print", new=_new_archive(case, created)),
        patch.object(scheduler_module, "async_session", case.session_maker),
        patch.object(scheduler, "_claim_for_dispatch", AsyncMock(return_value=True)),
        patch.object(scheduler, "_clear_dispatch_claim", AsyncMock()),
        patch.object(
            scheduler_module, "_nozzle_mismatch_message", MagicMock(return_value=MISMATCH if mismatch else None)
        ),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager.start_print", MagicMock(return_value=sent)),
        patch("backend.app.services.print_scheduler.printer_manager.set_awaiting_plate_clear", MagicMock()),
        patch(
            "backend.app.services.print_scheduler.get_ftp_retry_settings", AsyncMock(return_value=(False, 0, 0, 1.0))
        ),
        patch("backend.app.services.print_scheduler.delete_file_async", AsyncMock(return_value=True)),
        patch("backend.app.services.print_scheduler.upload_file_async", AsyncMock(return_value=True)),
        patch("backend.app.services.print_scheduler.cache_3mf_download", MagicMock()),
        discarding_spawn_patch(),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_started", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_failed", AsyncMock()),
        patch("backend.app.services.mqtt_relay.mqtt_relay.on_queue_job_started", AsyncMock()),
        patch.object(scheduler, "_propagate_owner_to_printer_manager", AsyncMock()),
        patch.object(scheduler, "_power_off_if_needed", AsyncMock()),
    ]
    if before_cleanup is not None:
        patches.append(
            patch.object(scheduler, "_release_unconfirmed_budget_reservation", AsyncMock(side_effect=before_cleanup))
        )
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        await scheduler._dispatch_one(item_id, case.printer_id)
    return scheduler, created


@pytest.mark.asyncio
async def test_a_failed_check_takes_back_the_archive_it_created(case):
    """The reported case: the nozzle check fails after the archive exists."""
    item_id = await case.item()

    scheduler, created = await _dispatch(case, item_id)

    item, archive = await case.state(item_id, created["id"])
    assert (item.status, item.error_message, item.archive_id) == ("failed", MISMATCH, None)
    assert archive is None
    assert not created["dir"].exists()
    assert scheduler._unsent_new_archives == {}


@pytest.mark.asyncio
async def test_a_print_command_the_printer_refused_takes_it_back_too(case):
    item_id = await case.item()

    _scheduler, created = await _dispatch(case, item_id, mismatch=False, sent=False)

    item, archive = await case.state(item_id, created["id"])
    assert item.status == "failed"
    assert archive is None


@pytest.mark.asyncio
async def test_a_sent_print_keeps_its_archive(case):
    item_id = await case.item()

    scheduler, created = await _dispatch(case, item_id, mismatch=False)

    item, archive = await case.state(item_id, created["id"])
    assert (item.status, item.archive_id) == ("printing", created["id"])
    assert archive is not None
    assert created["dir"].is_dir()
    assert scheduler._unsent_new_archives == {}


@pytest.mark.asyncio
async def test_a_cancel_right_after_the_send_keeps_it(case):
    """The print went out, so the archive is the print's, whatever the row
    says by the time the dispatch ends."""
    item_id = await case.item()

    async def cancel_lands(_item_id):
        async with case.session_maker() as db:
            row = await db.get(PrintQueueItem, item_id)
            row.status = "cancelled"
            await db.commit()

    _scheduler, created = await _dispatch(case, item_id, mismatch=False, before_cleanup=cancel_lands)

    item, archive = await case.state(item_id, created["id"])
    assert item.status == "cancelled"
    assert archive is not None


@pytest.mark.asyncio
async def test_a_reused_archive_is_never_removed(case):
    """It has earlier prints of its own."""
    existing = await case.archive("20261220_earlier", status="completed")
    item_id = await case.item()

    _scheduler, created = await _dispatch(case, item_id)

    item, archive = await case.state(item_id, existing)
    assert "id" not in created
    assert (item.status, item.archive_id) == ("failed", existing)
    assert archive is not None


@pytest.mark.asyncio
async def test_a_consumed_files_archive_stays(case):
    """'Remove once printing' deleted the File Manager file before the
    checks: the archive holds the only copy of it, and the job prints from it."""
    item_id = await case.item(cleanup_library_after_dispatch=True)

    _scheduler, created = await _dispatch(case, item_id)

    item, archive = await case.state(item_id, created["id"])
    assert (item.status, item.archive_id, item.library_file_id) == ("failed", created["id"], None)
    assert archive is not None


@pytest.mark.parametrize("status", ["pending", "printing"])
@pytest.mark.asyncio
async def test_a_job_that_did_not_fail_keeps_it(case, status):
    """Back to pending (the printer turned busy): its next dispatch prints into it."""
    archive_id = await case.archive("20261226_new")
    item_id = await case.item(status=status, archive_id=archive_id)
    scheduler = PrintScheduler()
    scheduler._unsent_new_archives[item_id] = archive_id

    with patch.object(scheduler_module, "async_session", case.session_maker):
        await scheduler._discard_unsent_new_archive(item_id)

    item, archive = await case.state(item_id, archive_id)
    assert (item.status, item.archive_id) == (status, archive_id)
    assert archive is not None


@pytest.mark.asyncio
async def test_an_archive_another_job_uses_stays(case):
    """Another job's dispatch joined it meanwhile."""
    archive_id = await case.archive("20261226_new")
    item_id = await case.item(status="failed", archive_id=archive_id)
    other_id = await case.item(status="printing", archive_id=archive_id)
    scheduler = PrintScheduler()
    scheduler._unsent_new_archives[item_id] = archive_id

    with patch.object(scheduler_module, "async_session", case.session_maker):
        await scheduler._discard_unsent_new_archive(item_id)

    _item, archive = await case.state(other_id, archive_id)
    assert archive is not None


@pytest.mark.asyncio
async def test_an_archive_held_by_a_dispatch_stays(case):
    from backend.app.services import archive_work

    archive_id = await case.archive("20261226_new")
    item_id = await case.item(status="failed", archive_id=archive_id)
    scheduler = PrintScheduler()
    scheduler._unsent_new_archives[item_id] = archive_id

    archive_work.hold(archive_id)
    try:
        with patch.object(scheduler_module, "async_session", case.session_maker):
            await scheduler._discard_unsent_new_archive(item_id)
    finally:
        archive_work.release(archive_id)

    _item, archive = await case.state(item_id, archive_id)
    assert archive is not None
