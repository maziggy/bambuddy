"""A support filament the slice weighs at 0.00 g is still listed (#3939).

slice_info weighs a filament used for a few millimetres as ``used_g="0.00"``
and marks it ``directly_used="true"``. The plate listings and filament
requirements dropped it, so a print sent from the print dialog went out with
an AMS mapping one filament short, as the queue's did, and the printer stopped
with "Failed to get AMS mapping table". A 0 g filament the slicer does not
mark stays out.
"""

import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def _sliced_3mf() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            "<?xml version='1.0'?><config><plate><metadata key='index' value='1'/>"
            "<filament id='1' type='PLA' color='#FFFFFF' used_g='5.58' used_m='1.76' directly_used='true'/>"
            "<filament id='3' type='ABS' color='#00FF00' used_g='0.00' used_m='0.00' directly_used='false'"
            " used_for_object='false' used_for_support='false'/>"
            "<filament id='6' type='PLA-S' color='#FFFFFF' used_g='0.00' used_m='0.00' directly_used='true'"
            " used_for_object='false' used_for_support='true'/>"
            "</plate></config>",
        )
        zf.writestr("Metadata/plate_1.gcode", "; plate 1")
    return buf.getvalue()


@pytest.fixture
def base_dir(monkeypatch, tmp_path) -> Path:
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "base_dir", tmp_path)
    return tmp_path


def _plate_slots(response) -> list[int]:
    assert response.status_code == 200, response.text
    return [f["slot_id"] for f in response.json()["plates"][0]["filaments"]]


def _required_slots(response) -> list[int]:
    assert response.status_code == 200, response.text
    return [f["slot_id"] for f in response.json()["filaments"]]


async def _archive(archive_factory, printer_factory, base_dir):
    (base_dir / "tree.3mf").write_bytes(_sliced_3mf())
    printer = await printer_factory()
    return await archive_factory(printer.id, filename="tree.3mf", file_path="tree.3mf")


async def _library_file(db_session, base_dir):
    from backend.app.models.library import LibraryFile

    path = base_dir / "tree.3mf"
    path.write_bytes(_sliced_3mf())
    lib_file = LibraryFile(filename="tree.3mf", file_path=str(path), file_type="3mf", file_size=1)
    db_session.add(lib_file)
    await db_session.commit()
    return lib_file


async def test_archive_plates(async_client, archive_factory, printer_factory, base_dir):
    archive = await _archive(archive_factory, printer_factory, base_dir)

    assert _plate_slots(await async_client.get(f"/api/v1/archives/{archive.id}/plates")) == [1, 6]


@pytest.mark.parametrize("params", [{"plate_id": 1}, {}])
async def test_archive_filament_requirements(async_client, archive_factory, printer_factory, base_dir, params):
    archive = await _archive(archive_factory, printer_factory, base_dir)

    response = await async_client.get(f"/api/v1/archives/{archive.id}/filament-requirements", params=params)

    assert _required_slots(response) == [1, 6]


async def test_library_file_plates(async_client, db_session, base_dir):
    lib_file = await _library_file(db_session, base_dir)

    assert _plate_slots(await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")) == [1, 6]


@pytest.mark.parametrize("params", [{"plate_id": 1}, {}])
async def test_library_file_filament_requirements(async_client, db_session, base_dir, params):
    lib_file = await _library_file(db_session, base_dir)

    response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/filament-requirements", params=params)

    assert _required_slots(response) == [1, 6]


async def test_printer_file_plates(async_client, printer_factory):
    printer = await printer_factory()

    with patch("backend.app.api.routes.printers._download_printer_file_bytes", AsyncMock(return_value=_sliced_3mf())):
        response = await async_client.get(
            f"/api/v1/printers/{printer.id}/files/plates", params={"path": "/cache/tree.3mf"}
        )

    assert _plate_slots(response) == [1, 6]


@pytest.mark.parametrize("plate_id", [1, None])
async def test_queue_required_types_name_the_support_filament(tmp_path, plate_id):
    from backend.app.api.routes.print_queue import _extract_filament_types_from_3mf

    path = tmp_path / "tree.3mf"
    path.write_bytes(_sliced_3mf())

    assert _extract_filament_types_from_3mf(path, plate_id) == ["PLA", "PLA-S"]
