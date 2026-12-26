"""Target-printer bounds for layout preflight must never be invented."""

import json
import zipfile
from io import BytesIO

import pytest

from backend.app.services.printer_bed import bed_bounds_from_3mf, bed_bounds_from_profile


@pytest.mark.parametrize("key", ["printable_area", "bed_shape"])
def test_preserves_nonzero_bed_origin_for_both_profile_formats(key):
    value = "20x15,276x15,276x215,20x215" if key == "bed_shape" else ["20x15", "276x15", "276x215", "20x215"]
    assert bed_bounds_from_profile({key: value}) == (20, 15, 276, 215)
    assert bed_bounds_from_profile(json.dumps({key: value})) == (20, 15, 276, 215)


@pytest.mark.parametrize(
    "profile",
    [{}, {"printable_area": []}, {"printable_area": "256x256"}, {"printable_area": ["0x0", "infx1", "1x1"]}, None],
)
def test_invalid_or_missing_area_is_not_replaced_by_a_guess(profile):
    assert bed_bounds_from_profile(profile) is None


def test_embedded_bed_area_is_read_without_touching_the_source():
    source = BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(
            "Metadata/project_settings.config", json.dumps({"printable_area": ["10x20", "210x20", "210x220", "10x220"]})
        )
    model = source.getvalue()
    assert bed_bounds_from_3mf(model) == (10, 20, 210, 220)
    assert source.getvalue() == model


def test_missing_or_invalid_embedded_settings_are_not_assumed_valid():
    assert bed_bounds_from_3mf(b"not zip") is None
    source = BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Metadata/project_settings.config", b"\x80")
    assert bed_bounds_from_3mf(source.getvalue()) is None
