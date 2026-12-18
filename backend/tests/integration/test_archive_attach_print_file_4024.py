"""An archive recorded without its print file is completed from an upload (#4024).

The printer reports only the project title and ``plate_N.gcode``, never the
name a file was saved under, so a file renamed in the slicer's Send dialog is
not found and the archive is kept without it. Uploading the sliced 3MF fills it
in, from the plate the print used.
"""

import io
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.models.archive import PrintArchive

TITLE = "Health and Mana potion lamps (HP & MP lamps)"


def _sliced_3mf(plates=(1, 2), *, gcode=True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "3D/3dmodel.model", f'<model><metadata name="Title">{TITLE.replace("&", "&amp;")}</metadata></model>'
        )
        for plate in plates:
            if gcode:
                zf.writestr(f"Metadata/plate_{plate}.gcode", f"; plate {plate}\nG28\n")
            zf.writestr(f"Metadata/plate_{plate}.png", b"\x89PNG\r\n\x1a\n")
    return buf.getvalue()


@pytest.fixture
async def fallback(printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(
        printer.id,
        filename="/data/Metadata/plate_2.gcode",
        file_path="",
        file_size=0,
        print_name="Health and Mana potion lamps (HP & MP lamps)",
        status="completed",
        extra_data={
            "no_3mf_available": True,
            "_print_data": {"filename": "/data/Metadata/plate_2.gcode", "subtask_name": TITLE},
        },
    )
    return archive.id


def _post(client: AsyncClient, archive_id: int, content: bytes, name="Hp+&+Mana+potion+Lamps.gcode.3mf"):
    return client.post(
        f"/api/v1/archives/{archive_id}/print-file",
        files={"file": (name, content, "application/octet-stream")},
    )


@pytest.fixture(autouse=True)
def _quiet():
    with patch("backend.app.main.ws_manager.send_archive_updated", new=AsyncMock()):
        yield


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_print_file_fills_in_the_archive(async_client: AsyncClient, fallback, db_session):
    response = await _post(async_client, fallback, _sliced_3mf())

    assert response.status_code == 200, response.text
    db_session.expire_all()
    row = await db_session.get(PrintArchive, fallback)
    assert row.file_path
    assert row.file_size > 0
    assert row.plate_id == 2
    assert not (row.extra_data or {}).get("no_3mf_available")
    assert (row.extra_data or {}).get("recovered_no_3mf") is True
    assert row.status == "completed"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_file_without_the_printed_plate_is_refused(async_client: AsyncClient, fallback, db_session):
    response = await _post(async_client, fallback, _sliced_3mf(plates=(1,)))

    assert response.status_code == 400
    assert "plate 2" in response.json()["detail"]
    db_session.expire_all()
    assert not (await db_session.get(PrintArchive, fallback)).file_path


@pytest.mark.asyncio
@pytest.mark.integration
async def test_an_unsliced_project_is_refused(async_client: AsyncClient, fallback, db_session):
    response = await _post(async_client, fallback, _sliced_3mf(gcode=False), name="project.3mf")

    assert response.status_code == 400
    assert "not sliced" in response.json()["detail"]
    db_session.expire_all()
    assert not (await db_session.get(PrintArchive, fallback)).file_path


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_file_that_is_no_3mf_is_refused(async_client: AsyncClient, fallback):
    response = await _post(async_client, fallback, b"not a zip")

    assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.integration
async def test_an_archive_with_its_file_is_left_alone(async_client: AsyncClient, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)

    response = await _post(async_client, archive.id, _sliced_3mf())

    assert response.status_code == 409
    assert response.json()["detail"] == "This archive already has its print file"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_without_a_known_plate_any_sliced_file_is_taken(
    async_client: AsyncClient, printer_factory, archive_factory, db_session
):
    printer = await printer_factory()
    archive_id = (
        await archive_factory(
            printer.id,
            filename="Lamps.3mf",
            file_path="",
            file_size=0,
            status="completed",
            extra_data={"no_3mf_available": True},
        )
    ).id

    response = await _post(async_client, archive_id, _sliced_3mf(plates=(1,)))

    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert (await db_session.get(PrintArchive, archive_id)).file_path


@pytest.mark.asyncio
@pytest.mark.integration
async def test_an_archive_of_a_removed_printer_is_refused(async_client: AsyncClient, fallback, db_session):
    row = await db_session.get(PrintArchive, fallback)
    row.printer_id = None
    await db_session.commit()

    response = await _post(async_client, fallback, _sliced_3mf())

    assert response.status_code == 409
    assert response.json()["detail"] == "The printer of this archive was removed"
