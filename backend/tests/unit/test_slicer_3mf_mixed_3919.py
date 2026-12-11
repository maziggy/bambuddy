"""Mix edits from the Slice dialog, written into the copy sent to the slicer (#3919)."""

import io
import json
import zipfile

import pytest

from backend.app.schemas.slicer import MixedEdit
from backend.app.services.slicer_3mf_mixed import MixedEditError, apply_mixed_edits, has_mixed_slots

PROJECT = {
    "filament_colour": ["#0090DA", "#E24585", "#FCE300", "#6F517D", "#D26251"],
    "filament_is_mixed": ["0", "0", "0", "1", "1"],
    "filament_mixed_components": ["", "", "", "1,2", "2,3"],
    "filament_mixed_sublayer_ratios": ["", "", "", "0.5000,0.5000", "0.5000,0.5000"],
    "filament_mixed_gradient": ["0", "0", "0", "0", "1"],
    "filament_mixed_gradient_range": ["", "", "", "", "0.9000,0.1000"],
}


def _3mf(project: dict | None = PROJECT) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        if project is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project))
        zf.writestr("Metadata/model_settings.config", "<config/>", compress_type=zipfile.ZIP_STORED)
    return buf.getvalue()


def _config(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return json.loads(zf.read("Metadata/project_settings.config"))


def test_apply_ratio_edit():
    out = apply_mixed_edits(_3mf(), [MixedEdit(slot_id=4, ratios=[0.3, 0.7], color="#7A5A88")])
    config = _config(out)
    assert config["filament_mixed_sublayer_ratios"] == ["", "", "", "0.3000,0.7000", "0.5000,0.5000"]
    assert config["filament_colour"] == ["#0090DA", "#E24585", "#FCE300", "#7A5A88", "#D26251"]
    assert config["filament_mixed_gradient_range"] == PROJECT["filament_mixed_gradient_range"]


def test_apply_gradient_range_edit():
    out = apply_mixed_edits(_3mf(), [MixedEdit(slot_id=5, gradient_range=(0.8, 0.2), color="#C06A50")])
    config = _config(out)
    assert config["filament_mixed_gradient_range"][4] == "0.8000,0.2000"
    assert config["filament_mixed_sublayer_ratios"][4] == "0.5000,0.5000"
    assert config["filament_colour"][4] == "#C06A50"


def test_no_edits_returns_same_bytes():
    data = _3mf()
    assert apply_mixed_edits(data, []) is data


def test_entries_keep_order_and_bytes():
    data = _3mf()
    out = apply_mixed_edits(data, [MixedEdit(slot_id=4, ratios=[0.3, 0.7], color="#7A5A88")])
    with zipfile.ZipFile(io.BytesIO(data)) as before, zipfile.ZipFile(io.BytesIO(out)) as after:
        assert after.namelist() == before.namelist()
        assert after.read("3D/3dmodel.model") == before.read("3D/3dmodel.model")
        assert after.getinfo("Metadata/model_settings.config").compress_type == zipfile.ZIP_STORED


@pytest.mark.parametrize(
    "edit, message",
    [
        (MixedEdit(slot_id=2, ratios=[0.5, 0.5], color="#000000"), "not a mixed"),
        (MixedEdit(slot_id=9, ratios=[0.5, 0.5], color="#000000"), "not a mixed"),
        (MixedEdit(slot_id=4, ratios=[0.2, 0.3, 0.5], color="#000000"), "2 components"),
        (MixedEdit(slot_id=4, ratios=[0.0, 1.0], color="#000000"), "above 0"),
        (MixedEdit(slot_id=4, ratios=[0.4, 0.4], color="#000000"), "add up to 1"),
        (MixedEdit(slot_id=4, gradient_range=(0.8, 0.2), color="#000000"), "not a gradient"),
        (MixedEdit(slot_id=5, ratios=[0.5, 0.5], color="#000000"), "gradient"),
        (MixedEdit(slot_id=5, gradient_range=(1.0, 0.2), color="#000000"), "between 0 and 1"),
    ],
)
def test_rejects_invalid_edits(edit, message):
    with pytest.raises(MixedEditError, match=message):
        apply_mixed_edits(_3mf(), [edit])


def test_rejects_edits_without_project_settings():
    with pytest.raises(MixedEditError, match="not a mixed"):
        apply_mixed_edits(_3mf(None), [MixedEdit(slot_id=4, ratios=[0.5, 0.5], color="#000000")])


def test_mixed_edit_needs_exactly_one_change():
    with pytest.raises(ValueError):
        MixedEdit(slot_id=4, color="#000000")
    with pytest.raises(ValueError):
        MixedEdit(slot_id=4, ratios=[0.5, 0.5], gradient_range=(0.2, 0.8), color="#000000")
    with pytest.raises(ValueError):
        MixedEdit(slot_id=4, ratios=[0.5, 0.5], color="red")


def test_has_mixed_slots():
    assert has_mixed_slots(_3mf()) is True
    assert has_mixed_slots(_3mf({"filament_is_mixed": ["0", "0"]})) is False
    assert has_mixed_slots(_3mf(None)) is False
    assert has_mixed_slots(b"not a zip") is False
