"""Plates and filament requirements list a plate's mixed filaments apart (#3901).

A mix is printed from the physical filaments, so it never joins the
``filaments`` lists that AMS matching, force-color-match and usage work from.
It is listed separately as ``mixed_filaments``, per plate.
"""

import io
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.tests.unit.test_mixed_filaments_3901 import NO_MIXES, PROJECT, SLICE_INFO

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

MIX_9 = {"slot_id": 9, "type": "PLA", "color": "#373737", "components": [1, 5], "ratios": [0.1, 0.9], "gradient": None}


def _3mf(slice_info: str = SLICE_INFO) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/slice_info.config", slice_info)
        zf.writestr("Metadata/project_settings.config", json.dumps(PROJECT))
        zf.writestr("Metadata/plate_1.gcode", "; plate 1")
        if slice_info is SLICE_INFO:
            zf.writestr("Metadata/plate_2.gcode", "; plate 2")
    return buf.getvalue()


@pytest.fixture
def base_dir(monkeypatch, tmp_path) -> Path:
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "base_dir", tmp_path)
    return tmp_path


def _assert_plates(response):
    assert response.status_code == 200, response.text
    plates = {p["index"]: p for p in response.json()["plates"]}
    assert [m["slot_id"] for m in plates[1]["mixed_filaments"]] == [6, 9]
    assert [m["slot_id"] for m in plates[2]["mixed_filaments"]] == [9]
    assert [f["slot_id"] for f in plates[1]["filaments"]] == [1, 2, 3, 5]


async def _archive(archive_factory, printer_factory, base_dir, data: bytes):
    (base_dir / "mixed.3mf").write_bytes(data)
    printer = await printer_factory()
    return await archive_factory(printer.id, filename="mixed.3mf", file_path="mixed.3mf")


async def _library_file(db_session, base_dir, data: bytes):
    from backend.app.models.library import LibraryFile

    path = base_dir / "mixed.3mf"
    path.write_bytes(data)
    lib_file = LibraryFile(filename="mixed.3mf", file_path=str(path), file_type="3mf", file_size=1)
    db_session.add(lib_file)
    await db_session.commit()
    return lib_file


async def test_archive_plates_list_mixes_per_plate(async_client, archive_factory, printer_factory, base_dir):
    archive = await _archive(archive_factory, printer_factory, base_dir, _3mf())

    _assert_plates(await async_client.get(f"/api/v1/archives/{archive.id}/plates"))


async def test_library_plates_list_mixes_per_plate(async_client, db_session, base_dir):
    lib_file = await _library_file(db_session, base_dir, _3mf())

    _assert_plates(await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates"))


async def test_printer_file_plates_list_mixes_per_plate(async_client, printer_factory):
    printer = await printer_factory()

    with patch("backend.app.api.routes.printers._download_printer_file_bytes", AsyncMock(return_value=_3mf())):
        response = await async_client.get(
            f"/api/v1/printers/{printer.id}/files/plates", params={"path": "/cache/mixed.3mf"}
        )

    _assert_plates(response)


async def test_archive_requirements_stay_physical(async_client, archive_factory, printer_factory, base_dir):
    archive = await _archive(archive_factory, printer_factory, base_dir, _3mf())

    response = await async_client.get(f"/api/v1/archives/{archive.id}/filament-requirements", params={"plate_id": 1})

    assert response.status_code == 200, response.text
    body = response.json()
    assert [f["slot_id"] for f in body["filaments"]] == [1, 2, 3, 5]
    assert body["mixed_filaments"][1] == MIX_9


async def test_library_requirements_stay_physical(async_client, db_session, base_dir):
    lib_file = await _library_file(db_session, base_dir, _3mf())

    response = await async_client.get(
        f"/api/v1/library/files/{lib_file.id}/filament-requirements", params={"plate_id": 1}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [f["slot_id"] for f in body["filaments"]] == [1, 2, 3, 5]
    assert body["mixed_filaments"][1] == MIX_9


async def test_file_without_mixes_gets_empty_list(async_client, archive_factory, printer_factory, base_dir):
    archive = await _archive(archive_factory, printer_factory, base_dir, _3mf(NO_MIXES))

    plates = await async_client.get(f"/api/v1/archives/{archive.id}/plates")
    reqs = await async_client.get(f"/api/v1/archives/{archive.id}/filament-requirements")

    assert plates.json()["plates"][0]["mixed_filaments"] == []
    assert [f["slot_id"] for f in plates.json()["plates"][0]["filaments"]] == [1]
    assert reqs.json()["mixed_filaments"] == []
    assert [f["slot_id"] for f in reqs.json()["filaments"]] == [1]
