"""#3878: filament settings set per slot in the Slice dialog.

A slice with presets took every filament value from the picked filament
preset, so a filament no system preset describes (a TPU at 260 °C, flow 0.58,
no retraction, 3.2 mm³/s) could only be sliced right for the printer its 3MF
was made for. ``filament_setting_overrides`` carries a sparse map per slot,
validated like a closed list and written into that slot's filament profile
after the preset.
"""

import contextlib
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from backend.app.api.routes.library import _run_slicer_with_fallback
from backend.app.core.printer_scope import ALL_PRINTERS
from backend.app.schemas.slicer import PresetRef, SliceRequest
from backend.app.schemas.slicer_presets import UnifiedPreset
from backend.app.services.design_settings import record_filament_changes, record_process_changes
from backend.app.services.filament_setting_overrides import (
    FileSetting,
    FileSlotSettings,
    apply_filament_setting_overrides,
    file_filament_setting_overrides,
    file_filament_settings,
    merge_filament_settings,
    normalise_filament_setting,
    normalise_filament_setting_overrides,
)
from backend.tests._fixtures.filament_padding_3826 import load_config, make_3mf

pytestmark = pytest.mark.unit

PLA, PETG = "Bambu PLA Basic @BBL P3C", "Bambu PETG HF @BBL P3C"
# The issue's TPU Air.
TPU_AIR = {
    "nozzle_temperature": 260,
    "nozzle_temperature_initial_layer": 260,
    "filament_flow_ratio": 0.58,
    "filament_retraction_length": 0,
    "filament_max_volumetric_speed": 3.2,
}
TPU_AIR_STORED = {
    "nozzle_temperature": "260",
    "nozzle_temperature_initial_layer": "260",
    "filament_flow_ratio": "0.58",
    "filament_retraction_length": "0",
    "filament_max_volumetric_speed": "3.2",
}
INTERFACE_ON_2 = {"support_interface_filament": "2", "enable_support": "1"}
_SETTINGS = "Metadata/project_settings.config"


def _entries(zip_bytes: bytes) -> list[tuple[str, bytes]]:
    """A 3MF's entries in order, without the times the zip stamps on them.

    Each slice writes the file again, so two slices a second apart differ in
    the entry times alone; comparing the raw bytes failed on that now and then.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        return [(info.filename, zf.read(info)) for info in zf.infolist()]


class TestNormalise:
    def test_the_issue_example_is_stored_as_a_preset_stores_it(self):
        assert normalise_filament_setting_overrides([TPU_AIR]) == [TPU_AIR_STORED]

    def test_numeric_strings_are_taken(self):
        assert normalise_filament_setting("filament_flow_ratio", " 0.95 ") == "0.95"
        assert normalise_filament_setting("nozzle_temperature", "245") == "245"

    def test_a_whole_float_temperature_is_an_integer(self):
        assert normalise_filament_setting("nozzle_temperature", 260.0) == "260"

    def test_a_fractional_temperature_is_refused(self):
        with pytest.raises(ValueError, match="whole number"):
            normalise_filament_setting("nozzle_temperature", 260.5)

    def test_floats_render_like_process_overrides(self):
        # str(), the rendering ``process_overrides`` gives a number.
        assert normalise_filament_setting("filament_max_volumetric_speed", 12) == "12"
        assert normalise_filament_setting("filament_max_volumetric_speed", 12.0) == "12.0"

    @pytest.mark.parametrize(
        "key", ["wall_loops", "filament_retraction_speed", "Nozzle Temperature", "__proto__", "", "nozzle-temperature"]
    )
    def test_a_key_off_the_list_is_refused(self, key):
        with pytest.raises(ValueError, match="unknown filament setting"):
            normalise_filament_setting(key, 1)

    @pytest.mark.parametrize(
        "value", [True, None, [260], {"v": 260}, "hot", "nan", "inf", float("inf"), "", "2_60", "0x10", "٢٦٠"]
    )
    def test_a_value_that_is_not_a_number_is_refused(self, value):
        with pytest.raises(ValueError, match="must be a number"):
            normalise_filament_setting("nozzle_temperature", value)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("nozzle_temperature", 164),
            ("nozzle_temperature", 361),
            ("nozzle_temperature_initial_layer", 500),
            ("nozzle_temperature_initial_layer", 0),
            ("filament_flow_ratio", 0),
            ("filament_flow_ratio", 2.01),
            ("filament_flow_ratio", -0.5),
            ("filament_retraction_length", -0.1),
            ("filament_retraction_length", 20.5),
            ("filament_max_volumetric_speed", 0),
            ("filament_max_volumetric_speed", 201),
        ],
    )
    def test_a_value_out_of_range_is_refused(self, key, value):
        with pytest.raises(ValueError, match="at most"):
            normalise_filament_setting(key, value)

    @pytest.mark.parametrize(
        ("key", "value", "stored"),
        [
            ("nozzle_temperature", 165, "165"),
            ("nozzle_temperature", 360, "360"),
            ("filament_flow_ratio", 2, "2"),
            ("filament_retraction_length", 0, "0"),
            ("filament_retraction_length", 20, "20"),
            ("filament_max_volumetric_speed", 200, "200"),
        ],
    )
    def test_the_range_ends_are_taken(self, key, value, stored):
        assert normalise_filament_setting(key, value) == stored

    def test_empty_and_null_slots_mean_no_settings(self):
        assert normalise_filament_setting_overrides([None, {}, {"nozzle_temperature": 230}]) == [
            {},
            {},
            {"nozzle_temperature": "230"},
        ]

    def test_a_bad_key_or_value_is_dropped_with_a_warning(self, caplog):
        # The same rule as normalise_process_overrides: the rest still apply.
        with caplog.at_level("WARNING", logger="backend.app.services.filament_setting_overrides"):
            out = normalise_filament_setting_overrides(
                [{}, {"wall_loops": 3, "nozzle_temperature": 900, "filament_flow_ratio": "0.58"}]
            )

        assert out == [{}, {"filament_flow_ratio": "0.58"}]
        messages = [r.getMessage() for r in caplog.records]
        assert any("filament 2" in m and "unknown filament setting 'wall_loops'" in m for m in messages)
        assert any(
            "filament 2" in m and "nozzle_temperature must be at least 165 and at most 360" in m for m in messages
        )

    def test_a_slot_that_is_not_a_map_is_dropped_with_a_warning(self, caplog):
        with caplog.at_level("WARNING", logger="backend.app.services.filament_setting_overrides"):
            assert normalise_filament_setting_overrides([[260], {"nozzle_temperature": 230}]) == [
                {},
                {"nozzle_temperature": "230"},
            ]
        assert any("filament 1 settings: not a map" in r.getMessage() for r in caplog.records)

    def test_slots_past_the_filaments_are_dropped_with_a_warning(self, caplog):
        with caplog.at_level("WARNING", logger="backend.app.services.filament_setting_overrides"):
            out = normalise_filament_setting_overrides(
                [{}, {"nozzle_temperature": 230}, {"nozzle_temperature": 240}], 1
            )

        assert out == [{}]
        assert any("2 slot(s) past the 1 filament(s)" in r.getMessage() for r in caplog.records)


def _request(**fields) -> SliceRequest:
    return SliceRequest(
        printer_preset=PresetRef(source="standard", id="Bambu Lab P3C 0.4 nozzle"),
        process_preset=PresetRef(source="standard", id="0.20mm Standard @BBL P3C"),
        filament_presets=[PresetRef(source="standard", id=PLA), PresetRef(source="standard", id=PETG)],
        **fields,
    )


class TestSchema:
    """The request takes the field as ``process_overrides`` takes its map:
    shape-checked only, the keys and values are filtered when applied."""

    def test_absent_is_none(self):
        assert _request().filament_setting_overrides is None

    def test_bad_keys_values_and_extra_slots_do_not_refuse_the_request(self):
        overrides = [{"filament_density": 1.2}, {"filament_flow_ratio": 5}, {"nozzle_temperature": 220}]
        assert _request(filament_setting_overrides=overrides).filament_setting_overrides == overrides

    @pytest.mark.parametrize("overrides", [{"nozzle_temperature": 260}, [260], "hot"])
    def test_a_wrong_shape_is_refused_like_process_overrides(self, overrides):
        with pytest.raises(ValidationError, match="filament_setting_overrides"):
            _request(filament_setting_overrides=overrides)
        # process_overrides refuses a non-map the same way.
        with pytest.raises(ValidationError, match="process_overrides"):
            _request(process_overrides=[260])

    def test_absent_leaves_the_request_dump_unchanged(self):
        # Nothing new reaches a client that does not send the field.
        assert _request().model_dump(exclude_none=True) == _request(filament_setting_overrides=None).model_dump(
            exclude_none=True
        )


class TestApply:
    def test_each_slot_gets_its_own(self):
        stub = json.dumps({"name": PLA, "inherits": PLA, "from": "system"})
        out = apply_filament_setting_overrides([stub, stub], [{}, {"nozzle_temperature": "260"}])

        assert out[0] is stub
        assert json.loads(out[1])["nozzle_temperature"] == ["260"]

    def test_every_variant_entry_gets_the_value(self):
        profile = json.dumps(
            {
                "name": "Bambu PLA Basic @BBL H2D",
                "filament_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
                "filament_max_volumetric_speed": ["21", "28"],
                "nozzle_temperature": ["220", "220"],
            }
        )
        out = json.loads(
            apply_filament_setting_overrides(
                [profile], [{"filament_max_volumetric_speed": "3.2", "filament_flow_ratio": "0.58"}]
            )[0]
        )

        assert out["filament_max_volumetric_speed"] == ["3.2", "3.2"]
        # A key the profile does not set yet follows the variant count.
        assert out["filament_flow_ratio"] == ["0.58", "0.58"]
        assert out["nozzle_temperature"] == ["220", "220"]

    def test_the_preset_value_is_replaced(self):
        profile = json.dumps({"name": "x", "nozzle_temperature": ["220"], "filament_flow_ratio": ["0.98"]})
        out = json.loads(apply_filament_setting_overrides([profile], [{"filament_flow_ratio": "0.58"}])[0])

        assert out == {"name": "x", "nozzle_temperature": ["220"], "filament_flow_ratio": ["0.58"]}

    def test_nothing_to_apply_returns_the_list(self):
        profiles = [json.dumps({"name": "x"})]
        assert apply_filament_setting_overrides(profiles, []) is profiles
        assert apply_filament_setting_overrides(profiles, None) is profiles

    def test_an_unparseable_profile_is_passed_through(self):
        assert apply_filament_setting_overrides(["not json", "[1]"], [{"nozzle_temperature": "260"}] * 2) == [
            "not json",
            "[1]",
        ]


def _with_changes(config: dict, filament_entries: list[str]) -> dict:
    config["different_settings_to_system"] = ["", *filament_entries, ""]
    return config


class TestFromFile:
    def test_only_the_keys_the_slot_changed(self):
        config = _with_changes(load_config("p3c_single"), ["nozzle_temperature;filament_flow_ratio;filament_cost"])
        config["nozzle_temperature"] = ["260"]
        config["filament_flow_ratio"] = ["0.58"]

        # filament_cost changed too, but is not one of the settings.
        assert file_filament_setting_overrides(config) == [{"nozzle_temperature": "260", "filament_flow_ratio": "0.58"}]

    def test_per_slot_on_a_two_filament_project(self):
        config = _with_changes(load_config("h2d_dual"), ["", "filament_max_volumetric_speed"])
        config["filament_max_volumetric_speed"] = ["25", "3.6"]

        assert file_filament_setting_overrides(config) == [{}, {"filament_max_volumetric_speed": "3.6"}]

    def test_a_variant_layout_reads_the_slots_entry(self):
        config = _with_changes(load_config("h2d_dual"), ["nozzle_temperature", "nozzle_temperature"])
        config["filament_self_index"] = ["1", "1", "2", "2"]
        config["nozzle_temperature"] = ["230", "230", "250", "250"]

        assert file_filament_setting_overrides(config) == [{"nozzle_temperature": "230"}, {"nozzle_temperature": "250"}]

    def test_nil_and_out_of_range_values_are_not_offered(self):
        config = _with_changes(load_config("p3c_single"), ["filament_retraction_length;nozzle_temperature"])
        config["filament_retraction_length"] = ["nil"]
        config["nozzle_temperature"] = ["900"]

        assert file_filament_setting_overrides(config) == [{}]

    @pytest.mark.parametrize(
        "config",
        [
            None,
            [],
            {"filament_settings_id": ["a"]},
            {"filament_settings_id": ["a"], "different_settings_to_system": ["", ""]},
        ],
    )
    def test_a_config_we_do_not_understand_offers_nothing(self, config):
        assert file_filament_setting_overrides(config) == []


def _sliced(filaments: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("3D/3dmodel.model", "<model/>")
        archive.writestr(
            _SETTINGS,
            json.dumps(
                {
                    "filament_settings_id": [PLA] * filaments,
                    "different_settings_to_system": [""] * (filaments + 2),
                }
            ),
        )
    return buffer.getvalue()


def _project_config(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return json.loads(zf.read(_SETTINGS))


def _offered(*slots: dict[str, str], unusable: dict[int, dict[str, str]] | None = None) -> list[FileSlotSettings]:
    return [
        FileSlotSettings(
            {key: FileSetting(value, {}) for key, value in values.items()}, (unusable or {}).get(index, {})
        )
        for index, values in enumerate(slots)
    ]


class TestMerge:
    OFFERED = _offered({}, {"nozzle_temperature": "260", "filament_flow_ratio": "0.58"})

    @staticmethod
    def _plain(merged):
        return [{k: v.value if isinstance(v, FileSetting) else v for k, v in slot.items()} for slot in merged]

    def test_only_picked_keys_the_file_changed(self, caplog):
        with caplog.at_level("INFO", logger="backend.app.services.filament_setting_overrides"):
            out = merge_filament_settings(
                self.OFFERED, [["nozzle_temperature"], ["nozzle_temperature", "wall_loops"]], [], 2
            )

        # Slot 1's file changed nothing; wall_loops is not a filament setting.
        assert self._plain(out) == [{}, {"nozzle_temperature": "260"}]
        assert any("the file does not change nozzle_temperature" in r.getMessage() for r in caplog.records)

    def test_typed_wins_over_the_file(self):
        out = merge_filament_settings(
            self.OFFERED,
            [[], ["nozzle_temperature", "filament_flow_ratio"]],
            [{}, {"nozzle_temperature": "245"}],
            2,
        )

        assert self._plain(out) == [{}, {"nozzle_temperature": "245", "filament_flow_ratio": "0.58"}]

    def test_a_slot_past_the_files_carries_nothing(self):
        assert merge_filament_settings(self.OFFERED, [[], [], ["nozzle_temperature"]], [], 3) == [{}, {}, {}]

    def test_picks_past_the_slices_filaments_are_dropped_with_a_warning(self, caplog):
        with caplog.at_level("WARNING", logger="backend.app.services.filament_setting_overrides"):
            out = merge_filament_settings(self.OFFERED, [[], ["nozzle_temperature"]], [], 1)

        assert out == [{}]
        assert any("1 slot(s) past the 1 filament(s)" in r.getMessage() for r in caplog.records)

    def test_nothing_picked_is_the_typed_values(self):
        typed = [{"nozzle_temperature": "230"}]
        assert merge_filament_settings(self.OFFERED, None, typed, 1) == typed

    def test_a_value_the_file_cannot_carry_is_warned_about_with_its_reason(self, caplog):
        offered = _offered(
            {}, unusable={0: {"filament_retraction_length": "the file leaves it to the printer profile (nil)"}}
        )
        with caplog.at_level("INFO", logger="backend.app.services.filament_setting_overrides"):
            assert merge_filament_settings(offered, [["filament_retraction_length"]], [], 1) == [{}]

        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert warnings == [
            "Filament 1: not carrying the file's filament_retraction_length: "
            "the file leaves it to the printer profile (nil)"
        ]
        assert not any("does not change" in r.getMessage() for r in caplog.records)


STD, HF, TPU_HF = "Direct Drive Standard", "Direct Drive High Flow", "Direct Drive TPU High Flow"


def _variant_config(**values) -> dict:
    """An H2D project whose two filaments each have a Standard and a High Flow entry."""
    config = load_config("h2d_dual")
    config["filament_self_index"] = ["1", "1", "2", "2"]
    config["filament_extruder_variant"] = [STD, HF, STD, HF]
    config.update(values)
    return config


class TestFileVariants:
    def test_each_variants_value_is_kept_by_name(self):
        config = _variant_config(nozzle_temperature=["220", "220", "240", "260"])
        config["different_settings_to_system"] = ["", "", "nozzle_temperature", ""]

        slot = file_filament_settings(config)[1]
        assert slot.values["nozzle_temperature"] == FileSetting("240", {STD: "240", HF: "260"})
        # The plates endpoints offer the first.
        assert file_filament_setting_overrides(config)[1] == {"nozzle_temperature": "240"}

    def test_an_unusable_variant_entry_is_skipped(self):
        config = _variant_config(filament_retraction_length=["0.4", "0.4", "nil", "0"])
        config["different_settings_to_system"] = ["", "", "filament_retraction_length", ""]

        assert file_filament_settings(config)[1].values["filament_retraction_length"] == FileSetting("0", {HF: "0"})

    def test_nil_and_out_of_range_say_why(self):
        config = _with_changes(load_config("p3c_single"), ["filament_retraction_length;nozzle_temperature"])
        config["filament_retraction_length"] = ["nil"]
        config["nozzle_temperature"] = ["900"]

        (slot,) = file_filament_settings(config)
        assert slot.values == {}
        assert slot.unusable == {
            "filament_retraction_length": "the file leaves it to the printer profile (nil)",
            "nozzle_temperature": "nozzle_temperature must be at least 165 and at most 360, got '900'",
        }


class TestVariantEntries:
    PROFILE = {"name": "x", "filament_extruder_variant": [STD, HF, TPU_HF], "nozzle_temperature": ["220"] * 3}

    def test_file_values_go_to_their_variants(self):
        out = json.loads(
            apply_filament_setting_overrides(
                [json.dumps(self.PROFILE)], [{"nozzle_temperature": FileSetting("240", {STD: "240", HF: "260"})}]
            )[0]
        )
        # TPU High Flow is not in the file: it takes the file's first value.
        assert out["nozzle_temperature"] == ["240", "260", "240"]

    def test_a_typed_value_goes_to_every_variant(self):
        out = json.loads(
            apply_filament_setting_overrides([json.dumps(self.PROFILE)], [{"nozzle_temperature": "250"}])[0]
        )
        assert out["nozzle_temperature"] == ["250", "250", "250"]

    def test_a_profile_without_variant_names_gets_the_first_value(self):
        stub = json.dumps({"name": "x", "inherits": "x"})
        out = json.loads(
            apply_filament_setting_overrides(
                [stub], [{"nozzle_temperature": FileSetting("240", {STD: "240", HF: "260"})}]
            )[0]
        )
        assert out["nozzle_temperature"] == ["240"]


class TestRecord:
    def test_each_slots_keys_land_in_its_entry(self):
        out = record_filament_changes(_sliced(2), [[], ["filament_flow_ratio", "nozzle_temperature"]])

        assert _project_config(out)["different_settings_to_system"] == [
            "",
            "",
            "filament_flow_ratio;nozzle_temperature",
            "",
        ]

    def test_nothing_to_record_returns_the_bytes(self):
        source = _sliced(1)
        assert record_filament_changes(source, [[]]) is source

    def test_a_slot_past_the_files_filaments_is_ignored(self):
        out = record_filament_changes(_sliced(1), [[], ["nozzle_temperature"]])
        # Index 2 is the printer's entry.
        assert _project_config(out)["different_settings_to_system"] == ["", "", ""]

    def test_process_recording_is_unchanged(self):
        out = record_process_changes(_sliced(1), ["wall_loops"])
        assert _project_config(out)["different_settings_to_system"] == ["wall_loops", "", ""]


async def _slice(
    source: bytes,
    refs: list[PresetRef],
    *,
    filename: str = "part.3mf",
    resolve=None,
    cloud_listing=None,
    result_filaments: int | None = None,
    **request_fields,
):
    """The slicer service mock, and the result's project config when the slice returns one."""
    from backend.app.services import preset_resolver, slicer_api as slicer_api_module

    request = SliceRequest(
        printer_preset=PresetRef(source="standard", id="Bambu Lab P3C 0.4 nozzle"),
        process_preset=PresetRef(source="standard", id="0.20mm Standard @BBL P3C"),
        filament_presets=refs,
        export_3mf=True,
        **{"plate": 1, **request_fields},
    )
    service = MagicMock()
    service.close = AsyncMock()
    if result_filaments is None:
        service.slice_with_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))
    else:
        service.slice_with_profiles = AsyncMock(
            return_value=slicer_api_module.SliceResult(
                content=_sliced(result_filaments), print_time_seconds=60, filament_used_g=1.0, filament_used_mm=10.0
            )
        )
    service.slice_without_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))

    async def _setting(_db, key):
        return {"preferred_slicer": "bambu_studio", "bambu_studio_api_url": "http://sidecar:3000"}.get(key)

    async def _resolve(_db, _user, ref, slot):
        if resolve is not None and ref.source != "standard":
            return resolve(ref, slot)
        return preset_resolver._resolve_standard(ref, slot)

    if cloud_listing is None:
        cloud_listing = AsyncMock(return_value=({"printer": [], "process": [], "filament": []}, "not_authenticated"))

    out = None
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
        patch("backend.app.api.routes.slicer_presets._fetch_cloud_presets", new=cloud_listing),
        # The slicer stops the slice once the arguments are captured.
        contextlib.suppress(Exception),
    ):
        result, _ = await _run_slicer_with_fallback(
            SimpleNamespace(get=AsyncMock(return_value=None)),
            model_bytes=source,
            model_filename=filename,
            request=request,
            current_user_id=None,
            printer_scope=ALL_PRINTERS,
        )
        out = _project_config(result.content)
    return service, out


def _standard(*names: str) -> list[PresetRef]:
    return [PresetRef(source="standard", id=name) for name in names]


def _sent(service) -> list[dict]:
    return [json.loads(p) for p in service.slice_with_profiles.await_args.kwargs["filament_profile_jsons"]]


@pytest.mark.asyncio
class TestTheSlice:
    async def test_the_settings_land_in_their_slots_profile(self):
        service, _ = await _slice(
            make_3mf("p3c_single"), _standard(PLA), filament_setting_overrides=[TPU_AIR], filament_colours=["#112233"]
        )

        (sent,) = _sent(service)
        assert sent["inherits"] == PLA
        assert sent["filament_colour"] == ["#112233"]
        for key, value in TPU_AIR_STORED.items():
            assert sent[key] == [value]

    async def test_an_added_slot_gets_its_own_settings_in_profile_and_project(self):
        # #3858: slot 2 is past the file's one filament; the interface keeps it.
        service, _ = await _slice(
            make_3mf("p3c_single"),
            _standard(PLA, PETG),
            process_overrides=INTERFACE_ON_2,
            filament_setting_overrides=[{}, {"nozzle_temperature": 250, "filament_max_volumetric_speed": 3.6}],
        )

        file_slot, added = _sent(service)
        assert "nozzle_temperature" not in file_slot
        assert added["inherits"] == PETG
        assert added["nozzle_temperature"] == ["250"]
        assert added["filament_max_volumetric_speed"] == ["3.6"]
        config = _project_config(service.slice_with_profiles.await_args.kwargs["model_bytes"])
        assert config["filament_settings_id"] == [PLA, PETG]
        # The file's slot keeps the file's value; the added slot is padded with the setting.
        assert config["nozzle_temperature"] == ["220", "250"]
        assert config["filament_max_volumetric_speed"] == ["25", "3.6"]

    async def test_settings_for_a_trimmed_added_slot_go_with_it(self):
        service, _ = await _slice(
            make_3mf("p3c_single"),
            _standard(PLA, PETG),
            filament_setting_overrides=[{"nozzle_temperature": 230}, {"nozzle_temperature": 250}],
        )

        (only,) = _sent(service)
        assert only["nozzle_temperature"] == ["230"]

    async def test_bad_settings_are_dropped_and_the_slice_runs_with_the_rest(self, caplog):
        with caplog.at_level("WARNING", logger="backend.app.services.filament_setting_overrides"):
            service, _ = await _slice(
                make_3mf("p3c_single"),
                _standard(PLA),
                filament_setting_overrides=[
                    {"nozzle_temperature": 260, "filament_density": 1.2, "filament_flow_ratio": 9}
                ],
            )

        (sent,) = _sent(service)
        assert sent["nozzle_temperature"] == ["260"]
        assert "filament_density" not in sent
        assert "filament_flow_ratio" not in sent
        messages = [r.getMessage() for r in caplog.records]
        assert any("unknown filament setting 'filament_density'" in m for m in messages)
        assert any("filament_flow_ratio must be more than 0" in m for m in messages)

    async def test_settings_past_the_last_filament_are_dropped(self, caplog):
        with caplog.at_level("WARNING", logger="backend.app.services.filament_setting_overrides"):
            service, _ = await _slice(
                make_3mf("p3c_single"),
                _standard(PLA),
                filament_setting_overrides=[{"nozzle_temperature": 230}, {"nozzle_temperature": 250}],
            )

        assert [p["nozzle_temperature"] for p in _sent(service)] == [["230"]]
        assert any("1 slot(s) past the 1 filament(s)" in r.getMessage() for r in caplog.records)

    async def test_only_settings_that_were_written_are_listed_in_the_output(self):
        _, out = await _slice(
            make_3mf("p3c_single"),
            _standard(PLA),
            result_filaments=1,
            filament_setting_overrides=[{"nozzle_temperature": 260, "wall_loops": 3}],
        )

        assert out["different_settings_to_system"] == ["", "nozzle_temperature", ""]

    async def test_an_explicit_value_beats_the_preset(self):
        def _flattened(ref, _slot):
            return json.dumps(
                {
                    "name": ref.id,
                    "filament_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
                    "nozzle_temperature": ["220", "220"],
                    "filament_flow_ratio": ["0.98", "0.98"],
                }
            )

        service, _ = await _slice(
            make_3mf("p3c_single"),
            [PresetRef(source="local", id="7")],
            resolve=_flattened,
            filament_setting_overrides=[{"nozzle_temperature": 260}],
        )

        (sent,) = _sent(service)
        assert sent["nozzle_temperature"] == ["260", "260"]
        assert sent["filament_flow_ratio"] == ["0.98", "0.98"]

    async def test_an_explicit_value_beats_the_files(self):
        # The file's own filament ran at 220; the profile the CLI loads, which
        # it takes over the project's values, carries the user's 260.
        source = make_3mf("p3c_single")
        assert _project_config(source)["nozzle_temperature"] == ["220"]

        service, _ = await _slice(source, _standard(PLA), filament_setting_overrides=[{"nozzle_temperature": 260}])

        assert _sent(service)[0]["nozzle_temperature"] == ["260"]

    @pytest.mark.parametrize("empty", [None, [], [{}], [None]])
    async def test_absent_or_empty_sends_what_it_sent_before(self, empty):
        baseline, _ = await _slice(make_3mf("p3c_single"), _standard(PLA))
        fields = {} if empty is None else {"filament_setting_overrides": empty}
        service, _ = await _slice(make_3mf("p3c_single"), _standard(PLA), **fields)

        before = baseline.slice_with_profiles.await_args.kwargs
        after = service.slice_with_profiles.await_args.kwargs
        assert after["filament_profile_jsons"] == before["filament_profile_jsons"]
        assert _entries(after["model_bytes"]) == _entries(before["model_bytes"])

    async def test_an_stl_gets_them_too(self):
        service, _ = await _slice(
            b"solid part\nendsolid part\n",
            _standard(PLA),
            filename="part.stl",
            filament_setting_overrides=[{"filament_retraction_length": 0}],
        )

        assert _sent(service)[0]["filament_retraction_length"] == ["0"]

    async def test_not_used_with_the_files_own_settings(self):
        service, _ = await _slice(
            make_3mf("p3c_single"),
            _standard(PLA),
            use_embedded_settings=True,
            filament_setting_overrides=[{"nozzle_temperature": 260}],
        )

        service.slice_with_profiles.assert_not_awaited()

    async def test_a_system_preset_slot_is_listed_as_changed_in_the_output(self):
        _, out = await _slice(
            make_3mf("p3c_single"),
            _standard(PLA),
            result_filaments=1,
            filament_setting_overrides=[{"nozzle_temperature": 260, "filament_flow_ratio": 0.58}],
        )

        assert out["different_settings_to_system"] == ["", "filament_flow_ratio;nozzle_temperature", ""]

    async def test_a_stock_bambu_cloud_preset_is_listed(self):
        listing = AsyncMock(
            return_value=(
                {
                    "printer": [],
                    "process": [],
                    "filament": [UnifiedPreset(id="GFSA00", name=PLA, source="cloud", stock=True)],
                },
                "ok",
            )
        )
        _, out = await _slice(
            make_3mf("p3c_single"),
            [PresetRef(source="cloud", id="GFSA00")],
            resolve=lambda ref, _slot: json.dumps({"name": PLA, "nozzle_temperature": ["220"]}),
            cloud_listing=listing,
            result_filaments=1,
            filament_setting_overrides=[{"nozzle_temperature": 260}],
        )

        assert out["different_settings_to_system"] == ["", "nozzle_temperature", ""]

    async def test_a_users_own_preset_is_not_listed(self):
        _, out = await _slice(
            make_3mf("p3c_single"),
            [PresetRef(source="local", id="7")],
            resolve=lambda ref, _slot: json.dumps({"name": "My TPU", "nozzle_temperature": ["220"]}),
            result_filaments=1,
            filament_setting_overrides=[{"nozzle_temperature": 260}],
        )

        assert out["different_settings_to_system"] == ["", "", ""]

    async def test_nothing_set_lists_nothing(self):
        _, out = await _slice(make_3mf("p3c_single"), _standard(PLA), result_filaments=1)

        assert out["different_settings_to_system"] == ["", "", ""]


def _designed_3mf(name: str, changed: list[str], **values) -> bytes:
    """Fixture ``name`` whose filaments list ``changed`` in different_settings_to_system."""
    config = load_config(name)
    config["different_settings_to_system"] = ["", *changed, ""]
    config.update(values)
    return make_3mf(name, extra={_SETTINGS: json.dumps(config).encode()})


@pytest.mark.asyncio
class TestFromTheFile:
    """``design_filament_setting_keys``: keys only, values read from the file."""

    TPU_FILE = {"nozzle_temperature": ["260"], "filament_flow_ratio": ["0.58"], "filament_retraction_length": ["0"]}

    async def test_the_files_values_are_applied(self):
        source = _designed_3mf("p3c_single", ["nozzle_temperature;filament_flow_ratio"], **self.TPU_FILE)
        service, _ = await _slice(
            source, _standard(PLA), design_filament_setting_keys=[["nozzle_temperature", "filament_flow_ratio"]]
        )

        (sent,) = _sent(service)
        assert sent["nozzle_temperature"] == ["260"]
        assert sent["filament_flow_ratio"] == ["0.58"]

    async def test_a_key_the_file_did_not_change_is_ignored(self):
        # filament_retraction_length is 0 in the file but not listed as changed.
        source = _designed_3mf("p3c_single", ["nozzle_temperature"], **self.TPU_FILE)
        service, _ = await _slice(
            source,
            _standard(PLA),
            design_filament_setting_keys=[["nozzle_temperature", "filament_retraction_length", "wall_loops"]],
        )

        (sent,) = _sent(service)
        assert sent["nozzle_temperature"] == ["260"]
        assert "filament_retraction_length" not in sent
        assert "wall_loops" not in sent

    async def test_typed_beats_the_file(self):
        source = _designed_3mf("p3c_single", ["nozzle_temperature;filament_flow_ratio"], **self.TPU_FILE)
        service, _ = await _slice(
            source,
            _standard(PLA),
            design_filament_setting_keys=[["nozzle_temperature", "filament_flow_ratio"]],
            filament_setting_overrides=[{"nozzle_temperature": 245}],
        )

        (sent,) = _sent(service)
        assert sent["nozzle_temperature"] == ["245"]
        assert sent["filament_flow_ratio"] == ["0.58"]

    async def test_an_added_slot_has_nothing_from_the_file(self):
        source = _designed_3mf("p3c_single", ["nozzle_temperature"], **self.TPU_FILE)
        service, _ = await _slice(
            source,
            _standard(PLA, PETG),
            process_overrides=INTERFACE_ON_2,
            design_filament_setting_keys=[[], ["nozzle_temperature"]],
        )

        file_slot, added = _sent(service)
        assert "nozzle_temperature" not in file_slot
        assert "nozzle_temperature" not in added

    async def test_a_dual_nozzle_files_slot_is_read_from_its_own_entries(self):
        # One entry per (filament, nozzle variant), laid out by filament_self_index.
        source = _designed_3mf(
            "h2d_dual",
            ["", "nozzle_temperature;filament_max_volumetric_speed"],
            filament_self_index=["1", "1", "2", "2"],
            nozzle_temperature=["220", "220", "250", "250"],
            filament_max_volumetric_speed=["25", "25", "3.6", "3.6"],
        )
        service, _ = await _slice(
            source,
            _standard("Bambu PLA Basic @BBL H2D", "Bambu TPU 95A HF @BBL H2D"),
            # All plates: the fixture's plate 1 prints with slot 1 only, and
            # would hand slot 2 slot 1's profile.
            plate=0,
            design_filament_setting_keys=[
                ["nozzle_temperature"],
                ["nozzle_temperature", "filament_max_volumetric_speed"],
            ],
        )

        first, second = _sent(service)
        assert "nozzle_temperature" not in first
        assert second["nozzle_temperature"] == ["250"]
        assert second["filament_max_volumetric_speed"] == ["3.6"]

    async def test_differing_variant_values_reach_their_variants(self):
        config = _variant_config(nozzle_temperature=["220", "220", "240", "260"])
        config["different_settings_to_system"] = ["", "", "nozzle_temperature", ""]
        source = make_3mf("h2d_dual", extra={_SETTINGS: json.dumps(config).encode()})

        def _flattened(ref, _slot):
            return json.dumps(
                {"name": ref.id, "filament_extruder_variant": [STD, HF], "nozzle_temperature": ["230", "230"]}
            )

        service, _ = await _slice(
            source,
            [PresetRef(source="local", id="1"), PresetRef(source="local", id="2")],
            resolve=_flattened,
            plate=0,
            design_filament_setting_keys=[[], ["nozzle_temperature"]],
        )

        first, second = _sent(service)
        assert first["nozzle_temperature"] == ["230", "230"]
        assert second["nozzle_temperature"] == ["240", "260"]

    async def test_a_value_the_file_cannot_carry_is_a_warning_with_the_reason(self, caplog):
        source = _designed_3mf("p3c_single", ["filament_retraction_length"], filament_retraction_length=["nil"])
        with caplog.at_level("WARNING", logger="backend.app.services.filament_setting_overrides"):
            service, _ = await _slice(
                source, _standard(PLA), design_filament_setting_keys=[["filament_retraction_length"]]
            )

        assert "filament_retraction_length" not in _sent(service)[0]
        assert any(
            "not carrying the file's filament_retraction_length: the file leaves it to the printer profile"
            in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize("keys", [None, [], [[]], [None]])
    async def test_absent_or_empty_sends_what_it_sent_before(self, keys):
        source = _designed_3mf("p3c_single", ["nozzle_temperature"], **self.TPU_FILE)
        baseline, _ = await _slice(source, _standard(PLA))
        fields = {} if keys is None else {"design_filament_setting_keys": keys}
        service, _ = await _slice(source, _standard(PLA), **fields)

        before = baseline.slice_with_profiles.await_args.kwargs
        after = service.slice_with_profiles.await_args.kwargs
        assert after["filament_profile_jsons"] == before["filament_profile_jsons"]
        assert _entries(after["model_bytes"]) == _entries(before["model_bytes"])

    async def test_an_stl_has_no_file_values(self):
        service, _ = await _slice(
            b"solid part\nendsolid part\n",
            _standard(PLA),
            filename="part.stl",
            design_filament_setting_keys=[["nozzle_temperature"]],
        )

        assert "nozzle_temperature" not in _sent(service)[0]

    async def test_carried_values_are_listed_as_changed_in_the_output(self):
        source = _designed_3mf("p3c_single", ["nozzle_temperature"], **self.TPU_FILE)
        _, out = await _slice(
            source,
            _standard(PLA),
            result_filaments=1,
            design_filament_setting_keys=[["nozzle_temperature"]],
            filament_setting_overrides=[{"filament_max_volumetric_speed": 3.2}],
        )

        assert out["different_settings_to_system"] == ["", "filament_max_volumetric_speed;nozzle_temperature", ""]


@pytest.mark.asyncio
class TestDualNozzleRouteWithTheSlicerMocked:
    """Route level, the slicer mocked: an H2D project with flattened
    two-variant profiles. (A real H2D slice was checked once by hand against
    the sidecar; nothing here runs the slicer.)"""

    @staticmethod
    def _flattened(ref, _slot):
        return json.dumps(
            {
                "name": ref.id,
                "filament_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
                "nozzle_temperature": ["220", "230"],
                "filament_max_volumetric_speed": ["21", "28"],
            }
        )

    async def test_each_slot_gets_its_settings_in_every_variant(self):
        service, _ = await _slice(
            make_3mf("h2d_dual"),
            [PresetRef(source="local", id="1"), PresetRef(source="local", id="2")],
            resolve=self._flattened,
            plate=0,
            filament_setting_overrides=[{}, {"nozzle_temperature": 250, "filament_max_volumetric_speed": 3.6}],
        )

        first, second = _sent(service)
        assert first["nozzle_temperature"] == ["220", "230"]
        assert second["nozzle_temperature"] == ["250", "250"]
        assert second["filament_max_volumetric_speed"] == ["3.6", "3.6"]
        assert second["filament_extruder_variant"] == ["Direct Drive Standard", "Direct Drive High Flow"]


@pytest.mark.asyncio
class TestSubstitutedSlot:
    async def test_an_unused_slot_records_the_settings_of_the_profile_it_took(self):
        """The plate prints with slot 1 only, so slot 2 is sent slot 1's profile
        (#2628). Its entry in the output lists slot 1's settings, which are the
        ones now in its profile, not the settings asked for slot 2."""

        def _slot_one_for_all(_source, _plate, items, _support=None):
            return [items[0]] * len(items)

        with (
            patch(
                "backend.app.services.slicer_3mf_convert.substitute_unused_plate_filaments",
                side_effect=_slot_one_for_all,
            ),
            patch("backend.app.services.slicer_3mf_convert.plate_used_slots", return_value={1}),
        ):
            service, out = await _slice(
                make_3mf("h2d_dual"),
                _standard("Bambu PLA Basic @BBL H2D", "Bambu PETG HF @BBL H2D 0.4 nozzle"),
                result_filaments=2,
                filament_setting_overrides=[{"nozzle_temperature": 215}, {"filament_flow_ratio": 0.9}],
            )

        first, second = _sent(service)
        assert first == second
        assert second["nozzle_temperature"] == ["215"]
        assert "filament_flow_ratio" not in second
        assert out["different_settings_to_system"] == ["", "nozzle_temperature", "nozzle_temperature", ""]
