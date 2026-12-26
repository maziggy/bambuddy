"""A print file with no 3D model is refused before it reaches the slicer (#4065).

Bambu Studio's print files, and those downloaded from a printer, keep the
plate G-code but empty ``3D/3dmodel.model``. The sidecar answered "the
supplied file couldn't be read because it's empty", so an archive without a
source project failed with a message that pointed nowhere.
"""

from __future__ import annotations

import io
import zipfile

import httpx
import pytest
from httpx import AsyncClient

from backend.app.models.library import LibraryFile
from backend.app.utils.threemf_tools import (
    PRINTED_3MF_WITHOUT_MODEL_DETAIL,
    PRINTED_ARCHIVE_WITHOUT_MODEL_DETAIL,
    printed_3mf_without_model,
)
from backend.tests.integration.test_library_slice_api import (
    _install_mock_sidecar,
    _is_slice_post,
    _make_rotatable_3mf,
    slice_test_setup,  # noqa: F401 -- fixture
)

# What Studio writes into a print file: metadata, no objects, empty build.
_EMPTY_MODEL = (
    '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
    '<metadata name="Application">BambuStudio-02.05.00.66</metadata>'
    "<resources>\n </resources>\n <build/>\n</model>"
)
_MESH_MODEL = (
    '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
    '<object id="1" type="model"><mesh><vertices><vertex x="0" y="0" z="0"/></vertices>'
    '</mesh></object></resources><build><item objectid="1"/></build></model>'
)


def _zip(entries: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _printed(model: str = _EMPTY_MODEL) -> bytes:
    return _zip({"3D/3dmodel.model": model, "Metadata/plate_1.gcode": b"G28\n"})


class TestDetection:
    def test_a_print_file_without_a_mesh(self):
        assert printed_3mf_without_model(_printed()) is True

    def test_a_print_file_that_kept_its_mesh(self):
        assert printed_3mf_without_model(_printed(_MESH_MODEL)) is False

    def test_a_mesh_in_a_sub_model_counts(self):
        blob = _zip(
            {
                "3D/3dmodel.model": _EMPTY_MODEL,
                "3D/Objects/object_1.model": _MESH_MODEL,
                "Metadata/plate_1.gcode": b"G28\n",
            }
        )
        assert printed_3mf_without_model(blob) is False

    def test_an_unsliced_file_is_never_called_printed(self):
        assert printed_3mf_without_model(_zip({"3D/3dmodel.model": _EMPTY_MODEL})) is False

    def test_not_a_zip(self):
        assert printed_3mf_without_model(b"solid Cube\nendsolid\n") is False


def _body(setup) -> dict:
    return {
        "printer_preset_id": setup["printer_id"],
        "process_preset_id": setup["process_id"],
        "filament_preset_id": setup["filament_id"],
    }


def _recording_sidecar() -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if _is_slice_post(request):
            calls.append(request)
        return httpx.Response(
            200,
            content=_make_rotatable_3mf(),
            headers={"x-print-time-seconds": "0", "x-filament-used-g": "0", "x-filament-used-mm": "0"},
        )

    _install_mock_sidecar(handler)
    return calls


async def _archive(setup, archive_factory, printer_factory, *, source: bytes | None = None):
    tmp = setup["tmp_path"]
    folder = tmp / "archives" / "printed"
    folder.mkdir(parents=True, exist_ok=True)
    printed = folder / "Cube.gcode.3mf"
    printed.write_bytes(_printed())
    source_rel = None
    if source is not None:
        src = folder / "Cube.3mf"
        src.write_bytes(source)
        source_rel = str(src.relative_to(tmp))
    printer = await printer_factory()
    return await archive_factory(
        printer.id,
        filename="Cube.gcode.3mf",
        file_path=str(printed.relative_to(tmp)),
        source_3mf_path=source_rel,
        with_run=False,
    )


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("endpoint", ["slice", "geometry-preview"])
async def test_archive_without_source_is_refused_before_the_slicer(
    async_client: AsyncClient, slice_test_setup, archive_factory, printer_factory, endpoint
):
    calls = _recording_sidecar()
    archive = await _archive(slice_test_setup, archive_factory, printer_factory)

    body = _body(slice_test_setup) | ({"auto_orient": True} if endpoint == "geometry-preview" else {})
    response = await async_client.post(f"/api/v1/archives/{archive.id}/{endpoint}", json=body)

    assert response.status_code == 400
    assert response.json()["detail"] == PRINTED_ARCHIVE_WITHOUT_MODEL_DETAIL
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_archive_with_a_source_still_slices_it(
    async_client: AsyncClient, slice_test_setup, archive_factory, printer_factory
):
    _recording_sidecar()
    archive = await _archive(slice_test_setup, archive_factory, printer_factory, source=_make_rotatable_3mf())

    response = await async_client.post(f"/api/v1/archives/{archive.id}/slice", json=_body(slice_test_setup))

    assert response.status_code == 202, response.text


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("endpoint", ["slice", "geometry-preview"])
async def test_library_print_file_without_model_is_refused(
    async_client: AsyncClient, db_session, slice_test_setup, endpoint
):
    calls = _recording_sidecar()
    tmp = slice_test_setup["tmp_path"]
    path = tmp / "library" / "files" / "Cube.gcode.3mf"
    path.write_bytes(_printed())
    lib = LibraryFile(
        filename="Cube.gcode.3mf",
        file_path=str(path.relative_to(tmp)),
        file_type="3mf",
        file_size=path.stat().st_size,
    )
    db_session.add(lib)
    await db_session.commit()
    await db_session.refresh(lib)

    body = _body(slice_test_setup) | ({"auto_orient": True} if endpoint == "geometry-preview" else {})
    response = await async_client.post(f"/api/v1/library/files/{lib.id}/{endpoint}", json=body)

    assert response.status_code == 400
    assert response.json()["detail"] == PRINTED_3MF_WITHOUT_MODEL_DETAIL
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("kind", ["library", "archive"])
async def test_the_thumbnail_step_is_given_the_sliced_source(
    async_client: AsyncClient, db_session, slice_test_setup, archive_factory, printer_factory, monkeypatch, kind
):
    """The plate image check compares colours with the source, so it has to get it."""
    from backend.app.api.routes import library as library_route
    from backend.tests.integration.test_library_slice_api import _wait_for_job

    seen: list[bytes | None] = []
    real = library_route.inject_plate_thumbnails_if_missing

    def record(content, *, replace_existing=False, source_bytes=None):
        seen.append(source_bytes)
        return real(content, replace_existing=replace_existing, source_bytes=source_bytes)

    monkeypatch.setattr(library_route, "inject_plate_thumbnails_if_missing", record)
    monkeypatch.setattr(library_route.app_settings, "archive_dir", slice_test_setup["tmp_path"] / "archive")
    _recording_sidecar()
    model = _make_rotatable_3mf()

    if kind == "archive":
        archive = await _archive(slice_test_setup, archive_factory, printer_factory, source=model)
        url = f"/api/v1/archives/{archive.id}/slice"
    else:
        tmp = slice_test_setup["tmp_path"]
        path = tmp / "library" / "files" / "Cube.3mf"
        path.write_bytes(model)
        lib = LibraryFile(
            filename="Cube.3mf", file_path=str(path.relative_to(tmp)), file_type="3mf", file_size=len(model)
        )
        db_session.add(lib)
        await db_session.commit()
        await db_session.refresh(lib)
        url = f"/api/v1/library/files/{lib.id}/slice"

    response = await async_client.post(url, json=_body(slice_test_setup))
    final = await _wait_for_job(async_client, response.json()["job_id"])
    assert final["status"] == "completed", final.get("error_detail", final)
    assert seen == [model]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("kind", ["library", "archive"])
async def test_the_model_check_runs_off_the_event_loop(
    async_client: AsyncClient, db_session, slice_test_setup, archive_factory, printer_factory, monkeypatch, kind
):
    """It can inflate a large object model; on the loop that stalls every request (#3135)."""
    import threading

    from backend.app.api.routes import archives as archive_route, library as library_route

    loop_thread = threading.get_ident()
    threads: list[int] = []

    def record(model_bytes):
        threads.append(threading.get_ident())
        return printed_3mf_without_model(model_bytes)

    module = archive_route if kind == "archive" else library_route
    monkeypatch.setattr(module, "printed_3mf_without_model", record)
    _recording_sidecar()

    if kind == "archive":
        archive = await _archive(slice_test_setup, archive_factory, printer_factory)
        url = f"/api/v1/archives/{archive.id}/slice"
    else:
        tmp = slice_test_setup["tmp_path"]
        path = tmp / "library" / "files" / "Cube.gcode.3mf"
        path.write_bytes(_printed())
        lib = LibraryFile(filename="Cube.gcode.3mf", file_path=str(path.relative_to(tmp)), file_type="3mf", file_size=1)
        db_session.add(lib)
        await db_session.commit()
        await db_session.refresh(lib)
        url = f"/api/v1/library/files/{lib.id}/slice"

    response = await async_client.post(url, json=_body(slice_test_setup))
    assert response.status_code == 400
    assert threads and loop_thread not in threads
