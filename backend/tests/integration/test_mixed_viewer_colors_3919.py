"""The model viewer colors an object on a mixed filament (#3919).

A sliced archive without its source project takes its colors from
``slice_info.config``, which lists the plate's physical filaments as
``<filament>`` and its mixes as ``<mixed_filament>``. Only the physical ones
were read, so an object on a mix fell back to the default green.
"""

import io
import json
import zipfile

import pytest
from httpx import AsyncClient

SLICE_INFO = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <filament id="1" type="PLA" color="#0090DA" used_m="1.0" used_g="3.0"/>
    <filament id="2" type="PLA" color="#E24585" used_m="1.0" used_g="2.0"/>
    <mixed_filament id="3" type="PLA" color="#6F517D" components="1,2"/>
  </plate>
</config>
"""


def _sliced(*, slice_info: str = SLICE_INFO, project: dict | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "G28\n")
        zf.writestr("Metadata/slice_info.config", slice_info)
        if project is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project))
    return buf.getvalue()


@pytest.fixture
def _base_dir(monkeypatch, tmp_path):
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "base_dir", tmp_path)
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.integration
class TestViewerColors:
    async def _colors(self, async_client, archive_factory, printer_factory, base_dir, data: bytes):
        (base_dir / "mixed.3mf").write_bytes(data)
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="mixed.3mf", file_path="mixed.3mf")
        response = await async_client.get(f"/api/v1/archives/{archive.id}/capabilities")
        assert response.status_code == 200
        return response.json()["filament_colors"]

    async def test_a_mix_slot_has_the_mix_color(
        self, async_client: AsyncClient, archive_factory, printer_factory, _base_dir
    ):
        colors = await self._colors(async_client, archive_factory, printer_factory, _base_dir, _sliced())

        assert colors == ["#0090DA", "#E24585", "#6F517D"]

    async def test_a_project_without_mixes_is_unchanged(
        self, async_client: AsyncClient, archive_factory, printer_factory, _base_dir
    ):
        plain = SLICE_INFO.replace('    <mixed_filament id="3" type="PLA" color="#6F517D" components="1,2"/>\n', "")
        colors = await self._colors(
            async_client, archive_factory, printer_factory, _base_dir, _sliced(slice_info=plain)
        )

        assert colors == ["#0090DA", "#E24585"]
