"""Slicing a mixed-color project (#3919): mix edits reach the slicer, Orca refuses.

Both the library and the archive slice routes go through
``_run_slicer_with_fallback``, so the behaviour is tested there once.
"""

import contextlib
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.app.api.routes.library import _run_slicer_with_fallback
from backend.app.core.printer_scope import ALL_PRINTERS
from backend.app.schemas.slicer import MixedEdit, PresetRef, SliceRequest
from backend.tests._fixtures.filament_padding_3826 import make_3mf

PLA = "Bambu PLA Basic @BBL P3C"


def mixed_3mf() -> bytes:
    """The single-filament P3C fixture grown to two physical slots and one mix of them."""
    source = make_3mf("p3c_single")
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "Metadata/project_settings.config":
                config = json.loads(data)
                for key, value in config.items():
                    if isinstance(value, list) and len(value) == 1 and key.startswith("filament_"):
                        config[key] = value * 3
                config["filament_colour"] = ["#0090DA", "#E24585", "#6F517D"]
                config["filament_is_mixed"] = ["0", "0", "1"]
                config["filament_mixed_components"] = ["", "", "1,2"]
                config["filament_mixed_sublayer_ratios"] = ["", "", "0.5000,0.5000"]
                config["filament_mixed_gradient"] = ["0", "0", "0"]
                config["filament_mixed_gradient_range"] = ["", "", ""]
                data = json.dumps(config).encode()
            dst.writestr(info, data)
    return out.getvalue()


def _config(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return json.loads(zf.read("Metadata/project_settings.config"))


def remapped_3mf(*, gcode: bool = False) -> bytes:
    """What the sidecar's remap returns for ``mixed_3mf`` plus one added filament:
    the mix moved from slot 3 to 4, with the two settings Studio resets."""
    source = mixed_3mf()
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "Metadata/project_settings.config":
                config = json.loads(data)
                for key, value in config.items():
                    if isinstance(value, list) and len(value) == 3 and key.startswith("filament_"):
                        config[key] = value[:2] + [value[0]] + value[2:]
                config["filament_colour"] = ["#0090DA", "#E24585", "#FF8000", "#6F517D"]
                config["filament_is_mixed"] = ["0", "0", "0", "1"]
                config["filament_mixed_components"] = ["", "", "", "1,2"]
                config["filament_mixed_gradient_per_part"] = ["0", "0", "0", "0"]
                config["filament_colour_type"] = ["2", "2", "2", "2"]
                data = json.dumps(config).encode()
            dst.writestr(info, data)
        if gcode:
            dst.writestr("Metadata/plate_1.gcode", "; sliced")
    return out.getvalue()


# The mocked sidecar client of the last ``_slice``, for a call that raises.
LAST_SERVICE: list = []


async def _slice(
    source: bytes,
    *,
    slicer: str = "bambu_studio",
    raise_errors: bool = False,
    presets: int = 2,
    remap_returns: bytes | None = None,
    **request_fields,
):
    from backend.app.services import preset_resolver, slicer_api as slicer_api_module

    request = SliceRequest(
        printer_preset=PresetRef(source="standard", id="Bambu Lab P3C 0.4 nozzle"),
        process_preset=PresetRef(source="standard", id="0.20mm Standard @BBL P3C"),
        filament_presets=request_fields.pop("filament_presets", None)
        or [PresetRef(source="standard", id=PLA)] * presets,
        plate=1,
        **request_fields,
    )
    service = MagicMock()
    service.close = AsyncMock()
    LAST_SERVICE[:] = [service]
    service.slice_with_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))
    service.slice_without_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))
    service.remap_filaments = AsyncMock(
        side_effect=remap_returns if isinstance(remap_returns, Exception) else None,
        return_value=remap_returns,
    )

    settings = {
        "preferred_slicer": slicer,
        "bambu_studio_api_url": "http://sidecar:3000",
        "orcaslicer_api_url": "http://orca:3000",
    }

    async def _setting(_db, key):
        return settings.get(key)

    async def _resolve(_db, _user, ref, slot):
        return preset_resolver._resolve_standard(ref, slot)

    with (
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(side_effect=_setting)),
        patch("backend.app.services.preset_resolver.resolve_preset_ref", new=AsyncMock(side_effect=_resolve)),
        patch("backend.app.services.slicer_3mf_convert.extract_source_printer_model", return_value=None),
        patch("backend.app.api.routes.library._resolve_target_printer_model", new=AsyncMock(return_value=None)),
        patch.object(slicer_api_module, "SlicerApiService", return_value=service),
        patch.object(slicer_api_module, "get_stall_timeout_seconds", new=AsyncMock(return_value=60.0)),
        patch("backend.app.services.filament_map.auto_filament_map", new=AsyncMock(return_value=None)),
        patch("backend.app.services.nozzle_fit.fitted_nozzles_for", new=AsyncMock(return_value=[])),
        patch("backend.app.services.nozzle_volume_type.auto_nozzle_volume_type", new=AsyncMock(return_value=None)),
        contextlib.nullcontext() if raise_errors else contextlib.suppress(Exception),
    ):
        await _run_slicer_with_fallback(
            SimpleNamespace(get=AsyncMock(return_value=None)),
            model_bytes=source,
            model_filename="mixed.3mf",
            request=request,
            current_user_id=None,
            printer_scope=ALL_PRINTERS,
        )
    return service


EDIT = MixedEdit(slot_id=3, ratios=[0.4, 0.6], color="#7A5A88")


@pytest.mark.asyncio
class TestMixedEdits:
    async def test_edit_reaches_the_slicer(self):
        service = await _slice(mixed_3mf(), mixed_edits=[EDIT])

        sent = _config(service.slice_with_profiles.await_args.kwargs["model_bytes"])
        assert sent["filament_mixed_sublayer_ratios"][2] == "0.4000,0.6000"
        assert sent["filament_colour"][2] == "#7A5A88"

    async def test_edit_reaches_the_slicer_with_the_files_own_settings(self):
        service = await _slice(mixed_3mf(), mixed_edits=[EDIT], use_embedded_settings=True)

        sent = _config(service.slice_without_profiles.await_args.kwargs["model_bytes"])
        assert sent["filament_mixed_sublayer_ratios"][2] == "0.4000,0.6000"

    async def test_the_source_bytes_are_not_changed(self):
        source = mixed_3mf()
        before = bytes(source)
        await _slice(source, mixed_edits=[EDIT])
        assert source == before

    async def test_an_edit_that_does_not_fit_is_a_400(self):
        bad = MixedEdit(slot_id=1, ratios=[0.4, 0.6], color="#7A5A88")
        with pytest.raises(HTTPException) as caught:
            await _slice(mixed_3mf(), mixed_edits=[bad], raise_errors=True)
        assert caught.value.status_code == 400
        assert "not a mixed filament" in caught.value.detail


@pytest.mark.asyncio
class TestOrca:
    async def test_orca_refuses_a_mixed_project(self):
        with pytest.raises(HTTPException) as caught:
            await _slice(mixed_3mf(), slicer="orcaslicer", raise_errors=True)
        assert caught.value.status_code == 400
        assert "OrcaSlicer can't slice mixed-color filaments" in caught.value.detail

    async def test_orca_still_slices_other_projects(self):
        service = await _slice(make_3mf("p3c_single"), slicer="orcaslicer")
        assert service.slice_with_profiles.await_count == 1


def _with_per_part(data: bytes) -> bytes:
    """``mixed_3mf`` with its mix set per part and shown as a mix (colour type 1)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            payload = src.read(info)
            if info.filename == "Metadata/project_settings.config":
                config = json.loads(payload)
                config["filament_mixed_gradient_per_part"] = ["0", "0", "1"]
                config["filament_colour_type"] = ["2", "2", "1"]
                payload = json.dumps(config).encode()
            dst.writestr(info, payload)
    return out.getvalue()


# An added slot survives the slot trim only when the process prints with it (#3826).
INTERFACE_ON_3 = {"support_interface_filament": "3", "enable_support": "1"}


@pytest.mark.asyncio
class TestAddedFilament:
    """An added filament goes in after the physical slots, through the slicer's remap."""

    async def test_remap_then_slice_with_the_repaired_project(self):
        service = await _slice(
            _with_per_part(mixed_3mf()),
            presets=3,
            filament_colours=["#0090DA", "#E24585", "#FF8000"],
            process_overrides=INTERFACE_ON_3,
            remap_returns=remapped_3mf(),
        )

        remap = service.remap_filaments.await_args.kwargs["remap"]
        assert remap.old_to_new == [1, 2, 4]
        assert remap.colours == ["#0090DA", "#E24585", "#FF8000", "#6F517D"]
        assert len(service.remap_filaments.await_args.kwargs["filament_profile_jsons"]) == 3

        kwargs = service.slice_with_profiles.await_args.kwargs
        assert len(kwargs["filament_profile_jsons"]) == 3
        sent = _config(kwargs["model_bytes"])
        assert sent["filament_is_mixed"] == ["0", "0", "0", "1"]
        # The two settings the remap resets are back at the mix's new slot.
        assert sent["filament_mixed_gradient_per_part"] == ["0", "0", "0", "1"]
        assert sent["filament_colour_type"] == ["2", "2", "2", "1"]

    async def test_a_mix_edit_goes_through_the_remap(self):
        service = await _slice(
            mixed_3mf(),
            presets=3,
            filament_colours=["#0090DA", "#E24585", "#FF8000"],
            process_overrides=INTERFACE_ON_3,
            remap_returns=remapped_3mf(),
            mixed_edits=[EDIT],
        )

        assert service.remap_filaments.await_args.kwargs["remap"].ratios[3] == "0.4000,0.6000"

    async def test_an_old_sidecar_that_slices_instead_is_a_400(self):
        with pytest.raises(HTTPException) as caught:
            await _slice(
                mixed_3mf(),
                presets=3,
                filament_colours=["#0090DA", "#E24585", "#FF8000"],
                process_overrides=INTERFACE_ON_3,
                remap_returns=remapped_3mf(gcode=True),
                raise_errors=True,
            )
        assert caught.value.status_code == 400
        assert "needs an updated Bambu Studio sidecar" in caught.value.detail

    @pytest.mark.parametrize(
        "error, status",
        [("SlicerApiUnavailableError", 502), ("SlicerTimeoutError", 504)],
    )
    async def test_a_sidecar_that_is_down_during_the_remap(self, error, status):
        from backend.app.services import slicer_api as slicer_api_module

        with pytest.raises(HTTPException) as caught:
            await _slice(
                mixed_3mf(),
                presets=3,
                filament_colours=["#0090DA", "#E24585", "#FF8000"],
                process_overrides=INTERFACE_ON_3,
                remap_returns=getattr(slicer_api_module, error)("down"),
                raise_errors=True,
            )
        assert caught.value.status_code == status
        assert LAST_SERVICE[0].close.await_count == 1

    async def test_no_remap_without_an_added_filament(self):
        service = await _slice(mixed_3mf(), presets=2)

        assert service.remap_filaments.await_count == 0
        assert len(service.slice_with_profiles.await_args.kwargs["filament_profile_jsons"]) == 2


def _object_on(data: bytes, slot: int) -> bytes:
    """``data`` with its one object printed on ``slot``."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            payload = src.read(info)
            if info.filename == "Metadata/model_settings.config":
                payload = payload.replace(b'key="extruder" value="1"', f'key="extruder" value="{slot}"'.encode())
            dst.writestr(info, payload)
    return out.getvalue()


class TestFilamentsUsedThroughAMix:
    """A plate that prints only a mix uses its components' spools (#3919 review)."""

    def test_the_plate_uses_the_mix_components(self):
        from backend.app.services.slicer_3mf_convert import plate_used_slots

        assert plate_used_slots(_object_on(mixed_3mf(), 3), 1, set()) == {1, 2, 3}

    @pytest.mark.asyncio
    async def test_each_component_keeps_its_own_preset(self):
        PETG = "Bambu PETG HF @BBL P3C"
        # Slot 1 prints the interface, so it is the plate's lowest used slot: before
        # #3919's fix, slot 2 (used only through the mix) took slot 1's preset.
        service = await _slice(
            _object_on(mixed_3mf(), 3),
            filament_presets=[PresetRef(source="standard", id=PLA), PresetRef(source="standard", id=PETG)],
            process_overrides={"support_interface_filament": "1", "enable_support": "1"},
        )

        jsons = service.slice_with_profiles.await_args.kwargs["filament_profile_jsons"]
        assert PETG in jsons[1]
