"""Padding a project's filament settings for slots added in the Slice dialog (#3826)."""

import io
import json
import logging
import re
import zipfile

import pytest

from backend.app.services.slicer_3mf_pad import (
    BAMBU_FILAMENT_OPTIONS,
    FILAMENT_OPTIONS_WITH_VARIANT,
    ORCA_FILAMENT_OPTIONS,
    SINGLE_VALUE_KEYS,
    AddedFilament,
    pad_project_filaments,
    project_filament_count,
)
from backend.tests._fixtures.filament_padding_3826 import load_config, make_3mf

CONFIG = "Metadata/project_settings.config"
PLATES = "Metadata/model_settings.config"
SLICE_INFO = "Metadata/slice_info.config"

PETG = {
    "name": "Generic PETG @BBL P3C",
    "filament_flow_ratio": ["0.95"],
    "nozzle_temperature": ["250"],
    "filament_type": ["PETG"],
    "filament_id": "GFG99",
}


def _slots(count: int) -> list[AddedFilament]:
    return [AddedFilament(profile=PETG, colour=f"#00000{i}") for i in range(count)]


def _config(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return json.loads(zf.read(CONFIG))


def _padded(count: int, *, extra=None, plates: int = 1) -> tuple[dict, dict, bytes]:
    before = load_config("p3c_single")
    data = pad_project_filaments(make_3mf("p3c_single", plates=plates, extra=extra), _slots(count))
    return before, _config(data), data


@pytest.mark.parametrize("count", [1, 3])
def test_preset_keys_grow(count):
    before, after, _ = _padded(count)
    keys = (set(BAMBU_FILAMENT_OPTIONS) | set(ORCA_FILAMENT_OPTIONS)) - SINGLE_VALUE_KEYS
    checked = 0
    for key in keys & before.keys():
        if not isinstance(before[key], list) or len(before[key]) != 1:
            continue
        checked += 1
        assert len(after[key]) == 1 + count, key
        assert after[key][0] == before[key][0], key
        expected = PETG[key][0] if key in PETG else before[key][0]
        if key not in ("filament_settings_id", "filament_colour", "filament_self_index"):
            assert after[key][1:] == [expected] * count, key
    assert checked > 50


def test_single_value_keys_not_grown():
    before, after, _ = _padded(1)
    present = SINGLE_VALUE_KEYS & before.keys()
    assert {"pressure_advance", "default_filament_colour"} <= present
    for key in present:
        assert after[key] == before[key], key


def test_printer_keys_untouched():
    before, after, _ = _padded(3)
    for key in (
        "extruder_type",
        "nozzle_diameter",
        "extruder_variant_list",
        "printer_extruder_variant",
        "wipe_tower_x",
    ):
        assert after[key] == before[key], key


def test_settings_id_and_colour():
    _, after, _ = _padded(3)
    assert after["filament_settings_id"][-1] == PETG["name"]
    assert len(after["filament_settings_id"]) == 4
    assert after["filament_colour"][-3:] == ["#000000", "#000001", "#000002"]
    assert after["filament_self_index"] == ["1", "2", "3", "4"]
    assert after["filament_map"] == ["1"] * 4
    assert after["filament_ids"] == ["GFA00", "GFG99", "GFG99", "GFG99"]


@pytest.mark.parametrize("key", ["different_settings_to_system", "inherits_group"])
def test_different_settings_layout(key):
    before, after, _ = _padded(3)
    assert len(before[key]) == 3
    assert len(after[key]) == 3 + 3
    assert after[key][-1] == before[key][-1]
    assert after[key][:2] == before[key][:2]
    assert after[key][2:5] == ["", "", ""]


@pytest.mark.parametrize("key", ["different_settings_to_system", "inherits_group"])
def test_new_slots_go_before_the_printer_entry(key):
    # The fixture's filament and printer entries are both "", so appending the
    # new slots after the printer would pass the layout test above. Here every
    # entry differs: [process, filament 1, printer].
    config = load_config("p3c_single")
    config[key] = ["process-entry", "filament-1-entry", "printer-entry"]
    data = make_3mf("p3c_single", extra={CONFIG: json.dumps(config).encode()})
    after = _config(pad_project_filaments(data, _slots(2)))
    assert after[key] == ["process-entry", "filament-1-entry", "", "", "printer-entry"]


def test_flush_matrix_removed_when_slots_added():
    before, after, _ = _padded(1)
    assert "flush_volumes_matrix" in before
    assert "flush_volumes_matrix" not in after
    assert after["flush_volumes_vector"] == before["flush_volumes_vector"]
    assert after["flush_multiplier"] == before["flush_multiplier"]


def test_every_plate_map_grows():
    _, _, data = _padded(2, plates=3)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        xml = zf.read(PLATES).decode()
    maps = re.findall(r'key="filament_maps"\s+value="([^"]*)"', xml)
    assert len(maps) == 3
    assert all(m.split() == ["1", "1", "1"] for m in maps)


def test_mismatched_length_key_left_alone(caplog):
    config = load_config("p3c_single")
    config["filament_cost"] = ["1", "2", "3"]
    data = make_3mf("p3c_single", extra={CONFIG: json.dumps(config).encode()})
    with caplog.at_level(logging.WARNING, logger="backend.app.services.slicer_3mf_pad"):
        after = _config(pad_project_filaments(data, _slots(1)))
    assert after["filament_cost"] == ["1", "2", "3"]
    assert any("filament_cost" in r.getMessage() for r in caplog.records)


def test_ams_drying_tables_left_alone_without_warning(caplog):
    # As a real 1-filament P3C project from Bambu Studio 02.09.02.62 has them: sized
    # by the AMS model, and still this size in the CLI's own 2-filament output.
    tables = {
        "filament_dev_ams_drying_ams_limitations": ["1", "0", "2", "3"],
        "filament_dev_ams_drying_heat_distortion_temperature": ["75", "75", "70", "70"],
        "filament_dev_ams_drying_temperature": ["65", "65", "55", "55", "65", "65", "65", "65"],
        "filament_dev_ams_drying_time": ["12"] * 8,
        "filament_dev_drying_softening_temperature": ["60", "60", "75", "75"],
    }
    config = load_config("p3c_single") | tables
    data = make_3mf("p3c_single", extra={CONFIG: json.dumps(config).encode()})
    with caplog.at_level(logging.WARNING, logger="backend.app.services.slicer_3mf_pad"):
        after = _config(pad_project_filaments(data, _slots(1)))
    for key, value in tables.items():
        assert after[key] == value, key
    assert not [r.getMessage() for r in caplog.records if "filament_dev_" in r.getMessage()]


def test_sliced_3mf_other_entries_byte_identical():
    extra = {"Metadata/plate_1.gcode": b"G1", "Metadata/slice_info.config": b"<config/>"}
    source = make_3mf("p3c_single", extra=extra)
    padded = pad_project_filaments(source, _slots(1))
    with zipfile.ZipFile(io.BytesIO(source)) as a, zipfile.ZipFile(io.BytesIO(padded)) as b:
        assert a.namelist() == b.namelist()
        for info in a.infolist():
            if info.filename in (CONFIG, PLATES, SLICE_INFO):
                continue
            assert a.read(info.filename) == b.read(info.filename), info.filename
            assert b.getinfo(info.filename).compress_type == info.compress_type


def test_noop_returns_same_object():
    three_mf = make_3mf("p3c_single")
    assert pad_project_filaments(three_mf, []) is three_mf
    stl = b"solid x\nendsolid x\n"
    assert pad_project_filaments(stl, _slots(1)) is stl
    garbage = b"\x00not a zip"
    assert pad_project_filaments(garbage, _slots(1)) is garbage
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
    no_config = buffer.getvalue()
    assert pad_project_filaments(no_config, _slots(1)) is no_config


def test_project_filament_count():
    assert project_filament_count(make_3mf("p3c_single")) == 1
    assert project_filament_count(make_3mf("h2d_dual")) == 2
    assert project_filament_count(b"garbage") is None
    assert project_filament_count(make_3mf("p3c_single", extra={CONFIG: b"{not json"})) is None


def test_orca_file_without_different_settings():
    config = load_config("p3c_single")
    del config["different_settings_to_system"]
    data = make_3mf("p3c_single", extra={CONFIG: json.dumps(config).encode()})
    after = _config(pad_project_filaments(data, _slots(1)))
    assert "different_settings_to_system" not in after
    assert len(after["filament_settings_id"]) == 2


def test_unparseable_config_returns_same_object():
    data = make_3mf("p3c_single", extra={CONFIG: b"{not json"})
    assert pad_project_filaments(data, _slots(1)) is data


def _corrupt_config_3mf() -> bytes:
    data = bytearray(make_3mf("p3c_single"))
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
        info = zf.getinfo(CONFIG)
    # Flip bytes inside the deflate stream of the project config.
    start = info.header_offset + 30 + len(info.filename) + 8
    for i in range(start, start + 16):
        data[i] ^= 0xFF
    return bytes(data)


def test_project_filament_count_none_for_corrupt_entry():
    assert project_filament_count(_corrupt_config_3mf()) is None


def test_corrupt_entry_falls_back_to_original_bytes(caplog):
    raw = _corrupt_config_3mf()
    with caplog.at_level(logging.WARNING, logger="backend.app.services.slicer_3mf_pad"):
        assert pad_project_filaments(raw, _slots(1)) is raw
    assert any("Could not pad" in r.getMessage() for r in caplog.records)


_VARIANTS = ["Direct Drive Standard", "Direct Drive High Flow"]


def _multi_variant_3mf() -> tuple[dict, bytes]:
    """h2d_dual expanded to 2 variants per filament (the CLI writes only one)."""
    config = load_config("h2d_dual")
    config["filament_self_index"] = ["1", "1", "2", "2"]
    config["filament_extruder_variant"] = _VARIANTS * 2
    for key in FILAMENT_OPTIONS_WITH_VARIANT:
        if key in ("filament_extruder_variant", "filament_self_index"):
            continue
        value = config.get(key)
        if isinstance(value, list) and len(value) == 2:
            config[key] = [value[0], f"{value[0]}-hf", value[1], f"{value[1]}-hf"]
    return config, make_3mf("h2d_dual", extra={CONFIG: json.dumps(config).encode()})


class TestDualNozzle:
    def test_variant_entries_per_new_slot(self):
        config, data = _multi_variant_3mf()
        after = _config(pad_project_filaments(data, _slots(1)))
        assert after["filament_self_index"] == ["1", "1", "2", "2", "3", "3"]
        assert after["filament_extruder_variant"] == _VARIANTS * 3
        assert len(after["filament_settings_id"]) == 3

    def test_variant_keys_follow_self_index(self):
        _, data = _multi_variant_3mf()
        after = _config(pad_project_filaments(data, _slots(2)))
        size = len(after["filament_self_index"])
        assert size == 8
        checked = 0
        for key in FILAMENT_OPTIONS_WITH_VARIANT:
            if key in after and key not in SINGLE_VALUE_KEYS:
                checked += 1
                assert len(after[key]) == size, key
        assert checked > 30

    def test_variant_values_profile_or_slot_one(self):
        config, data = _multi_variant_3mf()
        after = _config(pad_project_filaments(data, _slots(1)))
        # Profile value, repeated for each variant.
        assert after["filament_flow_ratio"][4:] == ["0.95", "0.95"]
        assert after["nozzle_temperature"][4:] == ["250", "250"]
        # No profile value: slot 1's value for each variant.
        assert after["filament_retraction_length"][4:] == config["filament_retraction_length"][:2]
        assert after["filament_wipe"][4:] == config["filament_wipe"][:2]

    def test_per_filament_keys_grow_once(self):
        _, data = _multi_variant_3mf()
        after = _config(pad_project_filaments(data, _slots(1)))
        assert len(after["filament_type"]) == 3
        assert after["filament_map"] == ["1", "2", "1"]
        assert len(after["filament_ids"]) == 3

    def test_odd_length_variant_key_left_alone(self, caplog):
        config, _ = _multi_variant_3mf()
        config["filament_flush_temp"] = ["1", "2", "3"]
        data = make_3mf("h2d_dual", extra={CONFIG: json.dumps(config).encode()})
        with caplog.at_level(logging.WARNING, logger="backend.app.services.slicer_3mf_pad"):
            after = _config(pad_project_filaments(data, _slots(1)))
        assert after["filament_flush_temp"] == ["1", "2", "3"]
        assert any("filament_flush_temp" in r.getMessage() for r in caplog.records)

    def test_real_h2d_one_variant_per_filament(self):
        after = _config(pad_project_filaments(make_3mf("h2d_dual"), _slots(1)))
        assert after["filament_self_index"] == ["1", "2", "3"]
        assert after["filament_extruder_variant"] == ["Direct Drive Standard"] * 3
        for key in FILAMENT_OPTIONS_WITH_VARIANT:
            if key in after and key not in SINGLE_VALUE_KEYS:
                assert len(after[key]) == 3, key

    def test_short_filament_colour_extended_first(self):
        before = load_config("h2d_dual")
        assert len(before["filament_colour"]) == 1 < len(before["filament_settings_id"])
        after = _config(pad_project_filaments(make_3mf("h2d_dual"), _slots(2)))
        assert after["filament_colour"] == [before["filament_colour"][0]] * 2 + ["#000000", "#000001"]

    def test_empty_filament_colour_filled_with_white(self):
        config = load_config("h2d_dual")
        config["filament_colour"] = []
        data = make_3mf("h2d_dual", extra={CONFIG: json.dumps(config).encode()})
        after = _config(pad_project_filaments(data, _slots(1)))
        assert after["filament_colour"] == ["#FFFFFF", "#FFFFFF", "#000000"]


def _slice_info(value: str) -> str:
    plate = (
        "  <plate>\n"
        '    <metadata key="index" value="{i}"/>\n'
        '    <metadata key="filament_maps" value="' + value + '"/>\n'
        '    <metadata key="prediction" value="1234"/>\n'
        "  </plate>\n"
    )
    return '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n' + plate.format(i=1) + plate.format(i=2) + "</config>\n"


def _padded_slice_info(value: str, count: int = 1) -> tuple[str, str]:
    before = _slice_info(value)
    data = pad_project_filaments(make_3mf("p3c_single", plates=2, extra={SLICE_INFO: before.encode()}), _slots(count))
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return before, zf.read(SLICE_INFO).decode()


def test_slice_info_plate_maps_grow():
    before, after = _padded_slice_info("1")
    assert after == before.replace(
        'value="1"/>\n    <metadata key="prediction"', 'value="1 1"/>\n    <metadata key="prediction"'
    )
    assert after.count('key="filament_maps" value="1 1"') == 2


def test_slice_info_orca_value_grows():
    # Orca writes the plate's extruder ("2" on an H2D) there; new entries follow the
    # model_settings rule: "1".
    _, after = _padded_slice_info("2", count=2)
    assert after.count('key="filament_maps" value="2 1 1"') == 2


def test_slice_info_mismatched_left_alone(caplog):
    before = _slice_info("1 2")
    data = make_3mf("p3c_single", plates=2, extra={SLICE_INFO: before.encode()})
    with caplog.at_level(logging.WARNING, logger="backend.app.services.slicer_3mf_pad"):
        padded = pad_project_filaments(data, _slots(1))
    with zipfile.ZipFile(io.BytesIO(padded)) as zf:
        assert zf.read(SLICE_INFO).decode() == before
    assert any("filament_maps" in r.getMessage() for r in caplog.records)
