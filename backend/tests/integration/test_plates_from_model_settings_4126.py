"""Plates listed only in model_settings.config are offered (#4126).

An unsliced 3MF with three plates in ``Metadata/model_settings.config`` and no
``plate_N.gcode``, ``.json`` or ``.png`` came back with no plates, so the
Slice dialog had no plate picker. The plates endpoints for library files,
archives and printer files now fall back to the config's ``plater_id``s.
"""

import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.utils.threemf_tools import plate_indices_in_3mf


def _plate(plater_id: str, *, objects: tuple[str, ...] = ("1",)) -> str:
    instances = "".join(
        f'<model_instance><metadata key="object_id" value="{obj}"/>'
        f'<metadata key="instance_id" value="0"/></model_instance>'
        for obj in objects
    )
    return f'<plate><metadata key="plater_id" value="{plater_id}"/>{instances}</plate>'


def _3mf(*, plates: list[str] | None = None, files: tuple[str, ...] = ()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        if plates is not None:
            objects = (
                '<object id="1"><metadata key="name" value="Cube"/></object>'
                '<object id="2"><metadata key="name" value="Cone"/></object>'
            )
            zf.writestr("Metadata/model_settings.config", f"<config>{objects}{''.join(plates)}</config>")
        for name in files:
            zf.writestr(name, "x")
    return buf.getvalue()


def _indices(data: bytes) -> list[int]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return plate_indices_in_3mf(zf, zf.namelist())


THREE_PLATES = [_plate("1"), _plate("2", objects=("2",)), _plate("3")]


class TestPlateIndices:
    def test_plates_only_in_the_config(self):
        assert _indices(_3mf(plates=THREE_PLATES)) == [1, 2, 3]

    def test_an_empty_plate_is_left_out(self):
        assert _indices(_3mf(plates=[_plate("1"), _plate("2", objects=()), _plate("3")])) == [1, 3]

    def test_a_non_numeric_plater_id_is_left_out(self):
        assert _indices(_3mf(plates=[_plate("1"), _plate("x")])) == [1]

    def test_gcode_wins(self):
        data = _3mf(plates=THREE_PLATES, files=("Metadata/plate_2.gcode", "Metadata/plate_1.png"))
        assert _indices(data) == [2]

    def test_plate_files_win_over_the_config(self):
        data = _3mf(plates=THREE_PLATES, files=("Metadata/plate_1.json", "Metadata/plate_4.png"))
        assert _indices(data) == [1, 4]

    def test_small_and_no_light_images_are_not_plates(self):
        data = _3mf(files=("Metadata/plate_1_small.png", "Metadata/plate_no_light_1.png"))
        assert _indices(data) == []

    def test_no_config_no_plates(self):
        assert _indices(_3mf()) == []

    def test_a_broken_config_no_plates(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Metadata/model_settings.config", "<config><plate>")
        assert _indices(buf.getvalue()) == []


@pytest.fixture
def _base_dir(monkeypatch, tmp_path):
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "base_dir", tmp_path)
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.integration
class TestPlatesEndpoints:
    async def test_library_file(self, async_client: AsyncClient, db_session, tmp_path: Path):
        from backend.app.models.library import LibraryFile

        path = tmp_path / "three.3mf"
        path.write_bytes(_3mf(plates=THREE_PLATES))
        lib_file = LibraryFile(filename=path.name, file_path=str(path), file_type="3mf", file_size=path.stat().st_size)
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        body = (await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")).json()

        assert [p["index"] for p in body["plates"]] == [1, 2, 3]
        assert body["is_multi_plate"] is True
        assert body["plates"][1]["objects"] == ["Cone"]
        assert body["plates"][0]["has_thumbnail"] is False

    async def test_archive(self, async_client: AsyncClient, archive_factory, printer_factory, _base_dir):
        (_base_dir / "three.3mf").write_bytes(_3mf(plates=THREE_PLATES))
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="three.3mf", file_path="three.3mf")

        body = (await async_client.get(f"/api/v1/archives/{archive.id}/plates")).json()

        assert [p["index"] for p in body["plates"]] == [1, 2, 3]
        assert body["is_multi_plate"] is True

    async def test_printer_file(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory()
        download = AsyncMock(return_value=_3mf(plates=THREE_PLATES))
        with patch("backend.app.api.routes.printers.download_file_bytes_async", download):
            response = await async_client.get(
                f"/api/v1/printers/{printer.id}/files/plates", params={"path": "/cache/three.3mf"}
            )

        assert response.status_code == 200, response.text
        assert [p["index"] for p in response.json()["plates"]] == [1, 2, 3]
        assert response.json()["is_multi_plate"] is True
