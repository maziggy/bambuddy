"""Round trips of full backup data using disposable SQLite/PostgreSQL databases."""

import asyncio
import hashlib
import io
import sqlite3
import threading
import zipfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.app.api.routes.settings import _import_sqlite_to_postgres, create_backup_zip, restore_backup
from backend.app.core import auth_sessions, database, db_dialect
from backend.app.core.config import settings
from backend.app.core.db_dialect import is_sqlite
from backend.app.core.printer_provider_migration import moonraker_identity_fields
from backend.app.models.archive import PrintArchive
from backend.app.models.equipment import Equipment
from backend.app.models.library import LibraryFile, LibraryFolder
from backend.app.models.printer import MoonrakerPrinter
from backend.app.models.printer_preview import PrinterPreview
from backend.app.models.warehouse_article import WarehouseArticle
from backend.app.services import full_backup_files


@pytest.mark.sqlite_only
async def test_full_backup_roundtrips_wal_and_custom_archive_off_event_loop(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    archive = tmp_path / "separate-archive"
    (archive / "library").mkdir(parents=True)
    (archive / "empty-subfolder").mkdir()
    icons = data_dir / "icons"
    icons.mkdir()
    fixture = archive / "library" / "sample.3mf"
    fixture.write_bytes(bytes(range(256)) * 8192)
    with fixture.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    source = data_dir / "printops.db"
    url = f"sqlite+aiosqlite:///{source}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "base_dir", data_dir)
    monkeypatch.setattr(settings, "archive_dir", archive)
    engine = database._create_engine(url)
    monkeypatch.setattr(database, "engine", engine)
    loop_thread = threading.get_ident()
    writer_threads = set()
    extractor_threads = set()
    original_extract = zipfile.ZipFile.extract
    original_extractall = zipfile.ZipFile.extractall
    original_write = zipfile.ZipFile.write

    def record_writer(zip_file, *args, **kwargs):
        writer_threads.add(threading.get_ident())
        return original_write(zip_file, *args, **kwargs)

    def record_extract(zip_file, *args, **kwargs):
        extractor_threads.add(threading.get_ident())
        return original_extract(zip_file, *args, **kwargs)

    def record_extractall(zip_file, *args, **kwargs):
        extractor_threads.add(threading.get_ident())
        return original_extractall(zip_file, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "write", record_writer)
    monkeypatch.setattr(zipfile.ZipFile, "extract", record_extract)
    monkeypatch.setattr(zipfile.ZipFile, "extractall", record_extractall)
    monkeypatch.setattr(database, "reinitialize_database", AsyncMock())
    monkeypatch.setattr(database, "init_db", AsyncMock())
    monkeypatch.setattr(auth_sessions, "handle_restored_sessions", AsyncMock())
    monkeypatch.setattr(settings, "plate_calibration_dir", data_dir / "plate_calibration")
    try:
        with closing(sqlite3.connect(source)) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT)")
            writer.execute("INSERT INTO settings (key, value) VALUES ('moonraker_beta_enabled', 'true')")
            writer.execute("INSERT INTO settings (key, value) VALUES ('prusalink_beta_enabled', 'true')")
            writer.execute("INSERT INTO settings (key, value) VALUES ('octoprint_beta_enabled', 'true')")
            writer.execute("CREATE TABLE printer_previews (approved_dispatch_profile_sha256 TEXT)")
            writer.execute("INSERT INTO printer_previews VALUES ('prior-approval')")
            writer.execute("CREATE TABLE provider_dispatch_attempts (phase TEXT, approval_revoked BOOLEAN)")
            writer.executemany(
                "INSERT INTO provider_dispatch_attempts VALUES (?, TRUE)",
                [(phase,) for phase in ("printing", "unknown", "uploaded")],
            )
            writer.execute("CREATE TABLE backup_sample (name TEXT)")
            writer.execute("INSERT INTO backup_sample VALUES ('committed in WAL')")
            writer.commit()
            backup_path, _ = await create_backup_zip(tmp_path)

        await engine.dispose()
        source.unlink()
        fixture.unlink()
        (icons / "added-after-backup.png").write_bytes(b"fixture")
        missing_in_backup = data_dir / "projects"
        missing_in_backup.mkdir()
        (missing_in_backup / "preserve.txt").write_text("fixture")
        with backup_path.open("rb") as backup:
            restored = await restore_backup(file=UploadFile(backup, filename=backup_path.name))
        assert restored["success"] is True
        assert not list(icons.iterdir())
        assert (archive / "empty-subfolder").is_dir()
        assert (missing_in_backup / "preserve.txt").read_text() == "fixture"
        with fixture.open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == digest
        with closing(sqlite3.connect(source)) as restored_db:
            assert restored_db.execute("SELECT name FROM backup_sample").fetchall() == [("committed in WAL",)]
            assert restored_db.execute(
                "SELECT phase, approval_revoked FROM provider_dispatch_attempts ORDER BY phase"
            ).fetchall() == [("printing", 1), ("unknown", 1), ("uploaded", 1)]
            assert restored_db.execute("SELECT approved_dispatch_profile_sha256 FROM printer_previews").fetchone() == (
                None,
            )
            assert (
                restored_db.execute(
                    "SELECT value FROM settings WHERE key IN ('moonraker_beta_enabled', 'prusalink_beta_enabled', 'octoprint_beta_enabled')"
                ).fetchall()
                == []
            )
        assert writer_threads and loop_thread not in writer_threads
        assert extractor_threads and loop_thread not in extractor_threads
    finally:
        await engine.dispose()


async def test_failed_postgres_import_preserves_existing_database(tmp_path, test_engine, monkeypatch):
    if is_sqlite():
        pytest.skip("Requires isolated PostgreSQL")
    monkeypatch.setattr(settings, "database_url", test_engine.url.render_as_string(hide_password=False))
    source = tmp_path / "failed-import.db"
    with closing(sqlite3.connect(source)) as backup:
        backup.execute("CREATE TABLE settings (key TEXT, value TEXT)")
        backup.execute("INSERT INTO settings VALUES (NULL, 'invalid required field')")
        backup.commit()

    async with test_engine.begin() as connection:
        await connection.execute(text("INSERT INTO settings (key, value) VALUES ('before_restore', 'present')"))

    with pytest.raises(IntegrityError, match="not-null|NotNullViolation"):
        await _import_sqlite_to_postgres(source, settings.database_url)

    async with test_engine.connect() as connection:
        previous = await connection.scalar(text("SELECT value FROM settings WHERE key = 'before_restore'"))
        assert previous == "present"


async def test_postgres_backup_and_restore_preserves_cyclic_archive_links(
    tmp_path, db_session, test_engine, monkeypatch
):
    if is_sqlite():
        pytest.skip("Requires isolated PostgreSQL")
    monkeypatch.setattr(settings, "database_url", test_engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    monkeypatch.setattr(settings, "archive_dir", tmp_path / "archive")

    await db_session.execute(
        text(
            "INSERT INTO small_part_units (code, label, decimal_places, is_active) VALUES ('backup-unit', 'Fixture', 6, true)"
        )
    )
    acquired = date(2026, 2, 9)
    db_session.add(
        Equipment(
            name="Backup fixture",
            acquisition_date=acquired,
            acquisition_value=Decimal("1234.56"),
            service_years=Decimal("10"),
            annual_hours=Decimal("500"),
        )
    )
    db_session.add(
        WarehouseArticle(
            name="Backup article",
            sku="BACKUP-FIXTURE",
            kind="finished",
            unit_code="backup-unit",
            sale_price=Decimal("2.000001"),
        )
    )
    printer = MoonrakerPrinter(**moonraker_identity_fields("Klipper backup fixture"))
    db_session.add(printer)
    await db_session.flush()
    preview_printer_id = printer.id
    preview = PrinterPreview(
        printer_id=preview_printer_id,
        name="Klipper backup fixture",
        provider="moonraker",
        url="http://printer.local:7125",
        address="192.168.21.15",
        encrypted_key="fernet:test-ciphertext",
    )
    db_session.add(preview)
    folder = LibraryFolder(name="Backup library")
    db_session.add(folder)
    await db_session.flush()
    library_file = LibraryFile(
        folder_id=folder.id,
        filename="example.3mf",
        file_path="archive/library/example.3mf",
        file_type="3mf",
        file_size=15,
        file_metadata={"fixture": ["kept"]},
    )
    db_session.add(library_file)
    await db_session.flush()
    print_archive = PrintArchive(
        filename="example.3mf", file_path="archive/example.3mf", file_size=15, source_library_file_id=library_file.id
    )
    db_session.add(print_archive)
    await db_session.flush()
    folder.archive_id = print_archive.id
    await db_session.commit()
    archive_id, file_id, folder_id = print_archive.id, library_file.id, folder.id
    checked_at = datetime(2026, 2, 9, 8, 12, tzinfo=timezone.utc)
    async with test_engine.begin() as connection:
        await connection.execute(
            text("UPDATE warehouse_articles SET stock_checked_at = CAST(CAST(:value AS TEXT) AS TIMESTAMPTZ)"),
            {"value": checked_at.isoformat()},
        )

    zip_path, _ = await create_backup_zip(tmp_path)
    with zipfile.ZipFile(zip_path) as backup:
        portable_db = tmp_path / "portable.db"
        portable_db.write_bytes(backup.read("printops.db"))
    with closing(sqlite3.connect(portable_db)) as portable:
        assert portable.execute(
            "SELECT stock_checked_at FROM warehouse_articles WHERE stock_checked_at < '2026-02-09 09:00:00.000000'"
        ).fetchall() == [("2026-02-09 08:12:00.000000",)]
    await _import_sqlite_to_postgres(portable_db, settings.database_url)

    async with test_engine.connect() as connection:
        restored = await connection.execute(
            text(
                "SELECT a.id, f.id, d.id, f.file_metadata "
                "FROM print_archives a JOIN library_files f ON a.source_library_file_id = f.id "
                "JOIN library_folders d ON f.folder_id = d.id AND d.archive_id = a.id"
            )
        )
        assert restored.one() == (archive_id, file_id, folder_id, {"fixture": ["kept"]})
        previews = await connection.execute(
            text("SELECT printer_id, url, address, encrypted_key FROM printer_previews")
        )
        assert previews.one() == (
            preview_printer_id,
            "http://printer.local:7125",
            "192.168.21.15",
            "fernet:test-ciphertext",
        )
        provider = await connection.execute(
            text("SELECT provider FROM printers WHERE id=:id"), {"id": preview_printer_id}
        )
        assert provider.scalar_one() == "moonraker"
        equipment = await connection.execute(text("SELECT acquisition_date, acquisition_value FROM equipment"))
        assert equipment.one() == (acquired, Decimal("1234.56"))
        warehouse = await connection.execute(text("SELECT sale_price, stock_checked_at FROM warehouse_articles"))
        assert warehouse.one() == (2_000_001, checked_at)
        valid_links = await connection.execute(
            text(
                "SELECT conrelid::regclass::text, confrelid::regclass::text FROM pg_constraint "
                "WHERE contype = 'f' AND convalidated"
            )
        )
        assert {
            ("print_archives", "library_files"),
            ("library_files", "library_folders"),
            ("library_folders", "print_archives"),
        }.issubset(set(valid_links))


@pytest.mark.parametrize("prior_key", [None, b"prior-test-key"])
async def test_full_restore_reverts_key_when_database_import_fails(tmp_path, monkeypatch, prior_key):
    from backend.app.api.routes import settings as routes

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    monkeypatch.setattr(db_dialect, "is_sqlite", lambda: False)
    monkeypatch.setattr(database, "close_all_connections", AsyncMock())
    key = tmp_path / ".mfa_encryption_key"
    if prior_key is not None:
        key.write_bytes(prior_key)

    async def fail_import(*args):
        assert key.read_bytes() == b"backup-test-key"
        raise RuntimeError("simulated database import failure")

    monkeypatch.setattr(routes, "_import_sqlite_to_postgres", fail_import)
    with io.BytesIO() as upload:
        with zipfile.ZipFile(upload, "w") as archive:
            archive.writestr("printops.db", b"test fixture")
            archive.writestr(".mfa_encryption_key", b"backup-test-key")
        response = await restore_backup(file=UploadFile(upload, filename="backup.zip"))
    assert response.status_code == 500
    if prior_key is None:
        assert not key.exists()
    else:
        assert key.read_bytes() == prior_key


@pytest.mark.sqlite_only
async def test_cancelled_restore_keeps_database_and_key_in_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    monkeypatch.setattr(settings, "archive_dir", tmp_path / "archive")
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path / 'live.db'}")
    monkeypatch.setattr(database, "close_all_connections", AsyncMock())
    monkeypatch.setattr(database, "reinitialize_database", AsyncMock())
    monkeypatch.setattr(database, "init_db", AsyncMock())
    monkeypatch.setattr(auth_sessions, "handle_restored_sessions", AsyncMock())
    key = tmp_path / ".mfa_encryption_key"
    key.write_bytes(b"prior-test-key")
    backup_path = tmp_path / "backup.zip"
    backup_db = tmp_path / "fixture.db"
    with closing(sqlite3.connect(backup_db)) as source:
        source.execute("CREATE TABLE restored_sample (value TEXT)")
        source.execute("INSERT INTO restored_sample VALUES ('new')")
        source.commit()
    with zipfile.ZipFile(backup_path, "w") as backup:
        backup.write(backup_db, "printops.db")
        backup.writestr(".mfa_encryption_key", b"backup-test-key")

    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_copy = full_backup_files.copy_sqlite

    def wait_for_cancel(source, target):
        loop.call_soon_threadsafe(started.set)
        if not release.wait(10):
            raise RuntimeError("Test did not release the SQLite worker")
        original_copy(source, target)

    monkeypatch.setattr(full_backup_files, "copy_sqlite", wait_for_cancel)
    with backup_path.open("rb") as upload:
        task = asyncio.create_task(restore_backup(file=UploadFile(upload, filename="backup.zip")))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
            with pytest.raises(HTTPException) as conflict:
                await asyncio.wait_for(create_backup_zip(tmp_path), timeout=1)
            assert conflict.value.status_code == 409
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert key.read_bytes() == b"backup-test-key"
    with closing(sqlite3.connect(tmp_path / "live.db")) as restored:
        assert restored.execute("SELECT value FROM restored_sample").fetchone() == ("new",)


@pytest.mark.parametrize(
    "amount, unit_price",
    [
        (Decimal("1234567890123456.78"), Decimal("1")),
        (Decimal("1.00"), Decimal("123456789012.12346")),
    ],
)
async def test_portable_backup_preserves_previous_archive_if_decimal_would_round(
    tmp_path, db_session, test_engine, monkeypatch, amount, unit_price
):
    if is_sqlite():
        pytest.skip("Requires isolated PostgreSQL")
    from backend.app.models.business_profile import BusinessProfile
    from backend.app.models.commercial_document import CommercialDocument, CommercialDocumentLine

    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    monkeypatch.setattr(settings, "archive_dir", tmp_path / "archive")
    previous = tmp_path / "printops-backup-previous.zip"
    previous.write_bytes(b"previous backup fixture")
    profile = BusinessProfile(
        name="Backup fixture", legal_name="Backup fixture", country_code="DE", default_currency="EUR"
    )
    db_session.add(profile)
    await db_session.flush()
    db_session.add(
        CommercialDocument(
            document_type="invoice",
            business_profile_id=profile.id,
            language="de",
            currency="EUR",
            total_amount=amount,
            lines=[
                CommercialDocumentLine(
                    position=1,
                    description="Precision fixture",
                    quantity=Decimal("1"),
                    unit_code="C62",
                    unit_price=unit_price,
                    net_amount=amount,
                    tax_category_code="S",
                    tax_rate=Decimal("19"),
                )
            ],
        )
    )
    await db_session.commit()

    with pytest.raises(ValueError, match="decimal value cannot be preserved"):
        await create_backup_zip(tmp_path)
    assert list(tmp_path.glob("*.zip")) == [previous]
    assert previous.read_bytes() == b"previous backup fixture"


@pytest.mark.usefixtures("setup_completed_without_auth")
async def test_saved_backup_route_passes_an_open_file_through_restore_guard(async_client, tmp_path, monkeypatch):
    from backend.app.api.routes import settings as routes
    from backend.app.core.restore_api_guard import pause_api_requests
    from backend.app.services.local_backup import local_backup_service

    filename = "printops-backup-20261130-010101.zip"
    path = tmp_path / filename
    path.write_bytes(b"saved backup fixture")
    monkeypatch.setattr(local_backup_service, "_load_settings", AsyncMock(return_value={"path": str(tmp_path)}))

    async def verify_upload(upload):
        assert upload.filename == filename
        assert upload.file.name == str(path)
        async with pause_api_requests():
            assert await upload.read() == b"saved backup fixture"
        return {"success": True}

    monkeypatch.setattr(routes, "_restore_full_backup", verify_upload)
    response = await async_client.post(f"{settings.api_prefix}/local-backup/backups/{filename}/restore")
    assert response.status_code == 200, response.text
    assert response.json() == {"success": True}


@pytest.mark.sqlite_only
async def test_restore_keeps_sent_provider_attempts_observable_and_resolvable(tmp_path, monkeypatch):
    """A restored attempt that already left the start window must stay closable.

    Restore drops every profile approval. Before the fix it also cleared the
    revoked flag of the attempts that had been sent, so they matched neither
    ``approved == profile_sha`` nor ``approval_revoked``: reconciliation and the
    manual clarification rejected them, while ``active_for_printer`` kept
    answering 409 ``dispatch_active`` - the printer stayed blocked forever.
    """
    from uuid import uuid4

    import httpx
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.models.provider_dispatch import DispatchPhase, ProviderDispatchAttempt
    from backend.app.models.user import User
    from backend.app.services.provider_dispatch_state import (
        active_for_printer,
        cancel_pending_raw_item,
        matches_reconciliation_profile,
        open_start_window,
    )
    from backend.app.services.provider_raw_gcode_dispatch import resolve_uncertain_raw_job
    from backend.app.services.raw_gcode_compatibility import StoredRawGcodePrinterProfile

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    source = data_dir / "printops.db"
    url = f"sqlite+aiosqlite:///{source}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "base_dir", data_dir)
    monkeypatch.setattr(settings, "archive_dir", tmp_path / "archives")
    engine = database._create_engine(url)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "reinitialize_database", AsyncMock())
    monkeypatch.setattr(database, "init_db", AsyncMock())
    monkeypatch.setattr(auth_sessions, "handle_restored_sessions", AsyncMock())
    database.load_all_models()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    profile = StoredRawGcodePrinterProfile(
        name="Klipper fixture", printer_model="Sample", nozzle_mm=0.4, binding_id=uuid4()
    )
    observed_window = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)

    async def simulate(request):
        assert request.url.path == "/printer/objects/query"
        return httpx.Response(
            200,
            json={
                "result": {
                    "status": {
                        "webhooks": {"state": "ready"},
                        "virtual_sdcard": {"is_active": False},
                        "print_stats": {"state": "standby", "filename": ""},
                    }
                }
            },
        )

    try:
        async with engine.begin() as connection:
            await connection.run_sync(database.Base.metadata.create_all)
        async with sessions() as db:
            operator = User(username="restore-operator", role="admin")
            db.add(operator)
            await db.flush()
            # One device per attempt: the unique index allows a single active
            # attempt per printer, and each attempt reserves its own device.
            staged = {}
            for phase, name, address, suffix in (
                (DispatchPhase.UNKNOWN, "Restore sent fixture", "192.168.21.15", "sent"),
                (DispatchPhase.UPLOADED, "Restore unsent fixture", "192.168.21.16", "unsent"),
            ):
                printer = MoonrakerPrinter(**moonraker_identity_fields(name))
                db.add(printer)
                await db.flush()
                db.add(
                    PrinterPreview(
                        printer_id=printer.id,
                        name=name,
                        provider="moonraker",
                        url=f"http://restore-{suffix}.local:7125",
                        address=address,
                        raw_gcode_profile=profile.model_dump(mode="json"),
                        approved_dispatch_profile_sha256=profile.sha256,
                    )
                )
                item = PrintQueueItem(
                    printer_id=printer.id,
                    created_by_id=operator.id,
                    manual_start=True,
                    raw_gcode_binding={
                        "printer_id": printer.id,
                        "source_sha256": ("9" if suffix == "sent" else "8") * 64,
                        "profile_sha256": profile.sha256,
                    },
                )
                db.add(item)
                await db.flush()
                attempt_id = uuid4().hex
                db.add(
                    ProviderDispatchAttempt(
                        id=attempt_id,
                        queue_id=item.id,
                        printer_id=printer.id,
                        archive_id=item.id,
                        owner_id=operator.id,
                        provider="moonraker",
                        profile_sha256=profile.sha256,
                        source_sha256=item.raw_gcode_binding["source_sha256"],
                        remote_path=f"printops-{attempt_id}.gcode",
                        phase=phase,
                        reserved_at=observed_window,
                        start_window_at=observed_window if phase is DispatchPhase.UNKNOWN else None,
                    )
                )
                staged[suffix] = (printer.id, item.id, attempt_id)
            await db.commit()
            operator_id = operator.id

        backup_path, _ = await create_backup_zip(tmp_path)
        with backup_path.open("rb") as backup:
            restored = await restore_backup(file=UploadFile(backup, filename=backup_path.name))
        assert restored["success"] is True

        sent_printer_id, sent_queue_id, sent_id = staged["sent"]
        unsent_printer_id, unsent_queue_id, unsent_id = staged["unsent"]
        async with sessions() as db:
            preview = await db.scalar(select(PrinterPreview).where(PrinterPreview.printer_id == sent_printer_id))
            assert preview.approved_dispatch_profile_sha256 is None
            sent = await db.get(ProviderDispatchAttempt, sent_id)
            unsent = await db.get(ProviderDispatchAttempt, unsent_id)
            assert sent.approval_revoked is True and unsent.approval_revoked is True
            # Sent attempt: observable and clarifiable without a fresh approval.
            assert matches_reconciliation_profile(preview, sent)
            # Never sent: still held back from opening a start window.
            assert not await open_start_window(db, unsent_id)
            assert await active_for_printer(db, unsent_printer_id)

        async with httpx.AsyncClient(transport=httpx.MockTransport(simulate), trust_env=False) as client:
            assert (
                await resolve_uncertain_raw_job(
                    sessions,
                    client,
                    queue_id=sent_queue_id,
                    printer_id=sent_printer_id,
                    operator_id=operator_id,
                    reason="Restored backup; the job never reappeared on the device.",
                )
                == sent_id
            )

        async with sessions() as db:
            assert (await db.get(ProviderDispatchAttempt, sent_id)).phase == DispatchPhase.RESOLVED
            # The sent attempt no longer blocks its device ...
            assert not await active_for_printer(db, sent_printer_id)
            assert await active_for_printer(db, unsent_printer_id)
            # ... and the never-sent one is freed by the usual unsent path.
            assert await cancel_pending_raw_item(db, unsent_queue_id)
        async with sessions() as db:
            assert (await db.get(ProviderDispatchAttempt, unsent_id)).phase == DispatchPhase.NOT_STARTED
            assert not await active_for_printer(db, unsent_printer_id)
    finally:
        await engine.dispose()
