"""Adding a filament to a mixed-color project through the slicer's remap (#3919).

Bambu Studio keeps the physical slots at 1..N and the mixes after them, so an
added physical filament goes in at N+1 and every mix moves up one. The slicer's
remap mode does the renumbering (objects, parts, paint); Bambuddy builds its
input and repairs the two per-slot settings the remap resets.
"""

import io
import json
import zipfile

import pytest

from backend.app.services.slicer_3mf_remap import (
    FilamentRemap,
    build_remap,
    is_remap_result,
    physical_slot_count,
    repair_after_remap,
)

# 3 physical slots, then two mixes; the gradient mix is per part.
PROJECT = {
    "filament_settings_id": ["PLA"] * 5,
    "filament_colour": ["#0090DA", "#E24585", "#FCE300", "#6F517D", "#D26251"],
    "filament_colour_type": ["2", "2", "2", "1", "1"],
    "filament_is_mixed": ["0", "0", "0", "1", "1"],
    "filament_mixed_components": ["", "", "", "1,2", "2,3"],
    "filament_mixed_sublayer_ratios": ["", "", "", "0.4000,0.6000", "0.5000,0.5000"],
    "filament_mixed_gradient": ["0", "0", "0", "0", "1"],
    "filament_mixed_gradient_range": ["", "", "", "", "0.9000,0.1000"],
    "filament_mixed_gradient_curve": ["", "", "", "", ""],
    "filament_mixed_gradient_per_part": ["0", "0", "0", "0", "1"],
}


def _3mf(project: dict | None = PROJECT, gcode: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        if project is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project))
        if gcode:
            zf.writestr("Metadata/plate_1.gcode", "; sliced")
    return buf.getvalue()


def _config(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return json.loads(zf.read("Metadata/project_settings.config"))


def test_physical_slot_count():
    assert physical_slot_count(_3mf()) == 3
    assert physical_slot_count(_3mf({"filament_settings_id": ["a", "b"]})) == 2
    assert physical_slot_count(_3mf(None)) is None


def test_build_remap_inserts_after_physical():
    remap = build_remap(_3mf(), ["#FF8000"])
    assert remap == FilamentRemap(
        old_to_new=[1, 2, 3, 5, 6],
        colours=["#0090DA", "#E24585", "#FCE300", "#FF8000", "#6F517D", "#D26251"],
        is_mixed=[False, False, False, False, True, True],
        components=["", "", "", "", "1,2", "2,3"],
        ratios=["", "", "", "", "0.4000,0.6000", "0.5000,0.5000"],
        gradient=[False, False, False, False, False, True],
        gradient_range=["", "", "", "", "", "0.9000,0.1000"],
        gradient_curve=["", "", "", "", "", ""],
    )


def test_build_remap_two_added():
    remap = build_remap(_3mf(), ["#FF8000", "#00FF00"])
    assert remap.old_to_new == [1, 2, 3, 6, 7]
    assert remap.colours[3:5] == ["#FF8000", "#00FF00"]
    assert remap.is_mixed == [False] * 5 + [True, True]


def test_build_remap_none_without_mixes():
    assert build_remap(_3mf({**PROJECT, "filament_is_mixed": ["0"] * 5}), ["#FF8000"]) is None
    assert build_remap(_3mf(None), ["#FF8000"]) is None


def test_build_remap_carries_edited_ratios():
    edited = {**PROJECT, "filament_mixed_sublayer_ratios": ["", "", "", "0.3000,0.7000", "0.5000,0.5000"]}
    assert build_remap(_3mf(edited), ["#FF8000"]).ratios[4] == "0.3000,0.7000"


def test_repair_restores_per_part_and_colour_type():
    remap = build_remap(_3mf(), ["#FF8000"])
    # What the slicer's remap writes: both reset for every slot.
    remapped = _3mf(
        {
            "filament_colour": remap.colours,
            "filament_colour_type": ["2"] * 6,
            "filament_mixed_gradient_per_part": ["0"] * 6,
            "filament_is_mixed": ["0", "0", "0", "0", "1", "1"],
        }
    )

    config = _config(repair_after_remap(_3mf(), remapped, remap))

    assert config["filament_mixed_gradient_per_part"] == ["0", "0", "0", "0", "0", "1"]
    assert config["filament_colour_type"] == ["2", "2", "2", "2", "1", "1"]
    assert config["filament_colour"] == remap.colours


def test_repair_leaves_other_entries():
    remap = build_remap(_3mf(), ["#FF8000"])
    remapped = _3mf({"filament_mixed_gradient_per_part": ["0"] * 6, "filament_colour_type": ["2"] * 6})
    out = repair_after_remap(_3mf(), remapped, remap)
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        assert zf.read("3D/3dmodel.model") == b"<model/>"


def test_is_remap_result():
    assert is_remap_result(_3mf({"filament_colour": ["#000000"] * 6}), 6) is True
    # An old sidecar ignores the remap and slices: G-code, and the old slot count.
    assert is_remap_result(_3mf({"filament_colour": ["#000000"] * 6}, gcode=True), 6) is False
    assert is_remap_result(_3mf({"filament_colour": ["#000000"] * 5}), 6) is False
    assert is_remap_result(b"not a zip", 6) is False


class TestRemapRequest:
    async def _call(self):
        import httpx

        from backend.app.services.slicer_api import SlicerApiService

        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = request.content
            return httpx.Response(status_code=200, content=_3mf())

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
        service = SlicerApiService("http://sidecar:3000", client=client)
        remap = build_remap(_3mf(), ["#FF8000"])
        result = await service.remap_filaments(
            model_bytes=_3mf(),
            model_filename="mixed.3mf",
            printer_profile_json="{}",
            process_profile_json="{}",
            filament_profile_jsons=["{}"] * 4,
            remap=remap,
        )
        return captured["body"], result, remap

    @pytest.mark.asyncio
    async def test_sends_the_remap_without_slicing(self):
        body, result, remap = await self._call()
        assert b'name="noSlice"\r\n\r\ntrue\r\n' in body
        assert b'name="exportType"\r\n\r\n3mf\r\n' in body
        assert f'name="filamentRemap"\r\n\r\n{remap.as_sidecar_json()}\r\n'.encode() in body
        assert body.count(b'name="filamentProfile"') == 4
        assert zipfile.is_zipfile(io.BytesIO(result))
