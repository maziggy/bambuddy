"""Exact-layout previews must not create files, archives, or slice jobs."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx
import pytest
from fastapi import Request
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import ClientDisconnect

from backend.app.api.routes import library as library_routes
from backend.app.api.routes.archives import preview_archive_geometry
from backend.app.core.printer_scope import ALL_PRINTERS
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.schemas.slicer import SliceRequest
from backend.app.services import geometry_preview
from backend.app.services.geometry_preview import geometry_preview_cache
from backend.app.services.slice_dispatch import slice_dispatch
from backend.tests.integration.test_library_slice_api import (
    _install_mock_sidecar,
    _is_slice_post,
    _make_rotatable_3mf,
    slice_test_setup,
)


@functools.cache
def _output() -> bytes:
    # Built once: a zip carries the time it was written, so two builds either
    # side of a 2-second boundary differ in their bytes and nothing else.
    return _make_rotatable_3mf()


@pytest.fixture(autouse=True)
def empty_preview_cache():
    geometry_preview_cache.clear()
    yield
    geometry_preview_cache.clear()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_library_geometry_preview_returns_output_without_persisting(
    async_client: AsyncClient, db_session, slice_test_setup, monkeypatch
):
    model = _output()
    path = slice_test_setup["tmp_path"] / "library" / "files" / "preview.3mf"
    source = LibraryFile(
        filename="preview.3mf",
        file_path=str(path.relative_to(slice_test_setup["tmp_path"])),
        file_type="3mf",
        file_size=len(model),
    )
    path.write_bytes(model)
    db_session.add(source)
    await db_session.commit()
    await db_session.refresh(source)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if not _is_slice_post(request):
            return httpx.Response(404)
        calls += 1
        return httpx.Response(
            200,
            content=_output(),
            headers={"x-print-time-seconds": "0", "x-filament-used-g": "0", "x-filament-used-mm": "0"},
        )

    _install_mock_sidecar(handler)
    body = {
        "printer_preset_id": slice_test_setup["printer_id"],
        "process_preset_id": slice_test_setup["process_id"],
        "filament_preset_id": slice_test_setup["filament_id"],
        "auto_arrange": True,
        "object_rotations": [{"instance_index": 0, "translate_x_mm": 10, "translate_y_mm": -4}],
    }
    loop_thread = threading.get_ident()
    read_threads: list[int] = []
    digest_threads: list[int] = []
    real_read_bytes = Path.read_bytes
    real_sha256 = hashlib.sha256

    def record_source_read(candidate: Path) -> bytes:
        if candidate == path:
            read_threads.append(threading.get_ident())
        return real_read_bytes(candidate)

    def record_digest(*args, **kwargs):
        digest_threads.append(threading.get_ident())
        return real_sha256(*args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", record_source_read)
    monkeypatch.setattr(geometry_preview, "hashlib", SimpleNamespace(sha256=record_digest))

    before_rows = (await db_session.execute(select(func.count(LibraryFile.id)))).scalar_one()
    before_jobs = set(slice_dispatch._jobs)
    first = await async_client.post(f"/api/v1/library/files/{source.id}/geometry-preview", json=body)
    assert first.status_code == 200, first.text
    assert first.headers["x-geometry-preview-cache"] == "miss"
    assert first.content == _output()
    assert first.headers["content-type"].startswith("application/vnd.ms-package.3dmanufacturing-3dmodel")

    second = await async_client.post(f"/api/v1/library/files/{source.id}/geometry-preview", json=body)
    assert second.status_code == 200
    assert second.headers["x-geometry-preview-cache"] == "miss"
    body["object_rotations"][0]["translate_x_mm"] = 11
    changed = await async_client.post(f"/api/v1/library/files/{source.id}/geometry-preview", json=body)
    assert changed.headers["x-geometry-preview-cache"] == "miss"
    assert calls == 3
    assert (await db_session.execute(select(func.count(LibraryFile.id)))).scalar_one() == before_rows
    assert set(slice_dispatch._jobs) == before_jobs
    for threads in (read_threads, digest_threads):
        assert len(threads) == 3
        assert loop_thread not in threads, "preview source I/O ran on the event loop"
    assert path.read_bytes() == model


@pytest.mark.asyncio
@pytest.mark.integration
async def test_archive_geometry_preview_uses_source_without_persisting_or_retaining_output(
    async_client: AsyncClient, db_session, slice_test_setup, archive_factory, printer_factory, monkeypatch
):
    archive_dir = slice_test_setup["tmp_path"] / "archives" / "preview"
    archive_dir.mkdir(parents=True, exist_ok=True)
    model = _output()
    path = archive_dir / "project.3mf"
    path.write_bytes(model)
    printer = await printer_factory()
    source = await archive_factory(
        printer.id,
        filename="project.3mf",
        file_path=str(path.relative_to(slice_test_setup["tmp_path"])),
        with_run=False,
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if not _is_slice_post(request):
            return httpx.Response(404)
        calls += 1
        return httpx.Response(
            200,
            content=_output(),
            headers={"x-print-time-seconds": "0", "x-filament-used-g": "0", "x-filament-used-mm": "0"},
        )

    _install_mock_sidecar(handler)

    # Exercise the real source path through the HTTP route and prove all of its
    # blocking filesystem/hash work runs outside this event loop's thread.
    loop_thread = threading.get_ident()
    source_resolves: list[int] = []
    source_exists_checks: list[int] = []
    source_reads: list[int] = []
    source_digests: list[int] = []
    real_resolve = Path.resolve
    real_exists = Path.exists
    real_read_bytes = Path.read_bytes
    real_sha256 = hashlib.sha256

    def record_resolve(candidate: Path, *args, **kwargs) -> Path:
        if candidate == path:
            source_resolves.append(threading.get_ident())
        return real_resolve(candidate, *args, **kwargs)

    def record_exists(candidate: Path) -> bool:
        if candidate == path:
            source_exists_checks.append(threading.get_ident())
        return real_exists(candidate)

    def record_read_bytes(candidate: Path) -> bytes:
        if candidate == path:
            source_reads.append(threading.get_ident())
        return real_read_bytes(candidate)

    def record_sha256(*args, **kwargs):
        source_digests.append(threading.get_ident())
        return real_sha256(*args, **kwargs)

    monkeypatch.setattr(Path, "resolve", record_resolve)
    monkeypatch.setattr(Path, "exists", record_exists)
    monkeypatch.setattr(Path, "read_bytes", record_read_bytes)
    monkeypatch.setattr(geometry_preview, "hashlib", SimpleNamespace(sha256=record_sha256))

    body = {
        "printer_preset_id": slice_test_setup["printer_id"],
        "process_preset_id": slice_test_setup["process_id"],
        "filament_preset_id": slice_test_setup["filament_id"],
        "auto_orient": True,
    }
    before_rows = (await db_session.execute(select(func.count(PrintArchive.id)))).scalar_one()
    before_jobs = set(slice_dispatch._jobs)
    first = await async_client.post(f"/api/v1/archives/{source.id}/geometry-preview", json=body)
    assert first.status_code == 200, first.text
    assert first.headers["x-geometry-preview-cache"] == "miss"
    assert first.content == _output()

    second = await async_client.post(f"/api/v1/archives/{source.id}/geometry-preview", json=body)
    assert second.status_code == 200
    assert second.headers["x-geometry-preview-cache"] == "miss"
    assert calls == 2
    assert (await db_session.execute(select(func.count(PrintArchive.id)))).scalar_one() == before_rows
    assert set(slice_dispatch._jobs) == before_jobs
    for operation, thread_ids in (
        ("resolve", source_resolves),
        ("exists", source_exists_checks),
        ("read", source_reads),
        ("sha256", source_digests),
    ):
        assert len(thread_ids) == 2, f"expected both requests to {operation} the real source"
        assert all(thread_id != loop_thread for thread_id in thread_ids), f"{operation} ran on the event loop"
    assert path.read_bytes() == model


async def _wait_for_pending_preview(*, waiters: int) -> None:
    async def ready() -> None:
        while not any(
            key != "block-archive-previews" and job.waiters == waiters
            for key, job in geometry_preview_cache._pending.items()
        ):
            await asyncio.sleep(0)

    await asyncio.wait_for(ready(), timeout=1)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_archive_preview_survives_first_waiter_disconnect_and_session_cleanup(
    async_client: AsyncClient,
    test_engine,
    db_session,
    slice_test_setup,
    archive_factory,
    printer_factory,
    monkeypatch,
):
    """A coalesced computation must not retain its first request's ORM row.

    The first caller owns the shared computation. Its disconnect rolls back and
    closes that request's session while the second caller is still waiting, so
    the eventual compute must use the printer id captured before queueing.
    """
    archive_dir = slice_test_setup["tmp_path"] / "archives" / "preview"
    archive_dir.mkdir(parents=True, exist_ok=True)
    path = archive_dir / "project.3mf"
    path.write_bytes(_output())
    printer = await printer_factory()
    source = await archive_factory(
        printer.id,
        filename="project.3mf",
        file_path=str(path.relative_to(slice_test_setup["tmp_path"])),
        with_run=False,
    )
    body = SliceRequest(
        printer_preset_id=slice_test_setup["printer_id"],
        process_preset_id=slice_test_setup["process_id"],
        filament_preset_id=slice_test_setup["filament_id"],
        auto_orient=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if not _is_slice_post(request):
            return httpx.Response(404)
        return httpx.Response(
            200,
            content=_output(),
            headers={"x-print-time-seconds": "0", "x-filament-used-g": "0", "x-filament-used-mm": "0"},
        )

    _install_mock_sidecar(handler)
    target_printer_ids: list[int | None] = []
    real_run_slicer = library_routes._run_slicer_with_fallback

    async def record_target_printer(*args, **kwargs):
        target_printer_ids.append(kwargs["target_printer_id"])
        return await real_run_slicer(*args, **kwargs)

    monkeypatch.setattr(library_routes, "_run_slicer_with_fallback", record_target_printer)
    request_sessions = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    disconnected = asyncio.Event()
    second_receive_started = asyncio.Event()

    def http_request(disconnect: asyncio.Event | None = None) -> Request:
        async def receive():
            if disconnect is None:
                second_receive_started.set()
                await asyncio.Event().wait()
            else:
                await disconnect.wait()
            return {"type": "http.disconnect"}

        return Request({"type": "http", "method": "POST", "headers": []}, receive)

    async def call_route(http_request: Request):
        # Mirror the request-scoped get_db cleanup, including the rollback that
        # expires ORM attributes when the disconnected request unwinds.
        async with request_sessions() as request_db:
            try:
                response = await preview_archive_geometry(
                    source.id,
                    body,
                    http_request,
                    request_db,
                    current_user=None,
                    printer_scope=ALL_PRINTERS,
                    actor=None,
                )
            except BaseException:
                await request_db.rollback()
                raise
            await request_db.commit()
            return response

    blocker_started = asyncio.Event()
    release_blocker = asyncio.Event()

    async def block_run_gate(owned_db: AsyncSession) -> bytes:
        blocker_started.set()
        await release_blocker.wait()
        return b"blocker"

    blocker = asyncio.create_task(geometry_preview_cache.get_or_compute("block-archive-previews", block_run_gate))
    await blocker_started.wait()
    first = asyncio.create_task(call_route(http_request(disconnected)))
    await _wait_for_pending_preview(waiters=1)
    second = asyncio.create_task(call_route(http_request()))
    await _wait_for_pending_preview(waiters=2)
    await second_receive_started.wait()

    try:
        assert target_printer_ids == []  # Both identical requests are serialized behind the blocker.
        disconnected.set()
        with pytest.raises(ClientDisconnect):
            await first
        # ``call_route`` has now rolled back and closed the first request's
        # session, but its closure remains in use by the surviving waiter.
        assert not second.done()
        assert target_printer_ids == []

        release_blocker.set()
        assert await blocker == (b"blocker", False)
        response = await second
        assert response.status_code == 200
        assert response.body == _output()
        assert response.headers["x-geometry-preview-cache"] == "hit"
        assert target_printer_ids == [printer.id]
    finally:
        release_blocker.set()
        for task in (first, second, blocker):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, blocker, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_library_preview_accepts_absolute_external_source_path(
    async_client: AsyncClient, db_session, slice_test_setup
):
    model = _output()
    external_dir = slice_test_setup["tmp_path"] / "linked-external"
    external_dir.mkdir()
    path = external_dir / "external.3mf"
    path.write_bytes(model)
    source = LibraryFile(
        filename="external.3mf",
        file_path=str(path),
        file_type="3mf",
        file_size=len(model),
        is_external=True,
    )
    db_session.add(source)
    await db_session.commit()
    await db_session.refresh(source)

    def handler(request: httpx.Request) -> httpx.Response:
        if not _is_slice_post(request):
            return httpx.Response(404)
        return httpx.Response(
            200,
            content=_output(),
            headers={"x-print-time-seconds": "0", "x-filament-used-g": "0", "x-filament-used-mm": "0"},
        )

    _install_mock_sidecar(handler)
    response = await async_client.post(
        f"/api/v1/library/files/{source.id}/geometry-preview",
        json={
            "printer_preset_id": slice_test_setup["printer_id"],
            "process_preset_id": slice_test_setup["process_id"],
            "filament_preset_id": slice_test_setup["filament_id"],
            "auto_orient": True,
        },
    )
    assert response.status_code == 200, response.text
    assert response.content == _output()
    assert path.read_bytes() == model


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("source_kind", ["library", "archive"])
async def test_preview_rejects_source_paths_outside_base_directory(
    async_client: AsyncClient, db_session, slice_test_setup, archive_factory, printer_factory, source_kind: str
):
    if source_kind == "library":
        source = LibraryFile(filename="escape.3mf", file_path="../escape.3mf", file_type="3mf", file_size=1)
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)
        endpoint = f"/api/v1/library/files/{source.id}/geometry-preview"
    else:
        printer = await printer_factory()
        archive = await archive_factory(
            printer.id,
            filename="escape.3mf",
            file_path="../escape.3mf",
            source_3mf_path=None,
            with_run=False,
        )
        endpoint = f"/api/v1/archives/{archive.id}/geometry-preview"

    response = await async_client.post(
        endpoint,
        json={
            "printer_preset_id": slice_test_setup["printer_id"],
            "process_preset_id": slice_test_setup["process_id"],
            "filament_preset_id": slice_test_setup["filament_id"],
            "auto_orient": True,
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid path in upload"


@pytest.mark.asyncio
async def test_preview_helper_cancels_waiter_on_asgi_disconnect():
    from backend.app.api.routes.library import _await_preview_or_disconnect

    async def disconnected():
        return {"type": "http.disconnect"}

    request = cast(Request, SimpleNamespace(receive=disconnected))
    pending = asyncio.create_task(asyncio.Event().wait())
    with pytest.raises(ClientDisconnect):
        await _await_preview_or_disconnect(request, pending)
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert pending.cancelled()


@pytest.mark.asyncio
async def test_preview_helper_returns_completed_computation():
    from backend.app.api.routes.library import _await_preview_or_disconnect

    async def unused_listener():
        await asyncio.Event().wait()

    request = cast(Request, SimpleNamespace(receive=unused_listener))

    async def result():
        return b"actual preview", False

    assert await _await_preview_or_disconnect(request, result()) == (b"actual preview", False)
