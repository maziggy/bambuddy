"""Unsliced mixed projects in the Slice dialog's endpoints (#3919).

A Bambu Studio project that has not been sliced lists its mixes only in
``project_settings.config``. The filament-requirements endpoints must still
give the physical slots (positional, 1..N) in ``filaments`` and the plate's
mixes in ``mixed_filaments``, with a physical slot counted as used when a used
mix prints with it.
"""

import io
import json
import zipfile
from pathlib import Path

import pytest

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

PROJECT = {
    "filament_type": ["PLA", "PLA", "PLA", "PLA", "PLA"],
    "filament_colour": ["#0090DA", "#E24585", "#FCE300", "#6F517D", "#D26251"],
    "filament_is_mixed": ["0", "0", "0", "1", "1"],
    "filament_mixed_components": ["", "", "", "1,2", "2,3"],
    "filament_mixed_sublayer_ratios": ["", "", "", "0.4000,0.6000", "0.5000,0.5000"],
    "filament_mixed_gradient": ["0", "0", "0", "0", "0"],
    "filament_mixed_gradient_range": ["", "", "", "", ""],
}

# Plate 1: object 2 on the mix in slot 4 (Cyan + Magenta). Plate 2: object 3 on Yellow.
MODEL_SETTINGS = """<?xml version="1.0" encoding="UTF-8"?><config>
<object id="2"><metadata key="extruder" value="4"/></object>
<object id="3"><metadata key="extruder" value="3"/></object>
<plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="2"/></model_instance></plate>
<plate><metadata key="plater_id" value="2"/><model_instance><metadata key="object_id" value="3"/></model_instance></plate>
</config>"""

EMPTY_SLICE_INFO = (
    '<?xml version="1.0" encoding="UTF-8"?><config><plate><metadata key="index" value="1"/></plate></config>'
)

MIX_4 = {"slot_id": 4, "type": "PLA", "color": "#6F517D", "components": [1, 2], "ratios": [0.4, 0.6], "gradient": None}


def _3mf(layer_heights: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/project_settings.config", json.dumps(PROJECT))
        zf.writestr("Metadata/model_settings.config", MODEL_SETTINGS)
        zf.writestr("Metadata/slice_info.config", EMPTY_SLICE_INFO)
        # An unsliced project's plates are found by their thumbnails.
        zf.writestr("Metadata/plate_1.png", b"png")
        zf.writestr("Metadata/plate_2.png", b"png")
        if layer_heights:
            zf.writestr("Metadata/layer_heights_profile.txt", "object_id=1|0.2;0.12;4.0;0.08\n")
    return buf.getvalue()


@pytest.fixture
def base_dir(monkeypatch, tmp_path) -> Path:
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "base_dir", tmp_path)
    return tmp_path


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


def _assert_plate_1(response, *, variable_layer_height: bool = False):
    assert response.status_code == 200, response.text
    body = response.json()
    assert [f["slot_id"] for f in body["filaments"]] == [1, 2, 3]
    # Slots 1 and 2 print the mix on this plate; Yellow is only on plate 2.
    assert {f["slot_id"]: f["used_in_plate"] for f in body["filaments"]} == {1: True, 2: True, 3: False}
    assert body["mixed_filaments"] == [MIX_4]
    assert body["variable_layer_height"] is variable_layer_height


async def test_library_requirements_of_unsliced_mixed_project(async_client, db_session, base_dir):
    lib_file = await _library_file(db_session, base_dir, _3mf())

    response = await async_client.get(
        f"/api/v1/library/files/{lib_file.id}/filament-requirements", params={"plate_id": 1, "full_slots": True}
    )

    _assert_plate_1(response)


async def test_archive_requirements_of_unsliced_mixed_project(async_client, archive_factory, printer_factory, base_dir):
    archive = await _archive(archive_factory, printer_factory, base_dir, _3mf())

    response = await async_client.get(
        f"/api/v1/archives/{archive.id}/filament-requirements", params={"plate_id": 1, "full_slots": True}
    )

    _assert_plate_1(response)


async def test_requirements_report_variable_layer_height(async_client, db_session, base_dir):
    lib_file = await _library_file(db_session, base_dir, _3mf(layer_heights=True))

    response = await async_client.get(
        f"/api/v1/library/files/{lib_file.id}/filament-requirements", params={"plate_id": 1, "full_slots": True}
    )

    _assert_plate_1(response, variable_layer_height=True)


async def test_library_plates_of_unsliced_project_list_their_mixes(async_client, db_session, base_dir):
    lib_file = await _library_file(db_session, base_dir, _3mf())

    response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

    assert response.status_code == 200, response.text
    plates = {p["index"]: p for p in response.json()["plates"]}
    assert plates[1]["mixed_filaments"] == [MIX_4]
    assert plates[2]["mixed_filaments"] == []


async def test_archive_plates_of_unsliced_project_list_their_mixes(
    async_client, archive_factory, printer_factory, base_dir
):
    archive = await _archive(archive_factory, printer_factory, base_dir, _3mf())

    response = await async_client.get(f"/api/v1/archives/{archive.id}/plates")

    assert response.status_code == 200, response.text
    plates = {p["index"]: p for p in response.json()["plates"]}
    assert plates[1]["mixed_filaments"] == [MIX_4]
    assert plates[2]["mixed_filaments"] == []


def _plain_3mf() -> bytes:
    """The same two plates, without a mix."""
    plain = {
        **PROJECT,
        "filament_is_mixed": ["0"] * 5,
        "filament_mixed_components": [""] * 5,
        "filament_mixed_sublayer_ratios": [""] * 5,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/project_settings.config", json.dumps(plain))
        zf.writestr("Metadata/model_settings.config", MODEL_SETTINGS)
        zf.writestr("Metadata/slice_info.config", EMPTY_SLICE_INFO)
        zf.writestr("Metadata/plate_1.png", b"png")
        zf.writestr("Metadata/plate_2.png", b"png")
    return buf.getvalue()


@pytest.fixture
def used_slot_calls(monkeypatch) -> list[int | None]:
    """Records plate_used_slots calls: each one reads the whole file first."""
    from backend.app.services import slicer_3mf_convert

    calls: list[int | None] = []
    original = slicer_3mf_convert.plate_used_slots

    def spy(source_3mf_bytes, plate_id, support_slots=None):
        calls.append(plate_id)
        return original(source_3mf_bytes, plate_id, support_slots)

    monkeypatch.setattr(slicer_3mf_convert, "plate_used_slots", spy)
    return calls


async def test_library_plates_say_the_project_has_mixes(async_client, db_session, base_dir):
    # Plate 2 prints no mix, but OrcaSlicer refuses the whole project: the
    # Slice dialog needs to know on every plate.
    lib_file = await _library_file(db_session, base_dir, _3mf())

    response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

    assert response.json()["has_mixed_filaments"] is True


async def test_archive_plates_say_the_project_has_mixes(async_client, archive_factory, printer_factory, base_dir):
    archive = await _archive(archive_factory, printer_factory, base_dir, _3mf())

    response = await async_client.get(f"/api/v1/archives/{archive.id}/plates")

    assert response.json()["has_mixed_filaments"] is True


async def test_library_plates_of_project_without_mixes_skip_the_plate_lookup(
    async_client, db_session, base_dir, used_slot_calls
):
    lib_file = await _library_file(db_session, base_dir, _plain_3mf())

    response = await async_client.get(f"/api/v1/library/files/{lib_file.id}/plates")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["has_mixed_filaments"] is False
    assert [p["mixed_filaments"] for p in body["plates"]] == [[], []]
    assert used_slot_calls == []


async def test_archive_plates_of_project_without_mixes_skip_the_plate_lookup(
    async_client, archive_factory, printer_factory, base_dir, used_slot_calls
):
    archive = await _archive(archive_factory, printer_factory, base_dir, _plain_3mf())

    response = await async_client.get(f"/api/v1/archives/{archive.id}/plates")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["has_mixed_filaments"] is False
    assert used_slot_calls == []


async def test_plate_mixes_read_the_file_only_for_an_unsliced_project_with_mixes():
    from backend.app.utils.mixed_filaments import plate_mixed_filaments

    reads: list[str] = []

    def read() -> bytes:
        reads.append("read")
        return _3mf()

    with zipfile.ZipFile(io.BytesIO(_plain_3mf())) as zf:
        assert plate_mixed_filaments(zf, read, 1) == []
    assert reads == []

    sliced = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(_3mf())) as src, zipfile.ZipFile(sliced, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, src.read(name))
        dst.writestr("Metadata/plate_1.gcode", "; sliced")
    with zipfile.ZipFile(sliced) as zf:
        plate_mixed_filaments(zf, read, 1)
    assert reads == []

    with zipfile.ZipFile(io.BytesIO(_3mf())) as zf:
        assert plate_mixed_filaments(zf, read, 1) == [MIX_4]
    assert reads == ["read"]
