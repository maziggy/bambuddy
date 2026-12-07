"""The plates endpoints must surface the designer's changed settings (#2622).

Parsing is covered in ``unit/test_design_settings.py``. What is asserted here is
the wiring: SliceModal reads ``design_overrides`` off the plates response, so a
correct parser that never reaches the payload is a feature that silently does
nothing.
"""

import json
import zipfile
from pathlib import Path

import pytest
from httpx import AsyncClient


def _designed_3mf(path: Path, *, with_deviations: bool = True) -> None:
    """A Bambu-style project 3MF, optionally carrying designer deviations."""
    config = {
        "print_settings_id": "0.20mm Standard @BBL A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "wall_loops": "5",
        "outer_wall_speed": "200",
        "machine_start_gcode": "G28 ; designer printer",
        "different_settings_to_system": (
            ["wall_loops;outer_wall_speed", "", "machine_start_gcode"] if with_deviations else ["", "", ""]
        ),
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", "G0\n")
        zf.writestr("Metadata/project_settings.config", json.dumps(config))


@pytest.fixture
def _patch_base_dir(monkeypatch, tmp_path):
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "base_dir", tmp_path)
    return tmp_path


class TestArchivePlatesDesignOverrides:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_returns_the_process_deviations_with_classification(
        self, async_client: AsyncClient, archive_factory, printer_factory, _patch_base_dir
    ):
        _designed_3mf(_patch_base_dir / "designed.3mf")
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="designed.3mf", file_path="designed.3mf")

        response = await async_client.get(f"/api/v1/archives/{archive.id}/plates")

        assert response.status_code == 200
        overrides = response.json()["design_overrides"]
        assert [o["key"] for o in overrides] == ["outer_wall_speed", "wall_loops"]
        by_key = {o["key"]: o for o in overrides}
        assert by_key["wall_loops"] == {
            "key": "wall_loops",
            "value": "5",
            "printer_coupled": False,
            "preset_defining": False,
        }
        assert by_key["outer_wall_speed"]["printer_coupled"] is True
        # The printer slot must never leak into the process list.
        assert "machine_start_gcode" not in by_key

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_empty_for_a_file_that_changes_nothing(
        self, async_client: AsyncClient, archive_factory, printer_factory, _patch_base_dir
    ):
        _designed_3mf(_patch_base_dir / "stock.3mf", with_deviations=False)
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="stock.3mf", file_path="stock.3mf")

        response = await async_client.get(f"/api/v1/archives/{archive.id}/plates")

        assert response.status_code == 200
        assert response.json()["design_overrides"] == []


class TestLibraryPlatesDesignOverrides:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_returns_the_process_deviations(self, async_client: AsyncClient, db_session, tmp_path):
        from backend.app.models.library import LibraryFile

        path = tmp_path / "designed.3mf"
        _designed_3mf(path)
        lib_file = LibraryFile(
            filename="designed.3mf",
            file_path=str(path),
            file_type="3mf",
            file_size=path.stat().st_size,
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

        assert response.status_code == 200
        assert [o["key"] for o in response.json()["design_overrides"]] == ["outer_wall_speed", "wall_loops"]


def _tpu_air_3mf(path: Path) -> None:
    """A two-filament project whose second filament the designer changed (#3878)."""
    config = {
        "print_settings_id": "0.20mm Standard @BBL H2C",
        "filament_settings_id": ["Bambu PLA Basic @BBL H2C", "Generic TPU @BBL H2C"],
        "nozzle_temperature": ["220", "260"],
        "filament_flow_ratio": ["0.98", "0.58"],
        "filament_retraction_length": ["0.4", "0"],
        "filament_cost": ["20", "60"],
        "different_settings_to_system": [
            "",
            "",
            "nozzle_temperature;filament_flow_ratio;filament_retraction_length;filament_cost",
            "",
        ],
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", "G0\n")
        zf.writestr("Metadata/project_settings.config", json.dumps(config))


# Only the slot that changed them, and only the settings the Slice dialog sets.
_TPU_AIR_OFFERED = [
    {},
    {"nozzle_temperature": "260", "filament_flow_ratio": "0.58", "filament_retraction_length": "0"},
]


class TestPlatesFilamentSettings:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_archive_plates_offer_the_files_filament_settings(
        self, async_client: AsyncClient, archive_factory, printer_factory, _patch_base_dir
    ):
        _tpu_air_3mf(_patch_base_dir / "tpu.3mf")
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="tpu.3mf", file_path="tpu.3mf")

        response = await async_client.get(f"/api/v1/archives/{archive.id}/plates")

        assert response.status_code == 200
        assert response.json()["design_filament_setting_overrides"] == _TPU_AIR_OFFERED

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library_plates_offer_the_files_filament_settings(
        self, async_client: AsyncClient, db_session, tmp_path
    ):
        from backend.app.models.library import LibraryFile

        path = tmp_path / "tpu.3mf"
        _tpu_air_3mf(path)
        lib_file = LibraryFile(filename="tpu.3mf", file_path=str(path), file_type="3mf", file_size=path.stat().st_size)
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

        assert response.status_code == 200
        assert response.json()["design_filament_setting_overrides"] == _TPU_AIR_OFFERED


def _sliced_with_unescaped_quotes(path: Path) -> None:
    """A Bambuddy slice from before #3898: the CLI's unescaped quotes in model_settings.config."""
    model_settings = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <object id="2">\n'
        '    <metadata key="name" value="Fensterbank.stl"/>\n'
        '    <metadata key="compatible_printers" value=""Bambu Lab H3C 0.4 nozzle""/>\n'
        "  </object>\n  <plate>\n"
        '    <metadata key="plater_id" value="1"/>\n'
        '    <metadata key="plater_name" value="Logo Ver."/>\n'
        "  </plate>\n</config>\n"
    )
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <plate>\n'
        '    <metadata key="index" value="1"/>\n'
        '    <object identify_id="176" name="Fensterbank.stl" skipped="false"/>\n'
        "  </plate>\n</config>\n"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", "G0\n")
        zf.writestr("Metadata/model_settings.config", model_settings)
        zf.writestr("Metadata/slice_info.config", slice_info)


class TestPlateNamesFromUnescapedModelSettings:
    """The plate's own name reads from a file the slicer wrote unescaped (#3898)."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_archive(self, async_client: AsyncClient, archive_factory, printer_factory, _patch_base_dir):
        _sliced_with_unescaped_quotes(_patch_base_dir / "sliced.3mf")
        printer = await printer_factory()
        archive = await archive_factory(printer.id, filename="sliced.3mf", file_path="sliced.3mf")

        response = await async_client.get(f"/api/v1/archives/{archive.id}/plates")

        assert response.status_code == 200
        assert [plate["name"] for plate in response.json()["plates"]] == ["Logo Ver."]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_library(self, async_client: AsyncClient, db_session, tmp_path):
        from backend.app.models.library import LibraryFile

        path = tmp_path / "sliced.3mf"
        _sliced_with_unescaped_quotes(path)
        lib_file = LibraryFile(
            filename="sliced.3mf", file_path=str(path), file_type="3mf", file_size=path.stat().st_size
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

        assert response.status_code == 200
        assert [plate["name"] for plate in response.json()["plates"]] == ["Logo Ver."]
