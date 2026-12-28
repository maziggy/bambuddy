"""Plate names from a 3MF's model_settings.config (#4146)."""

from __future__ import annotations

import io
import zipfile

from backend.app.services.slicer_3mf_convert import plate_names_in_3mf


def _three_mf(model_settings: str | None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        if model_settings is not None:
            zf.writestr("Metadata/model_settings.config", model_settings)
    return buf.getvalue()


def _plate(plate_id: str, name: str | None = None) -> str:
    named = f'<metadata key="plater_name" value="{name}"/>' if name is not None else ""
    return f'<plate><metadata key="plater_id" value="{plate_id}"/>{named}</plate>'


def test_named_plates_by_number():
    xml = f"<config>{_plate('1', 'Left rail')}{_plate('2')}{_plate('3', '  Back   cover ')}</config>"
    assert plate_names_in_3mf(_three_mf(xml)) == {1: "Left rail", 3: "Back cover"}


def test_a_blank_name_or_bad_id_is_left_out():
    xml = f"<config>{_plate('1', '   ')}{_plate('x', 'Lost')}</config>"
    assert plate_names_in_3mf(_three_mf(xml)) == {}


def test_no_settings_or_not_a_zip():
    assert plate_names_in_3mf(_three_mf(None)) == {}
    assert plate_names_in_3mf(b"not a zip") == {}
    assert plate_names_in_3mf(_three_mf("<config><plate>")) == {}
