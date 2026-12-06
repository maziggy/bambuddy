"""Pad a 3MF project's filament settings so the slicer CLIs accept extra slots (#3826).

Both slicer CLIs take their filament count from the project's
``Metadata/project_settings.config`` (``filament_settings_id``). Slicing with
more filaments than the project has crashes, so each slot added in the Slice
dialog first has to be written into that config: every per-filament list grows
by one entry per slot, and the per-plate ``filament_maps`` in
``model_settings.config`` gains an entry for the new filament. Orca reads the
same list from ``slice_info.config``, so that one grows too. Everything else in
the archive is copied through untouched.
"""

import json
import logging
import re
import zipfile
import zlib
from dataclasses import dataclass
from io import BytesIO

logger = logging.getLogger(__name__)

PROJECT_CONFIG_PATH = "Metadata/project_settings.config"
MODEL_SETTINGS_PATH = "Metadata/model_settings.config"
SLICE_INFO_PATH = "Metadata/slice_info.config"

# Keys the CLIs read as one entry per filament, taken verbatim from the slicers'
# ``s_Preset_filament_options`` (src/libslic3r/Preset.cpp), in source order.
# Bambu Studio v02.09.02.62:
BAMBU_FILAMENT_OPTIONS: tuple[str, ...] = (
    "default_filament_colour",
    "required_nozzle_HRC",
    "filament_diameter",
    "volumetric_speed_coefficients",
    "filament_type",
    "filament_soluble",
    "filament_is_support",
    "filament_printable",
    "filament_extruder_compatibility",
    "filament_scarf_seam_type",
    "filament_scarf_height",
    "filament_scarf_gap",
    "filament_scarf_length",
    "filament_max_volumetric_speed",
    "impact_strength_z",
    "filament_ramming_volumetric_speed",
    "filament_ramming_volumetric_speed_nc",
    "filament_adaptive_volumetric_speed",
    "filament_prime_tower_speed_factor_curve",
    "filament_flow_ratio",
    "filament_density",
    "filament_adhesiveness_category",
    "filament_metal_stickiness",
    "filament_cost",
    "filament_minimal_purge_on_wipe_tower",
    "nozzle_temperature",
    "nozzle_temperature_initial_layer",
    "cool_plate_temp",
    "eng_plate_temp",
    "hot_plate_temp",
    "textured_plate_temp",
    "cool_plate_temp_initial_layer",
    "eng_plate_temp_initial_layer",
    "hot_plate_temp_initial_layer",
    "textured_plate_temp_initial_layer",
    "supertack_plate_temp_initial_layer",
    "supertack_plate_temp",
    "effect_plate_temp_initial_layer",
    "effect_plate_temp",
    "circle_compensation_speed",
    "counter_coef_1",
    "counter_coef_2",
    "counter_coef_3",
    "hole_coef_1",
    "hole_coef_2",
    "hole_coef_3",
    "counter_limit_min",
    "counter_limit_max",
    "hole_limit_min",
    "hole_limit_max",
    "diameter_limit",
    "temperature_vitrification",
    "reduce_fan_stop_start_freq",
    "slow_down_for_layer_cooling",
    "no_slow_down_for_cooling_on_outwalls",
    "cooling_slowdown_logic",
    "cooling_perimeter_transition_distance",
    "fan_min_speed",
    "filament_ramming_travel_time",
    "filament_pre_cooling_temperature",
    "filament_ramming_travel_time_nc",
    "filament_pre_cooling_temperature_nc",
    "fan_max_speed",
    "enable_overhang_bridge_fan",
    "overhang_fan_speed",
    "ironing_fan_speed",
    "pre_start_fan_time",
    "overhang_fan_threshold",
    "overhang_threshold_participating_cooling",
    "close_fan_the_first_x_layers",
    "first_x_layer_part_fan_speed",
    "close_additional_fan_first_x_layers",
    "close_optional_fan_first_x_layers",
    "first_x_layer_fan_speed",
    "first_x_layer_optional_fan_speed",
    "full_fan_speed_layer",
    "additional_fan_full_speed_layer",
    "optional_fan_full_speed_layer",
    "fan_cooling_layer_time",
    "slow_down_layer_time",
    "slow_down_min_speed",
    "filament_start_gcode",
    "filament_end_gcode",
    "activate_air_filtration",
    "during_print_exhaust_fan_speed",
    "complete_print_exhaust_fan_speed",
    "filament_retraction_length",
    "filament_z_hop",
    "filament_z_hop_types",
    "filament_retraction_speed",
    "filament_deretraction_speed",
    "filament_retract_length_nc",
    "filament_retract_length_toolchange",
    "filament_retract_restart_extra_toolchange",
    "filament_retract_restart_extra",
    "filament_retraction_minimum_travel",
    "filament_retract_when_changing_layer",
    "filament_wipe",
    "filament_retract_before_wipe",
    "filament_vendor",
    "compatible_prints",
    "compatible_prints_condition",
    "compatible_printers",
    "compatible_printers_condition",
    "inherits",
    "filament_wipe_distance",
    "additional_cooling_fan_speed",
    "optional_cooling_fan_speed",
    "nozzle_temperature_range_low",
    "nozzle_temperature_range_high",
    "filament_extruder_variant",
    "enable_pressure_advance",
    "pressure_advance",
    "chamber_temperatures",
    "fins_extrude_safe_temp",
    "filament_notes",
    "filament_long_retractions_when_cut",
    "filament_retraction_distances_when_cut",
    "filament_shrink",
    "filament_velocity_adaptation_factor",
    "filament_change_length",
    "filament_change_length_nc",
    "filament_idle_travel_cooling_enabled",
    "filament_prime_volume",
    "filament_prime_volume_nc",
    "filament_flush_volumetric_speed",
    "filament_flush_temp",
    "filament_flush_temp_fast",
    "long_retractions_when_ec",
    "retraction_distances_when_ec",
    "filament_enable_overhang_speed",
    "filament_bridge_speed",
    "filament_overhang_1_4_speed",
    "filament_overhang_2_4_speed",
    "filament_overhang_3_4_speed",
    "filament_overhang_4_4_speed",
    "filament_overhang_totally_speed",
    "override_process_overhang_speed",
    "filament_pre_heating_enabled",
    "filament_preheat_temperature_delta",
    "filament_cooling_before_tower",
    "filament_tower_interface_pre_extrusion_dist",
    "filament_tower_interface_pre_extrusion_length",
    "filament_tower_ironing_area",
    "filament_tower_interface_purge_volume",
    "filament_tower_interface_print_temp",
    "min_temperature_when_ec",
    "filament_dev_ams_drying_ams_limitations",
    "filament_dev_ams_drying_temperature",
    "filament_dev_ams_drying_time",
    "filament_dev_ams_drying_heat_distortion_temperature",
    "filament_dev_chamber_drying_bed_temperature",
    "filament_dev_chamber_drying_time",
    "filament_dev_drying_softening_temperature",
    "filament_dev_drying_cooling_temperature",
)

# OrcaSlicer v2.5.0 (src/libslic3r/Preset.cpp):
ORCA_FILAMENT_OPTIONS: tuple[str, ...] = (
    "default_filament_colour",
    "required_nozzle_HRC",
    "filament_diameter",
    "pellet_flow_coefficient",
    "volumetric_speed_coefficients",
    "filament_type",
    "filament_soluble",
    "filament_is_support",
    "filament_printable",
    "filament_extruder_compatibility",
    "filament_max_volumetric_speed",
    "filament_adaptive_volumetric_speed",
    "filament_flow_ratio",
    "filament_density",
    "filament_adhesiveness_category",
    "filament_cost",
    "filament_minimal_purge_on_wipe_tower",
    "filament_tower_interface_pre_extrusion_dist",
    "filament_tower_interface_pre_extrusion_length",
    "filament_tower_ironing_area",
    "filament_tower_interface_purge_volume",
    "filament_tower_interface_print_temp",
    "nozzle_temperature",
    "nozzle_temperature_initial_layer",
    "cool_plate_temp",
    "textured_cool_plate_temp",
    "eng_plate_temp",
    "hot_plate_temp",
    "textured_plate_temp",
    "cool_plate_temp_initial_layer",
    "textured_cool_plate_temp_initial_layer",
    "eng_plate_temp_initial_layer",
    "hot_plate_temp_initial_layer",
    "textured_plate_temp_initial_layer",
    "supertack_plate_temp_initial_layer",
    "supertack_plate_temp",
    "temperature_vitrification",
    "reduce_fan_stop_start_freq",
    "dont_slow_down_outer_wall",
    "slow_down_for_layer_cooling",
    "fan_min_speed",
    "fan_max_speed",
    "enable_overhang_bridge_fan",
    "overhang_fan_speed",
    "overhang_fan_threshold",
    "close_fan_the_first_x_layers",
    "close_additional_fan_first_x_layers",
    "first_x_layer_fan_speed",
    "full_fan_speed_layer",
    "initial_layer_fan_speed",
    "additional_fan_full_speed_layer",
    "fan_cooling_layer_time",
    "slow_down_layer_time",
    "slow_down_min_speed",
    "filament_start_gcode",
    "filament_end_gcode",
    "filament_change_extrusion_role_gcode",
    "activate_air_filtration",
    "activate_air_filtration_during_print",
    "activate_air_filtration_on_completion",
    "during_print_exhaust_fan_speed",
    "complete_print_exhaust_fan_speed",
    "filament_deretraction_speed",
    "filament_retract_after_wipe",
    "filament_retract_before_wipe",
    "filament_retract_lift_above",
    "filament_retract_lift_below",
    "filament_retract_lift_enforce",
    "filament_retract_restart_extra",
    "filament_retract_when_changing_layer",
    "filament_retraction_length",
    "filament_retraction_minimum_travel",
    "filament_retraction_speed",
    "filament_retract_length_toolchange",
    "filament_retract_restart_extra_toolchange",
    "filament_wipe",
    "filament_z_hop",
    "filament_z_hop_types",
    "filament_vendor",
    "compatible_prints",
    "compatible_prints_condition",
    "compatible_printers",
    "compatible_printers_condition",
    "inherits",
    "filament_wipe_distance",
    "additional_cooling_fan_speed",
    "nozzle_temperature_range_low",
    "nozzle_temperature_range_high",
    "filament_extruder_variant",
    "enable_pressure_advance",
    "pressure_advance",
    "adaptive_pressure_advance",
    "adaptive_pressure_advance_model",
    "adaptive_pressure_advance_overhangs",
    "adaptive_pressure_advance_bridges",
    "chamber_temperature",
    "filament_shrink",
    "filament_shrinkage_compensation_z",
    "support_material_interface_fan_speed",
    "internal_bridge_fan_speed",
    "filament_notes",
    "ironing_fan_speed",
    "filament_ironing_flow",
    "filament_ironing_spacing",
    "filament_ironing_inset",
    "filament_ironing_speed",
    "filament_loading_speed",
    "filament_loading_speed_start",
    "filament_unloading_speed",
    "filament_unloading_speed_start",
    "filament_toolchange_delay",
    "filament_cooling_moves",
    "filament_stamping_loading_speed",
    "filament_stamping_distance",
    "filament_cooling_initial_speed",
    "filament_cooling_final_speed",
    "filament_ramming_parameters",
    "filament_multitool_ramming",
    "filament_multitool_ramming_volume",
    "filament_multitool_ramming_flow",
    "activate_chamber_temp_control",
    "chamber_minimal_temperature",
    "filament_long_retractions_when_cut",
    "filament_retraction_distances_when_cut",
    "idle_temperature",
    "filament_change_length",
    "filament_flush_volumetric_speed",
    "filament_flush_temp",
    "filament_flush_temp_fast",
    "filament_cooling_before_tower",
    "filament_ramming_volumetric_speed",
    "filament_ramming_volumetric_speed_nc",
    "filament_ramming_travel_time",
    "filament_ramming_travel_time_nc",
    "filament_pre_cooling_temperature",
    "filament_pre_cooling_temperature_nc",
    "filament_preheat_temperature_delta",
    "filament_retract_length_nc",
    "filament_change_length_nc",
    "filament_prime_volume",
    "filament_prime_volume_nc",
    "long_retractions_when_ec",
    "retraction_distances_when_ec",
    "filament_plugin_config_overrides",
    "filament_dev_ams_drying_ams_limitations",
    "filament_dev_ams_drying_temperature",
    "filament_dev_ams_drying_time",
    "filament_dev_ams_drying_heat_distortion_temperature",
    "filament_dev_chamber_drying_bed_temperature",
    "filament_dev_chamber_drying_time",
    "filament_dev_drying_softening_temperature",
    "filament_dev_drying_cooling_temperature",
)

# Filament options that also come in one value per extruder variant, verbatim
# from ``filament_options_with_variant`` (src/libslic3r/PrintConfig.cpp, Bambu
# Studio v02.09.02.62). On a dual-nozzle project they hold one entry per (filament,
# variant) pair, laid out like ``filament_self_index``; padding follows that.
FILAMENT_OPTIONS_WITH_VARIANT: tuple[str, ...] = (
    "filament_flow_ratio",
    "filament_max_volumetric_speed",
    "filament_ramming_volumetric_speed",
    "filament_pre_cooling_temperature",
    "filament_ramming_travel_time",
    "filament_ramming_volumetric_speed_nc",
    "filament_pre_cooling_temperature_nc",
    "filament_ramming_travel_time_nc",
    "filament_extruder_variant",
    "filament_retraction_length",
    "filament_retract_length_nc",
    "filament_retract_length_toolchange",
    "filament_retract_restart_extra_toolchange",
    "filament_z_hop",
    "filament_z_hop_types",
    "filament_retract_restart_extra",
    "filament_retraction_speed",
    "filament_deretraction_speed",
    "filament_retraction_minimum_travel",
    "filament_retract_when_changing_layer",
    "filament_wipe",
    "filament_wipe_distance",
    "filament_retract_before_wipe",
    "filament_long_retractions_when_cut",
    "filament_retraction_distances_when_cut",
    "long_retractions_when_ec",
    "retraction_distances_when_ec",
    "nozzle_temperature_initial_layer",
    "nozzle_temperature",
    "filament_flush_volumetric_speed",
    "filament_flush_temp",
    "filament_flush_temp_fast",
    "filament_enable_overhang_speed",
    "filament_bridge_speed",
    "filament_overhang_1_4_speed",
    "filament_overhang_2_4_speed",
    "filament_overhang_3_4_speed",
    "filament_overhang_4_4_speed",
    "filament_overhang_totally_speed",
    "override_process_overhang_speed",
    "volumetric_speed_coefficients",
    "filament_adaptive_volumetric_speed",
    "filament_preheat_temperature_delta",
    "filament_cooling_before_tower",
    "slow_down_min_speed",
)

# Per-filament keys of the project config that are not in either preset list.
# Each was checked against the CLI sources (BambuStudio.cpp / PrintConfig.cpp /
# OrcaSlicer.cpp) and against a real 2-filament project written by the CLI,
# where all of them have one entry per filament.
PROJECT_FILAMENT_KEYS: frozenset[str] = frozenset(
    {
        "filament_settings_id",
        "filament_colour",
        "filament_self_index",
        "filament_map",
        "filament_extruder_variant",
        "filament_ids",
        "filament_colour_type",
        "filament_multi_colour",
        "filament_diameter_map",
        "filament_is_mixed",
        "filament_mixed_components",
        "filament_mixed_gradient",
        "filament_mixed_gradient_curve",
        "filament_mixed_gradient_per_part",
        "filament_mixed_gradient_range",
        "filament_mixed_sublayer_ratios",
        "filament_nozzle_map",
        "filament_volume_map",
        "filament_map_2",
    }
)

# Keys that are listed above but must NOT be grown. A real multi-filament project
# written by the CLI keeps them at a single entry, so the list is decided by what
# each CLI itself writes, not by the raw option lists.
SINGLE_VALUE_KEYS: frozenset[str] = frozenset(
    {
        # Bambu Studio 02.09.02.62: one entry in a real 2-filament project.
        # Growing these crashes the Bambu Studio CLI (SIGSEGV right after
        # "inherits of process is null").
        "default_filament_colour",
        "enable_overhang_bridge_fan",
        "enable_pressure_advance",
        "pressure_advance",
        "min_temperature_when_ec",
        "ironing_fan_speed",
        "first_x_layer_part_fan_speed",
        "overhang_threshold_participating_cooling",
        "filament_retract_length_toolchange",
        "filament_retract_restart_extra_toolchange",
        # Left as the CLI wrote them: the AMS drying tables are sized by the AMS
        # model, not by the filament count (4 entries in a 1-filament project,
        # still 4 or 8 in the CLI's own 2-filament output).
        "filament_dev_ams_drying_ams_limitations",
        "filament_dev_ams_drying_heat_distortion_temperature",
        "filament_dev_ams_drying_temperature",
        "filament_dev_ams_drying_time",
        "filament_dev_drying_softening_temperature",
        # OrcaSlicer 2.5.0 keys that stay at one entry in a real 2-filament Orca
        # slice (only 104 keys went from 1 to 2 there). All but filament_notes
        # are Orca-only options.
        "filament_notes",
        "activate_air_filtration_during_print",
        "activate_air_filtration_on_completion",
        "activate_chamber_temp_control",
        "adaptive_pressure_advance",
        "adaptive_pressure_advance_bridges",
        "adaptive_pressure_advance_model",
        "adaptive_pressure_advance_overhangs",
        "chamber_minimal_temperature",
        "dont_slow_down_outer_wall",
        "filament_change_extrusion_role_gcode",
        "filament_cooling_final_speed",
        "filament_cooling_initial_speed",
        "filament_cooling_moves",
        "filament_ironing_flow",
        "filament_ironing_inset",
        "filament_ironing_spacing",
        "filament_ironing_speed",
        "filament_loading_speed",
        "filament_loading_speed_start",
        "filament_multitool_ramming",
        "filament_multitool_ramming_flow",
        "filament_multitool_ramming_volume",
        "filament_ramming_parameters",
        "filament_shrinkage_compensation_z",
        "filament_stamping_distance",
        "filament_stamping_loading_speed",
        "filament_toolchange_delay",
        "filament_unloading_speed",
        "filament_unloading_speed_start",
        "idle_temperature",
        "initial_layer_fan_speed",
        "internal_bridge_fan_speed",
        "support_material_interface_fan_speed",
        "textured_cool_plate_temp",
        "textured_cool_plate_temp_initial_layer",
    }
)

# ``filament_colour`` is in neither CLI list (the slicers write it themselves) but
# is per filament; it is in PROJECT_FILAMENT_KEYS and set from the added slot.
GROWN_KEYS: frozenset[str] = (
    frozenset(BAMBU_FILAMENT_OPTIONS) | frozenset(ORCA_FILAMENT_OPTIONS) | PROJECT_FILAMENT_KEYS
) - SINGLE_VALUE_KEYS

# Laid out [process, filament..., printer]: new filaments go before the last entry.
_SANDWICHED_KEYS = ("different_settings_to_system", "inherits_group")

# Everything reading a damaged, unsupported or encrypted 3MF entry can raise.
_UNREADABLE_ZIP = (zipfile.BadZipFile, OSError, UnicodeDecodeError, zlib.error, NotImplementedError, RuntimeError)

_PLATE_FILAMENT_MAPS = re.compile(r'(<metadata\s+key="filament_maps"\s+value=")([^"]*)(")')


@dataclass(frozen=True)
class AddedFilament:
    """A filament slot added in the Slice dialog."""

    profile: dict  # the resolved filament profile JSON
    colour: str  # #RRGGBB or #RRGGBBAA


def _read_config(archive: zipfile.ZipFile) -> dict | None:
    try:
        config = json.loads(archive.read(PROJECT_CONFIG_PATH))
    except (KeyError, ValueError):
        return None
    return config if isinstance(config, dict) else None


def project_filament_count(model_bytes: bytes) -> int | None:
    """Number of filaments in the project config, or None when it has none to read.

    That is ``len(filament_settings_id)`` of ``Metadata/project_settings.config``;
    None for a non-3MF, a 3MF without that config or one that does not parse.
    """
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as archive:
            config = _read_config(archive)
    except _UNREADABLE_ZIP:
        return None
    if config is None:
        return None
    ids = config.get("filament_settings_id")
    return len(ids) if isinstance(ids, list) else None


def slot_count_for_slice(file_slots: int | None, process_slots: set[int] | None, requested: int) -> int:
    """How many of the *requested* filament slots a slice keeps.

    A slot stays when the project has it, or when the process settings print
    with it (a support, interface or region filament, #3736), so an interface
    on slot 3 also keeps an unused slot 2 rather than renumbering. The rest
    were added in the dialog and are used by nothing. ``file_slots`` of None
    (an STL, STEP or a 3MF without a project config) or 0 (an empty
    ``filament_settings_id``) keeps every slot: there is no project count to
    fit to.
    """
    if not file_slots:
        return requested
    return min(requested, max(file_slots, max(process_slots or (), default=0)))


def _profile_value(profile: dict, key: str, fallback):
    """The profile's value for a new slot, or ``fallback`` (slot 1's) without one."""
    if key not in profile:
        return fallback
    value = profile[key]
    if isinstance(value, list):
        return value[0] if value else fallback
    return value


def _slot_one_positions(config: dict, count: int) -> list[int] | None:
    """Entry positions of filament 1 in the variant-indexed keys, or None for a plain layout.

    A dual-nozzle project lists one entry per (filament, variant) pair, and
    ``filament_self_index`` maps each entry to its 1-based filament. The layout is
    plain (one entry per filament) when that list is as long as the filament count.
    """
    self_index = config.get("filament_self_index")
    if not isinstance(self_index, list) or len(self_index) in (0, count):
        return None
    positions = [i for i, owner in enumerate(self_index) if str(owner) == "1"]
    return positions or None


def _pad_variant_key(config: dict, key: str, value: list, positions: list[int], added: list[AddedFilament], count: int):
    names = config.get("filament_extruder_variant")
    new: list = []
    for slot_number, slot in enumerate(added, start=count + 1):
        for position in positions:
            if key == "filament_self_index":
                new.append(str(slot_number))
            elif key == "filament_extruder_variant" and isinstance(names, list) and len(names) == len(value):
                new.append(names[position])
            else:
                # The profile has one value per key, shared by every variant of the
                # slot; without it the slot copies slot 1's value for that variant.
                new.append(_profile_value(slot.profile, key, value[position]))
    return value + new


def _pad_config(config: dict, count: int, added: list[AddedFilament]) -> dict:
    extra = len(added)
    positions = _slot_one_positions(config, count)
    variant_len = len(config["filament_self_index"]) if positions else count
    colours = config.get("filament_colour")
    if isinstance(colours, list) and len(colours) < count:
        # The CLI writes one entry for a dual-nozzle project; its purge recompute
        # needs one color per filament.
        config["filament_colour"] = colours + [colours[-1] if colours else "#FFFFFF"] * (count - len(colours))
    for key in sorted(GROWN_KEYS):
        value = config.get(key)
        if not isinstance(value, list):
            continue
        if positions and (key in FILAMENT_OPTIONS_WITH_VARIANT or key == "filament_self_index"):
            if len(value) == variant_len:
                config[key] = _pad_variant_key(config, key, value, positions, added, count)
                continue
        if len(value) != count:
            logger.warning("Not padding %s: %d entries for %d filaments", key, len(value), count)
            continue
        first = value[0] if value else ""
        if key == "filament_settings_id":
            new = [slot.profile.get("name", first) for slot in added]
        elif key == "filament_colour":
            new = [slot.colour for slot in added]
        elif key == "filament_self_index":
            new = [str(count + i + 1) for i in range(extra)]
        elif key == "filament_map":
            new = ["1"] * extra
        elif key == "filament_ids":
            new = [_profile_value(slot.profile, "filament_id", first) for slot in added]
        else:
            new = [_profile_value(slot.profile, key, first) for slot in added]
        config[key] = value + new
    for key in _SANDWICHED_KEYS:
        value = config.get(key)
        if not isinstance(value, list):
            continue
        if len(value) != count + 2:
            logger.warning("Not padding %s: %d entries for %d filaments", key, len(value), count)
            continue
        config[key] = value[:-1] + [""] * extra + value[-1:]
    # Both CLIs recompute the flush matrix when it is missing; a stale one of the
    # old size would not match the new filament count.
    config.pop("flush_volumes_matrix", None)
    return config


def _pad_plate_maps(settings: str, count: int, extra: int) -> str:
    def grow(match: re.Match) -> str:
        entries = match.group(2).split()
        if len(entries) != count:
            logger.warning("Not padding a plate's filament_maps: %d entries for %d filaments", len(entries), count)
            return match.group(0)
        return f"{match.group(1)}{' '.join(entries + ['1'] * extra)}{match.group(3)}"

    return _PLATE_FILAMENT_MAPS.sub(grow, settings)


def pad_project_filaments(model_bytes: bytes, added: list[AddedFilament]) -> bytes:
    """*model_bytes* with its filament settings grown by one entry per added slot.

    Returns the same object when nothing is added or the project filament count
    cannot be read. Only the config entries are rewritten; every other
    archive entry keeps its bytes, order and compression.
    """
    if not added:
        return model_bytes
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as source:
            config = _read_config(source)
            if config is None:
                return model_bytes
            ids = config.get("filament_settings_id")
            if not isinstance(ids, list):
                return model_bytes
            count = len(ids)
            out = BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
                for info in source.infolist():
                    data = source.read(info)
                    if info.filename == PROJECT_CONFIG_PATH:
                        data = json.dumps(_pad_config(config, count, added), indent=4, ensure_ascii=False).encode()
                    elif info.filename in (MODEL_SETTINGS_PATH, SLICE_INFO_PATH):
                        data = _pad_plate_maps(data.decode("utf-8"), count, len(added)).encode("utf-8")
                    target.writestr(info, data)
    except _UNREADABLE_ZIP as exc:
        logger.warning("Could not pad the project's filament settings (%s); sending the 3MF as is", exc)
        return model_bytes
    return out.getvalue()
