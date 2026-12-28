"""Small, defensive patches applied to resolved slicer profiles."""

from __future__ import annotations

import io
import json
import logging
import zipfile
from collections.abc import Sequence
from typing import TYPE_CHECKING

from backend.app.services.slicer_3mf_convert import sanitize_project_settings_sentinels
from backend.app.utils.archive_budget import ArchiveBudgetError, read_json_member
from backend.app.utils.slicer_strings import first_slicer_string
from backend.app.utils.threemf_tools import extract_project_filaments_from_3mf, supports_enabled_in_config

if TYPE_CHECKING:
    from backend.app.schemas.slicer import SliceRequest

logger = logging.getLogger(__name__)

_SUPPORT_KEYS = (
    "enable_support",
    "support_filament",
    "support_interface_filament",
    "support_type",
)


def patch_process_support_settings(process_json: str, source_3mf_bytes: bytes) -> str:
    """Carry an enabled source 3MF support setup onto the chosen process.

    The carry is intentionally one-way: a source can enable supports, but it
    cannot disable supports already enabled by the explicitly chosen process.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(source_3mf_bytes), "r") as archive:
            if "Metadata/project_settings.config" not in archive.namelist():
                return process_json
            source = read_json_member(archive, "Metadata/project_settings.config")
    except (ArchiveBudgetError, zipfile.BadZipFile, ValueError, UnicodeDecodeError, OSError, KeyError):
        return process_json
    if not isinstance(source, dict) or not supports_enabled_in_config(source):
        return process_json

    try:
        process = json.loads(process_json)
    except json.JSONDecodeError:
        return process_json
    if not isinstance(process, dict):
        return process_json

    for key in _SUPPORT_KEYS:
        if key in source:
            process[key] = source[key]
    return json.dumps(process)


def prepare_3mf_slice(model_bytes: bytes, process_json: str | None) -> tuple[bytes, str | None]:
    """Keep the original plate layout and embedded settings for the sidecar.

    Remove known sentinel values that the CLI validates as indices (#1201).
    When a picked process profile overrides embedded settings, carry source
    support settings onto it so explicit support geometry still slices (#1881).
    """
    model_bytes = sanitize_project_settings_sentinels(model_bytes)
    if process_json is not None:
        process_json = patch_process_support_settings(process_json, model_bytes)
    return model_bytes, process_json


def _source_plate_colours(model_bytes: bytes) -> list[str]:
    """Return source-project colours in slot order, or an empty list."""
    try:
        with zipfile.ZipFile(io.BytesIO(model_bytes), "r") as archive:
            return [str(item.get("color") or "") for item in extract_project_filaments_from_3mf(archive)]
    except (ArchiveBudgetError, zipfile.BadZipFile, OSError, ValueError):
        return []


def _preset_default_colour(profile: dict) -> str:
    return first_slicer_string(profile.get("default_filament_colour")) or ""


def patch_filament_profiles(
    filament_jsons: list[str],
    colours: list[str],
    model_bytes: bytes,
    temperatures: Sequence[int | None] = (),
    *,
    initial_layer_temperatures: Sequence[int | None] = (),
    flow_ratios: Sequence[float | None] = (),
) -> list[str]:
    """Apply per-slot colour, temperatures and flow ratio to resolved filament profiles.

    Priority is the caller's explicit colour, then the preset default, then
    the source project's colour. Invalid profile JSON remains untouched so
    the slicer can report the original profile error itself.
    """
    source_colours = _source_plate_colours(model_bytes) if filament_jsons else []
    overrides = (
        ("nozzle_temperature", temperatures),
        ("nozzle_temperature_initial_layer", initial_layer_temperatures),
        ("filament_flow_ratio", flow_ratios),
    )
    patched: list[str] = []
    for index, raw in enumerate(filament_jsons):
        try:
            profile = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Filament overrides skipped for slot %d: profile is not valid JSON", index + 1)
            patched.append(raw)
            continue
        if not isinstance(profile, dict):
            patched.append(raw)
            continue
        colour = (
            (colours[index].strip() if index < len(colours) and colours[index] else "")
            or _preset_default_colour(profile)
            or (source_colours[index].strip() if index < len(source_colours) and source_colours[index] else "")
        )
        changed = bool(colour)
        if colour:
            profile["filament_colour"] = [colour]
        for key, values in overrides:
            value = values[index] if index < len(values) else None
            if value is None:
                continue
            # Keep the array shape expected by nozzle variants. Bundled
            # preset stubs omit the variant count and take a single value.
            entries = profile.get(key)
            if not isinstance(entries, list) or not entries:
                entries = profile.get("filament_extruder_variant")
            count = len(entries) if isinstance(entries, list) and entries else 1
            profile[key] = [str(value)] * count
            changed = True
        patched.append(json.dumps(profile) if changed else raw)
    return patched


def patch_requested_filament_profiles(
    filament_jsons: list[str], model_bytes: bytes, request: SliceRequest
) -> list[str]:
    return patch_filament_profiles(
        filament_jsons,
        request.filament_colours,
        model_bytes,
        request.nozzle_temperatures,
        initial_layer_temperatures=request.initial_layer_nozzle_temperatures,
        flow_ratios=request.filament_flow_ratios,
    )
