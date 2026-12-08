"""Mixed filaments in unsliced Bambu Studio projects (#3919).

A project that has not been sliced yet carries its mixes only in
``project_settings.config``: there is no ``<mixed_filament>`` in
``slice_info.config``. Studio keeps the physical slots at 1..N and the mixes
after them.
"""

import io
import json
import zipfile

from backend.app.utils.mixed_filaments import (
    extract_mixed_filaments_from_3mf,
    mixed_slot_ids,
    project_mixed_filaments,
    with_mix_components,
)
from backend.app.utils.threemf_tools import extract_project_filaments_from_3mf

PROJECT = {
    "filament_type": ["PLA", "PLA", "PLA", "PLA", "PLA"],
    "filament_colour": ["#0090DA", "#E24585", "#FCE300", "#6F517D", "#D26251"],
    "filament_is_mixed": ["0", "0", "0", "1", "1"],
    "filament_mixed_components": ["", "", "", "1,2", "2,3"],
    "filament_mixed_sublayer_ratios": ["", "", "", "0.4000,0.6000", "0.5000,0.5000"],
    "filament_mixed_gradient": ["0", "0", "0", "0", "1"],
    "filament_mixed_gradient_range": ["", "", "", "", "0.9000,0.1000"],
}

# An unsliced Studio project still has a slice_info.config, with no filaments in it.
EMPTY_SLICE_INFO = (
    '<?xml version="1.0" encoding="UTF-8"?><config><plate><metadata key="index" value="1"/></plate></config>'
)


def _zip(project: dict | None = PROJECT, slice_info: str | None = EMPTY_SLICE_INFO) -> zipfile.ZipFile:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if project is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project))
        if slice_info is not None:
            zf.writestr("Metadata/slice_info.config", slice_info)
    buf.seek(0)
    return zipfile.ZipFile(buf)


def test_unsliced_project_mixes_from_project_settings():
    mixes = project_mixed_filaments(_zip())
    assert [m["slot_id"] for m in mixes] == [4, 5]
    assert mixes[0] == {
        "slot_id": 4,
        "type": "PLA",
        "color": "#6F517D",
        "components": [1, 2],
        "ratios": [0.4, 0.6],
        "gradient": None,
    }
    assert mixes[1]["gradient"] == {"start": 0.9, "end": 0.1}


def test_slice_info_reader_finds_no_mixes_in_an_unsliced_project():
    # A sliced plate that lists no mixes prints none; the project reader is separate.
    assert extract_mixed_filaments_from_3mf(_zip(), plate_id=1) == []


def test_unsliced_mixes_filtered_by_used_slots():
    mixes = project_mixed_filaments(_zip(), used_slots={1, 2, 4})
    assert [m["slot_id"] for m in mixes] == [4]


def test_unsliced_mix_without_components_is_skipped():
    project = {**PROJECT, "filament_mixed_components": ["", "", "", "", "2,3"]}
    assert [m["slot_id"] for m in project_mixed_filaments(_zip(project))] == [5]


def test_project_without_mixes_gives_none():
    project = {"filament_colour": ["#FFFFFF", "#000000"], "filament_is_mixed": ["0", "0"]}
    assert project_mixed_filaments(_zip(project)) == []


def test_sliced_file_still_reads_slice_info():
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?><config><plate><metadata key="index" value="1"/>'
        '<filament id="1" type="PLA" color="#0090DA" used_g="1"/>'
        '<mixed_filament id="4" type="PLA" color="#6F517D" components="1,2"/>'
        "</plate></config>"
    )
    # Only what the plate lists, even though the project also defines slot 5.
    assert [m["slot_id"] for m in extract_mixed_filaments_from_3mf(_zip(slice_info=slice_info), plate_id=1)] == [4]


def test_project_filaments_skip_mixed():
    rows = extract_project_filaments_from_3mf(_zip())
    assert [r["slot_id"] for r in rows] == [1, 2, 3]
    assert rows[1]["color"] == "#E24585"


def test_mixed_slot_ids():
    assert mixed_slot_ids(_zip()) == {4, 5}
    assert mixed_slot_ids(_zip(project=None)) == set()


def test_with_mix_components():
    mixes = project_mixed_filaments(_zip())
    assert with_mix_components({4}, mixes) == {4, 1, 2}
    assert with_mix_components({3}, mixes) == {3}
