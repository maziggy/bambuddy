"""#3826: slicing with more filaments than the 3MF's project defines.

A slice has a slot if the file has it, the user added it, or the process
settings print with it. Every other slot past the file's own is trimmed, and
an added slot that survives is padded into the project config the CLI reads.
"""

import contextlib
import io
import json
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from backend.app.api.routes import library
from backend.app.api.routes.library import _run_slicer_with_fallback
from backend.app.core.printer_scope import ALL_PRINTERS
from backend.app.schemas.slicer import PresetRef, SliceRequest
from backend.app.schemas.slicer_pipeline import SlicerPipelineCreate, SlicerPipelineResponse, SlicerPipelineUpdate
from backend.app.services.slicer_3mf_pad import slot_count_for_slice
from backend.tests._fixtures.filament_padding_3826 import make_3mf

PLA, PETG = "Bambu PLA Basic @BBL P3C", "Bambu PETG HF @BBL P3C"


@pytest.mark.parametrize(
    ("file_slots", "process_slots", "requested", "expected"),
    [
        (1, set(), 4, 1),
        (1, {2}, 4, 2),
        (1, {3}, 4, 3),
        (None, set(), 4, 4),
        # A project config with an empty filament_settings_id has no count to fit to.
        (0, set(), 3, 3),
        (2, {5}, 3, 3),
        (4, set(), 4, 4),
    ],
)
def test_slot_count_for_slice(file_slots, process_slots, requested, expected):
    assert slot_count_for_slice(file_slots, process_slots, requested) == expected


def test_slot_count_without_readable_process_slots():
    assert slot_count_for_slice(1, None, 3) == 1


def _refs(count: int) -> list[dict]:
    return [{"source": "standard", "id": PLA}] * count


class TestFilamentCap:
    """Every requested slot's preset is resolved before the trim, so the list
    is capped at the dialog's 16."""

    _PRESETS = {
        "printer_preset": {"source": "standard", "id": "Bambu Lab P3C 0.4 nozzle"},
        "process_preset": {"source": "standard", "id": "0.20mm Standard @BBL P3C"},
    }

    def test_slice_takes_16(self):
        assert len(SliceRequest(**self._PRESETS, filament_presets=_refs(16)).filament_presets) == 16

    def test_slice_refuses_17(self):
        with pytest.raises(ValidationError, match="filament_presets"):
            SliceRequest(**self._PRESETS, filament_presets=_refs(17))

    def test_pipeline_create_and_update_refuse_17(self):
        with pytest.raises(ValidationError, match="filament_presets"):
            SlicerPipelineCreate(name="p", **self._PRESETS, filament_presets=_refs(17))
        with pytest.raises(ValidationError, match="filament_presets"):
            SlicerPipelineUpdate(filament_presets=_refs(17))

    def test_a_stored_pipeline_over_the_cap_still_reads_back(self):
        response = SlicerPipelineResponse(
            id=1,
            created_by=None,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            name="p",
            **self._PRESETS,
            filament_presets=_refs(17),
        )
        assert len(response.filament_presets) == 17


def _project_config(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return json.loads(zf.read("Metadata/project_settings.config"))


async def _slice(
    source: bytes, names: list[str], *, filename: str = "part.3mf", printer_model: str | None = None, **request_fields
):
    """The slicer service mock, and the bytes the sanitizer handed on.

    ``printer_model`` is the source and the target printer both; set, a CLI
    failure falls back to the file's embedded settings.
    """
    from backend.app.services import preset_resolver, slicer_api as slicer_api_module

    request = SliceRequest(
        printer_preset=PresetRef(source="standard", id="Bambu Lab P3C 0.4 nozzle"),
        process_preset=PresetRef(source="standard", id="0.20mm Standard @BBL P3C"),
        filament_presets=[PresetRef(source="standard", id=name) for name in names],
        plate=1,
        **request_fields,
    )
    service = MagicMock()
    service.close = AsyncMock()
    service.slice_with_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))
    service.slice_without_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))

    async def _setting(_db, key):
        return {"preferred_slicer": "bambu_studio", "bambu_studio_api_url": "http://sidecar:3000"}.get(key)

    async def _resolve(_db, _user, ref, slot):
        return preset_resolver._resolve_standard(ref, slot)

    sanitized: list[bytes] = []
    real_sanitize = library.sanitize_project_settings_sentinels

    def _sanitize(data):
        sanitized.append(real_sanitize(data))
        return sanitized[-1]

    with (
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(side_effect=_setting)),
        patch("backend.app.services.preset_resolver.resolve_preset_ref", new=AsyncMock(side_effect=_resolve)),
        patch("backend.app.services.slicer_3mf_convert.extract_source_printer_model", return_value=printer_model),
        patch(
            "backend.app.api.routes.library._resolve_target_printer_model",
            new=AsyncMock(return_value=printer_model),
        ),
        patch("backend.app.api.routes.library.sanitize_project_settings_sentinels", side_effect=_sanitize),
        patch.object(slicer_api_module, "SlicerApiService", return_value=service),
        patch.object(slicer_api_module, "get_stall_timeout_seconds", new=AsyncMock(return_value=60.0)),
        patch("backend.app.services.filament_map.auto_filament_map", new=AsyncMock(return_value=None)),
        patch("backend.app.services.nozzle_fit.fitted_nozzles_for", new=AsyncMock(return_value=[])),
        patch("backend.app.services.nozzle_volume_type.auto_nozzle_volume_type", new=AsyncMock(return_value=None)),
        # The slicer stops the slice once the arguments are captured.
        contextlib.suppress(Exception),
    ):
        await _run_slicer_with_fallback(
            SimpleNamespace(get=AsyncMock(return_value=None)),
            model_bytes=source,
            model_filename=filename,
            request=request,
            current_user_id=None,
            printer_scope=ALL_PRINTERS,
        )
    return service, (sanitized[0] if sanitized else None)


INTERFACE_ON_2 = {"support_interface_filament": "2", "enable_support": "1"}


@pytest.mark.asyncio
class TestTheSlice:
    async def test_added_interface_slot_is_padded_and_sent(self):
        service, _ = await _slice(
            make_3mf("p3c_single"),
            [PLA, PETG],
            process_overrides=INTERFACE_ON_2,
            filament_colours=["#112233", "#AABBCC"],
        )

        kwargs = service.slice_with_profiles.await_args.kwargs
        profiles = [json.loads(p) for p in kwargs["filament_profile_jsons"]]
        assert [p["name"] for p in profiles] == [PLA, PETG]
        config = _project_config(kwargs["model_bytes"])
        assert len(config["filament_settings_id"]) == 2
        assert config["filament_settings_id"][1] == PETG
        assert config["filament_colour"][1] == "#AABBCC"
        assert profiles[1]["filament_colour"] == ["#AABBCC"]

    async def test_added_slot_without_a_colour_is_white(self):
        service, _ = await _slice(make_3mf("p3c_single"), [PLA, PETG], process_overrides=INTERFACE_ON_2)

        kwargs = service.slice_with_profiles.await_args.kwargs
        added = json.loads(kwargs["filament_profile_jsons"][1])
        assert added["filament_colour"] == ["#FFFFFF"]
        assert _project_config(kwargs["model_bytes"])["filament_colour"][1] == "#FFFFFF"

    async def test_unused_extra_is_trimmed(self, caplog):
        with caplog.at_level("INFO", logger="backend.app.api.routes.library"):
            service, sanitized = await _slice(make_3mf("p3c_single"), [PLA, PETG])

        kwargs = service.slice_with_profiles.await_args.kwargs
        assert len(kwargs["filament_profile_jsons"]) == 1
        assert kwargs["model_bytes"] is sanitized
        assert any("keeps 1 of 2 filaments" in r.getMessage() for r in caplog.records)

    async def test_trim_keeps_map_and_colours_aligned(self):
        service, _ = await _slice(
            make_3mf("p3c_single"),
            [PLA, PETG, PLA, PETG],
            filament_map=[1, 2, 1, 2],
            filament_colours=["#111111", "#222222", "#333333", "#444444"],
        )

        kwargs = service.slice_with_profiles.await_args.kwargs
        assert len(kwargs["filament_profile_jsons"]) == 1
        assert json.loads(kwargs["filament_profile_jsons"][0])["filament_colour"] == ["#111111"]
        assert kwargs["filament_map"] == [1]

    async def test_empty_project_filament_list_keeps_every_slot_unpadded(self):
        source = io.BytesIO()
        with zipfile.ZipFile(source, "w") as zf:
            zf.writestr("3D/3dmodel.model", "<model/>")
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_settings_id": []}))
        service, sanitized = await _slice(source.getvalue(), [PLA, PETG])

        kwargs = service.slice_with_profiles.await_args.kwargs
        assert len(kwargs["filament_profile_jsons"]) == 2
        assert kwargs["model_bytes"] is sanitized

    async def test_stl_not_trimmed(self):
        source = b"solid part\nendsolid part\n"
        service, sanitized = await _slice(source, [PLA, PETG, PLA], filename="part.stl")

        kwargs = service.slice_with_profiles.await_args.kwargs
        assert len(kwargs["filament_profile_jsons"]) == 3
        assert kwargs["model_bytes"] is source
        assert sanitized is None

    async def test_embedded_mode_untouched(self):
        service, sanitized = await _slice(
            make_3mf("p3c_single"),
            [PLA, PETG],
            process_overrides=INTERFACE_ON_2,
            use_embedded_settings=True,
        )

        service.slice_with_profiles.assert_not_awaited()
        sent = service.slice_without_profiles.await_args.kwargs["model_bytes"]
        assert sent is sanitized

    async def test_equal_count_bytes_identical(self):
        service, sanitized = await _slice(make_3mf("p3c_single"), [PLA])

        kwargs = service.slice_with_profiles.await_args.kwargs
        assert kwargs["model_bytes"] is sanitized
        assert len(kwargs["filament_profile_jsons"]) == 1

    async def test_fallback_slices_the_unpadded_file(self):
        """The embedded-settings retry loads no filament profiles, so it gets
        the file as it was rather than a config naming filaments nothing loads."""
        service, sanitized = await _slice(
            make_3mf("p3c_single"), [PLA, PETG], printer_model="P3C", process_overrides=INTERFACE_ON_2
        )

        padded = service.slice_with_profiles.await_args.kwargs["model_bytes"]
        assert len(_project_config(padded)["filament_settings_id"]) == 2
        assert service.slice_without_profiles.await_args.kwargs["model_bytes"] is sanitized
