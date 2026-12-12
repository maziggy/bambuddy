"""Exact-layout previews must not create files, archives, or slice jobs."""

from __future__ import annotations

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.services.geometry_preview import geometry_preview_cache
from backend.app.services.slice_dispatch import slice_dispatch
from backend.tests.integration.test_library_slice_api import (
    _install_mock_sidecar,
    _is_slice_post,
    _make_rotatable_3mf,
    slice_test_setup,
)


def _output() -> bytes:
    return _make_rotatable_3mf()


@pytest.fixture(autouse=True)
def empty_preview_cache():
    geometry_preview_cache.clear()
    yield
    geometry_preview_cache.clear()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_library_geometry_preview_returns_output_without_persisting(
    async_client: AsyncClient, db_session, slice_test_setup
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
    assert path.read_bytes() == model


@pytest.mark.asyncio
@pytest.mark.integration
async def test_archive_geometry_preview_uses_source_without_persisting_or_retaining_output(
    async_client: AsyncClient, db_session, slice_test_setup, archive_factory, printer_factory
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
