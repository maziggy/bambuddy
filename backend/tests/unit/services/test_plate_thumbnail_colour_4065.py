"""A plate thumbnail shows the colour the plate was sliced in (#4065).

The rendered preview was always Bambu green, and an image carried over from
the source kept its old colour after the slice changed the filament's.
"""

import io
import json
import zipfile

from backend.app.services import plate_thumbnail

_TRIANGLE_MODEL = (
    '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
    '<object id="1" type="model"><mesh><vertices>'
    '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/>'
    '<vertex x="0" y="0" z="10"/></vertices><triangles>'
    '<triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>'
    '<triangle v1="0" v2="2" v3="3"/><triangle v1="1" v2="2" v3="3"/>'
    '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>'
)
_MODEL_SETTINGS = (
    '<config><plate><metadata key="plater_id" value="1"/><model_instance>'
    '<metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/>'
    "</model_instance></plate></config>"
)
_OLD_IMAGE = b"old-studio-render"


def _slice_info(filaments: list[tuple[int, str, float]]) -> str:
    rows = "".join(
        f'<filament id="{slot}" type="PLA" color="{colour}" used_m="{grams}" used_g="{grams}"/>'
        for slot, colour, grams in filaments
    )
    return f'<config><plate><metadata key="index" value="1"/>{rows}</plate></config>'


def _sliced(filaments, *, with_image: bool) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", _TRIANGLE_MODEL)
        zf.writestr("Metadata/model_settings.config", _MODEL_SETTINGS)
        zf.writestr("Metadata/plate_1.gcode", b"G1")
        zf.writestr("Metadata/slice_info.config", _slice_info(filaments))
        if with_image:
            zf.writestr("Metadata/plate_1.png", _OLD_IMAGE)
            zf.writestr("Metadata/plate_1_small.png", _OLD_IMAGE)
    return buf.getvalue()


def _source(colours: list[str] | None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", _TRIANGLE_MODEL)
        if colours is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": colours}))
    return buf.getvalue()


def _recording_render(monkeypatch):
    calls: list[str] = []

    def render(_blob, *, instance_indexes=None, colour=plate_thumbnail._BAMBU_GREEN):
        calls.append(colour)
        return f"large-{colour}".encode(), f"small-{colour}".encode()

    monkeypatch.setattr(plate_thumbnail, "_render_model_thumbnails", render)
    return calls


def _image(blob: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        return zf.read("Metadata/plate_1.png")


class TestAMissingImage:
    def test_is_rendered_in_the_one_filaments_colour(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        out = plate_thumbnail.inject_plate_thumbnails_if_missing(_sliced([(1, "#0056B8FF", 2.0)], with_image=False))
        assert calls == ["#0056B8"]
        assert _image(out) == b"large-#0056B8"

    def test_a_multi_colour_plate_stays_green(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        plate_thumbnail.inject_plate_thumbnails_if_missing(
            _sliced([(1, "#0056B8", 2.0), (2, "#FF0000", 1.0)], with_image=False)
        )
        assert calls == [plate_thumbnail._BAMBU_GREEN]

    def test_an_unused_filament_does_not_count(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        plate_thumbnail.inject_plate_thumbnails_if_missing(
            _sliced([(1, "#0056B8", 2.0), (2, "#FF0000", 0.0)], with_image=False)
        )
        assert calls == ["#0056B8"]


class TestAnImageFromTheSource:
    def test_is_re_rendered_when_the_slice_changed_the_colour(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        out = plate_thumbnail.inject_plate_thumbnails_if_missing(
            _sliced([(1, "#0056B8", 2.0)], with_image=True), source_bytes=_source(["#008030"])
        )
        assert calls == ["#0056B8"]
        assert _image(out) == b"large-#0056B8"

    def test_is_kept_when_the_colour_is_unchanged(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        out = plate_thumbnail.inject_plate_thumbnails_if_missing(
            _sliced([(1, "#0056B8", 2.0)], with_image=True), source_bytes=_source(["#0056b8ff"])
        )
        assert calls == []
        assert _image(out) == _OLD_IMAGE

    def test_compares_the_slot_the_plate_prints_with(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        # Slot 2 kept its colour; slot 1, which the plate does not use, changed.
        out = plate_thumbnail.inject_plate_thumbnails_if_missing(
            _sliced([(2, "#FF0000", 2.0)], with_image=True), source_bytes=_source(["#00FF00", "#FF0000"])
        )
        assert calls == []
        assert _image(out) == _OLD_IMAGE

    def test_is_kept_when_the_source_has_no_colour(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        out = plate_thumbnail.inject_plate_thumbnails_if_missing(
            _sliced([(1, "#0056B8", 2.0)], with_image=True), source_bytes=_source(None)
        )
        assert calls == []
        assert _image(out) == _OLD_IMAGE

    def test_is_kept_on_a_multi_colour_plate(self, monkeypatch):
        calls = _recording_render(monkeypatch)
        out = plate_thumbnail.inject_plate_thumbnails_if_missing(
            _sliced([(1, "#0056B8", 2.0), (2, "#FF0000", 1.0)], with_image=True),
            source_bytes=_source(["#008030", "#00FF00"]),
        )
        assert calls == []
        assert _image(out) == _OLD_IMAGE


def test_the_real_render_uses_the_colour():
    out = plate_thumbnail.inject_plate_thumbnails_if_missing(_sliced([(1, "#0056B8", 2.0)], with_image=False))
    from PIL import Image

    pixels = Image.open(io.BytesIO(_image(out))).convert("RGB").getdata()
    # Saturated pixels only: the dark background dominates the average.
    saturated = [p for p in pixels if max(p) - min(p) > 25]
    assert saturated
    r, g, b = (sum(c[i] for c in saturated) / len(saturated) for i in range(3))
    assert b > r and b > g


def _two_plates(*, plate_2_mappable: bool) -> bytes:
    """Plate 1 keeps a source image and changed colour; plate 2 has no image."""
    object_2 = "1" if plate_2_mappable else "99"  # 99 is in no build item
    settings = (
        '<config><plate><metadata key="plater_id" value="1"/><model_instance>'
        '<metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/>'
        '</model_instance></plate><plate><metadata key="plater_id" value="2"/><model_instance>'
        f'<metadata key="object_id" value="{object_2}"/><metadata key="instance_id" value="0"/>'
        "</model_instance></plate></config>"
    )
    slice_info = (
        '<config><plate><metadata key="index" value="1"/>'
        '<filament id="1" color="#0056B8" used_m="1" used_g="1"/></plate>'
        '<plate><metadata key="index" value="2"/>'
        '<filament id="1" color="#0056B8" used_m="1" used_g="1"/></plate></config>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", _TRIANGLE_MODEL)
        zf.writestr("Metadata/model_settings.config", settings)
        zf.writestr("Metadata/slice_info.config", slice_info)
        for plate in (1, 2):
            zf.writestr(f"Metadata/plate_{plate}.gcode", b"G1")
        zf.writestr("Metadata/plate_1.png", _OLD_IMAGE)
        zf.writestr("Metadata/plate_1_small.png", _OLD_IMAGE)
    return buf.getvalue()


def test_a_missing_plate_still_gets_the_whole_model_when_another_is_recoloured(monkeypatch):
    calls: list[tuple[object, str]] = []

    def render(_blob, *, instance_indexes=None, colour=plate_thumbnail._BAMBU_GREEN):
        calls.append((instance_indexes, colour))
        tag = "whole" if instance_indexes is None else "plate"
        return f"{tag}-large".encode(), f"{tag}-small".encode()

    monkeypatch.setattr(plate_thumbnail, "_render_model_thumbnails", render)
    out = plate_thumbnail.inject_plate_thumbnails_if_missing(
        _two_plates(plate_2_mappable=False), source_bytes=_source(["#008030"])
    )
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        assert zf.read("Metadata/plate_1.png") == b"plate-large"
        assert zf.read("Metadata/plate_2.png") == b"whole-large"
    assert calls == [({0}, "#0056B8"), (None, "#0056B8")]


def test_missing_plates_in_different_colours_get_one_green_render(monkeypatch):
    calls = _recording_render(monkeypatch)
    slice_info = (
        '<config><plate><metadata key="index" value="1"/>'
        '<filament id="1" color="#0056B8" used_m="1" used_g="1"/></plate>'
        '<plate><metadata key="index" value="2"/>'
        '<filament id="2" color="#FF0000" used_m="1" used_g="1"/></plate></config>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", _TRIANGLE_MODEL)
        zf.writestr("Metadata/slice_info.config", slice_info)
        zf.writestr("Metadata/plate_1.gcode", b"G1")
        zf.writestr("Metadata/plate_2.gcode", b"G1")
    plate_thumbnail.inject_plate_thumbnails_if_missing(buf.getvalue())
    assert calls == [plate_thumbnail._BAMBU_GREEN]


class TestDarkFilament:
    def test_black_is_lifted_to_stay_visible(self):
        lifted = plate_thumbnail._visible_colour("#000000")
        assert lifted != "#000000"
        r, g, b = (int(lifted[i : i + 2], 16) for i in (1, 3, 5))
        assert r == g == b and r > 0x40

    def test_a_dark_colour_keeps_its_hue(self):
        r, g, b = (int(plate_thumbnail._visible_colour("#00002A")[i : i + 2], 16) for i in (1, 3, 5))
        assert b > r and b > g

    def test_a_light_colour_is_unchanged(self):
        assert plate_thumbnail._visible_colour("#00AE42") == "#00AE42"
        assert plate_thumbnail._visible_colour("#FFFFFF") == "#FFFFFF"

    def test_the_real_render_of_a_black_plate_shows_the_model(self):
        from PIL import Image

        out = plate_thumbnail.inject_plate_thumbnails_if_missing(_sliced([(1, "#000000", 2.0)], with_image=False))
        pixels = list(Image.open(io.BytesIO(_image(out))).convert("RGB").getdata())
        background = (0x1A, 0x1A, 0x1A)
        assert sum(1 for p in pixels if max(abs(a - b) for a, b in zip(p, background, strict=True)) > 30) > 50
