"""Mixed filament slots in 3MFs sliced by Bambu Studio's color mixing (#3901).

Bambu Studio 02.09.02.62 prints a "mixed" color on the P3C/H3C by alternating
thin sub-layers of physical filaments. A sliced file lists the physical slots as
``<filament>`` and each mix a plate uses as ``<mixed_filament>``; the ratios and
gradients live in ``project_settings.config``. Values below are trimmed from a
real P3C slice (a CMYKW calibration yacht).
"""

import io
import json
import zipfile

import pytest

from backend.app.utils.mixed_filaments import (
    MAX_AMS_MAPPING_LENGTH,
    extract_mixed_filaments_from_3mf,
    pad_mapping_for_mixed_slots,
    project_slot_count,
)

PROJECT = {
    "filament_colour": [
        "#FFFFFF",
        "#0090DA",
        "#E24585",
        "#FCE300",
        "#000000",
        "#6F517D",
        "#D26251",
        "#519E57",
        "#373737",
    ],
    "filament_is_mixed": ["0", "0", "0", "0", "0", "1", "1", "1", "1"],
    "filament_mixed_components": ["", "", "", "", "", "2,3", "3,4", "4,2", "1,5"],
    "filament_mixed_sublayer_ratios": [
        "",
        "",
        "",
        "",
        "",
        "0.5000,0.5000",
        "0.5000,0.5000",
        "0.5000,0.5000",
        "0.1000,0.9000",
    ],
    "filament_mixed_gradient": ["0", "0", "0", "0", "0", "1", "1", "1", "0"],
    "filament_mixed_gradient_range": ["", "", "", "", "", "0.9000,0.1000", "0.9000,0.1000", "0.9000,0.1000", ""],
}

# Plate 1 prints physical 1, 2, 3, 5 and mixes 6 and 9; plate 2 prints slot 1 and mix 9.
SLICE_INFO = """<?xml version="1.0" encoding="UTF-8"?><config>
<plate><metadata key="index" value="1"/>
<metadata key="filament_maps" value="1 1 1 1 1 1 1 1 1"/>
<filament id="1" type="PLA" color="#FFFFFF" used_g="9.3"/>
<filament id="2" type="PLA" color="#0090DA" used_g="1"/>
<filament id="3" type="PLA" color="#E24585" used_g="1"/>
<filament id="5" type="PLA" color="#000000" used_g="10.4"/>
<mixed_filament id="6" type="PLA" color="#6F517D" components="2,3"/>
<mixed_filament id="9" type="PLA" color="#373737" components="1,5"/>
</plate>
<plate><metadata key="index" value="2"/>
<filament id="1" type="PLA" color="#FFFFFF" used_g="2"/>
<mixed_filament id="9" type="PLA" color="#373737" components="1,5"/>
</plate></config>"""

NO_MIXES = """<?xml version="1.0" encoding="UTF-8"?><config>
<plate><metadata key="index" value="1"/>
<filament id="1" type="PLA" color="#FFFFFF" used_g="9.3"/>
</plate></config>"""


def _zip(slice_info: str | None, project: dict | None) -> zipfile.ZipFile:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if slice_info is not None:
            zf.writestr("Metadata/slice_info.config", slice_info)
        if project is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project))
    buf.seek(0)
    return zipfile.ZipFile(buf)


def _slots(mixes: list[dict]) -> list[int]:
    return [m["slot_id"] for m in mixes]


def _by_slot(mixes: list[dict], slot: int) -> dict:
    return next(m for m in mixes if m["slot_id"] == slot)


class TestExtractMixedFilaments:
    def test_plate_one_lists_its_mixes(self):
        mixes = extract_mixed_filaments_from_3mf(_zip(SLICE_INFO, PROJECT), plate_id=1)

        assert _slots(mixes) == [6, 9]
        assert _by_slot(mixes, 9) == {
            "slot_id": 9,
            "type": "PLA",
            "color": "#373737",
            "components": [1, 5],
            "ratios": [0.1, 0.9],
            "gradient": None,
        }

    def test_gradient_mix(self):
        mix = _by_slot(extract_mixed_filaments_from_3mf(_zip(SLICE_INFO, PROJECT), plate_id=1), 6)

        assert mix["components"] == [2, 3]
        assert mix["ratios"] == [0.5, 0.5]
        assert mix["gradient"] == {"start": 0.9, "end": 0.1}

    def test_plate_two_lists_only_what_it_prints(self):
        assert _slots(extract_mixed_filaments_from_3mf(_zip(SLICE_INFO, PROJECT), plate_id=2)) == [9]

    def test_union_without_plate(self):
        assert _slots(extract_mixed_filaments_from_3mf(_zip(SLICE_INFO, PROJECT))) == [6, 9]

    def test_unknown_plate_is_empty(self):
        assert extract_mixed_filaments_from_3mf(_zip(SLICE_INFO, PROJECT), plate_id=7) == []

    def test_no_project_settings_keeps_the_mix(self):
        mix = _by_slot(extract_mixed_filaments_from_3mf(_zip(SLICE_INFO, None), plate_id=1), 6)

        assert mix["components"] == [2, 3]
        assert mix["ratios"] == []
        assert mix["gradient"] is None

    def test_ratio_count_mismatch_gives_no_ratios(self):
        project = json.loads(json.dumps(PROJECT))
        project["filament_mixed_sublayer_ratios"][8] = "0.1000"

        mix = _by_slot(extract_mixed_filaments_from_3mf(_zip(SLICE_INFO, project), plate_id=1), 9)

        assert mix["components"] == [1, 5]
        assert mix["ratios"] == []

    def test_bad_entries_are_skipped(self):
        broken = SLICE_INFO.replace(
            "</plate>\n<plate>",
            '<mixed_filament id="x" type="PLA" color="#111111" components="1,2"/>\n'
            '<mixed_filament id="10" type="PLA" color="#222222" components="a,b"/>\n'
            "</plate>\n<plate>",
        )

        assert _slots(extract_mixed_filaments_from_3mf(_zip(broken, PROJECT), plate_id=1)) == [6, 9]

    def test_file_without_mixes(self):
        assert extract_mixed_filaments_from_3mf(_zip(NO_MIXES, PROJECT)) == []

    def test_no_slice_info(self):
        assert extract_mixed_filaments_from_3mf(_zip(None, PROJECT)) == []

    def test_unparseable_slice_info(self):
        assert extract_mixed_filaments_from_3mf(_zip("<config><plate>", PROJECT)) == []

    def test_slice_info_the_xml_parser_refuses(self):
        # defusedxml raises EntitiesForbidden (a ValueError) for an entity declaration.
        refused = '<?xml version="1.0"?><!DOCTYPE config [<!ENTITY x "y">]><config>&x;</config>'

        assert extract_mixed_filaments_from_3mf(_zip(refused, PROJECT)) == []
        assert project_slot_count(_zip(refused, None)) is None


class TestProjectSlotCount:
    def test_slot_count_from_colours(self):
        assert project_slot_count(_zip(SLICE_INFO, PROJECT)) == 9

    def test_slot_count_from_filament_maps(self):
        assert project_slot_count(_zip(SLICE_INFO, None)) == 9

    def test_slot_count_unknown(self):
        assert project_slot_count(_zip(NO_MIXES, None)) is None


class TestPadMapping:
    def test_pad_extends(self):
        assert pad_mapping_for_mixed_slots([38, 39, 41, 43, 37], 31) == [38, 39, 41, 43, 37] + [-1] * 26

    def test_pad_keeps_a_mapping_longer_than_the_project(self):
        assert pad_mapping_for_mixed_slots([1] * 31, 9) == [1] * 31

    def test_pad_equal_length_unchanged(self):
        assert pad_mapping_for_mixed_slots([1, -1], 2) == [1, -1]

    @pytest.mark.parametrize("slot_count", [32, 33, 35, 96])
    def test_pad_stops_at_the_printers_limit(self, slot_count):
        # Studio sends 32 entries for 8 physical slots and 27 mixes (#4089).
        physical = [36, 28, 30, 32, 34, 31, 29, 33]

        assert pad_mapping_for_mixed_slots(physical, slot_count) == physical + [-1] * 24

    def test_mapping_captured_at_the_limit_is_not_extended(self):
        captured = [36, 28, 30, 32, 34, 31, 29, 33] + [-1] * 24
        assert len(captured) == MAX_AMS_MAPPING_LENGTH

        assert pad_mapping_for_mixed_slots(captured, 35) is captured

    def test_long_mapping_with_only_mixes_after_the_limit_is_cut(self):
        physical = [36, 28, 30, 32, 34, 31, 29, 33]

        assert pad_mapping_for_mixed_slots(physical + [-1] * 27, 35) == physical + [-1] * 24

    @pytest.mark.parametrize("position", [32, 34])
    def test_long_mapping_with_a_real_slot_after_the_limit_is_unchanged(self, position):
        mapping = [36, 28, 30, 32, 34, 31, 29] + [-1] * 28
        mapping[position] = 33

        assert pad_mapping_for_mixed_slots(mapping, 35) is mapping
