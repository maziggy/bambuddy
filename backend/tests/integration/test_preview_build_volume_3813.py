"""The 3D and G-code previews draw the bed the file was prepared for (#3813).

The viewers fell back to a 256 x 256 mm bed for every library file and
printer file, and the G-code viewer page for archives too, so a 300 mm part
sliced for an H2D (350 x 320 mm) hung off the grid. The plates responses now
carry the file's ``build_volume``, read by the same helper as the archive
capabilities.
"""

import io
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.utils.threemf_tools import extract_build_volume_from_3mf

H2D_AREA = ["0x0", "350x0", "350x320", "0x320"]


def _sliced_3mf(*, area=H2D_AREA, height="325", plates=1) -> bytes:
    config: dict = {}
    if area is not None:
        config["printable_area"] = area
    if height is not None:
        config["printable_height"] = height
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in range(1, plates + 1):
            zf.writestr(f"Metadata/plate_{n}.gcode", "G28\n")
        zf.writestr("Metadata/project_settings.config", json.dumps(config))
    return buf.getvalue()


def _volume(data: bytes):
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return extract_build_volume_from_3mf(zf)


class TestExtractBuildVolume:
    def test_the_h2d_bed(self):
        assert _volume(_sliced_3mf()) == {"x": 350.0, "y": 320.0, "z": 325.0}

    def test_corners_with_decimals(self):
        assert _volume(_sliced_3mf(area=["0x0", "325.5x0", "325.5x320.25", "0x320.25"])) == {
            "x": 325.5,
            "y": 320.25,
            "z": 325.0,
        }

    def test_a_missing_height_is_the_default(self):
        assert _volume(_sliced_3mf(height=None))["z"] == 256.0
        assert _volume(_sliced_3mf(height="junk"))["z"] == 256.0

    def test_an_area_that_does_not_start_at_0_0(self):
        assert _volume(_sliced_3mf(area=["-10x-10", "246x-10", "246x246", "-10x246"]))["x"] == 256.0

    @pytest.mark.parametrize("area", [None, [], ["junk"], ["0x0"], "350x320", ["nanxnan", "0x0"]])
    def test_no_area_keeps_the_default_bed_with_the_height(self, area):
        assert _volume(_sliced_3mf(area=area)) == {"x": 256.0, "y": 256.0, "z": 325.0}

    def test_neither_is_no_answer(self):
        assert _volume(_sliced_3mf(area=None, height=None)) is None

    def test_no_settings_is_no_answer(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "G28\n")
        assert _volume(buf.getvalue()) is None


@pytest.fixture
def _base_dir(monkeypatch, tmp_path):
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "base_dir", tmp_path)
    return tmp_path


async def _library_file(db_session, path: Path):
    from backend.app.models.library import LibraryFile

    lib_file = LibraryFile(filename=path.name, file_path=str(path), file_type="3mf", file_size=path.stat().st_size)
    db_session.add(lib_file)
    await db_session.commit()
    await db_session.refresh(lib_file)
    return lib_file


@pytest.mark.asyncio
@pytest.mark.integration
class TestPlatesCarryTheBed:
    async def test_library_file(self, async_client: AsyncClient, db_session, tmp_path):
        path = tmp_path / "h2d.gcode.3mf"
        path.write_bytes(_sliced_3mf())
        lib_file = await _library_file(db_session, path)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

        assert response.status_code == 200
        assert response.json()["build_volume"] == {"x": 350.0, "y": 320.0, "z": 325.0}

    async def test_library_file_without_plates(self, async_client: AsyncClient, db_session, tmp_path):
        path = tmp_path / "project.3mf"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Metadata/project_settings.config", json.dumps({"printable_area": H2D_AREA}))
        path.write_bytes(buf.getvalue())
        lib_file = await _library_file(db_session, path)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

        assert response.json()["plates"] == []
        assert response.json()["build_volume"] == {"x": 350.0, "y": 320.0, "z": 256.0}

    async def test_library_file_that_does_not_say(self, async_client: AsyncClient, db_session, tmp_path):
        path = tmp_path / "plain.3mf"
        path.write_bytes(_sliced_3mf(area=None, height=None))
        lib_file = await _library_file(db_session, path)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

        assert response.json()["build_volume"] is None

    async def test_archive(self, async_client: AsyncClient, archive_factory, printer_factory, _base_dir):
        (_base_dir / "h2d.3mf").write_bytes(_sliced_3mf(plates=2))
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="h2d.3mf", file_path="h2d.3mf")

        plates = await async_client.get(f"/api/v1/archives/{archive.id}/plates")
        caps = await async_client.get(f"/api/v1/archives/{archive.id}/capabilities")

        assert plates.json()["build_volume"] == {"x": 350.0, "y": 320.0, "z": 325.0}
        assert caps.json()["build_volume"] == {"x": 350.0, "y": 320.0, "z": 325.0}

    async def test_archive_with_decimal_corners(
        self, async_client: AsyncClient, archive_factory, printer_factory, _base_dir
    ):
        # int() refused these corners, which left the grid at 256.
        (_base_dir / "odd.3mf").write_bytes(_sliced_3mf(area=["0x0", "325.5x0", "325.5x320", "0x320"]))
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="odd.3mf", file_path="odd.3mf")

        caps = await async_client.get(f"/api/v1/archives/{archive.id}/capabilities")

        assert caps.json()["build_volume"] == {"x": 325.5, "y": 320.0, "z": 325.0}

    async def test_printer_file(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory()
        download = AsyncMock(return_value=_sliced_3mf(plates=2))
        with patch("backend.app.api.routes.printers.download_file_bytes_async", download):
            response = await async_client.get(
                f"/api/v1/printers/{printer.id}/files/plates", params={"path": "/cache/h2d.gcode.3mf"}
            )

        assert response.status_code == 200, response.text
        assert response.json()["build_volume"] == {"x": 350.0, "y": 320.0, "z": 325.0}

    async def test_printer_gcode_file_has_none(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory()
        response = await async_client.get(
            f"/api/v1/printers/{printer.id}/files/plates", params={"path": "/cache/part.gcode"}
        )
        assert response.json()["build_volume"] is None
