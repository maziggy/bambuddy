"""3MF file parsing utilities for filament tracking.

This module provides functions to parse Bambu Lab 3MF files and extract
per-layer filament usage data from the embedded G-code. This enables
accurate partial usage reporting for multi-material prints.
"""

import hashlib
import io
import logging
import math
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from xml.etree.ElementTree import Element as XmlElement

import defusedxml.ElementTree as ET

from backend.app.utils.archive_budget import (
    DEFAULT_ARCHIVE_BUDGET,
    MAX_ARCHIVE_REFERENCES,
    MAX_FILAMENT_SLOTS,
    MAX_UPLOAD_BYTES,
    ArchiveBudgetError,
    ArchiveOutputBudgetWriter,
    read_json_member,
    read_text_member,
    read_xml_member,
    read_zip_member,
    validate_zip_archive,
)

logger = logging.getLogger(__name__)

# Default filament properties
DEFAULT_FILAMENT_DIAMETER = 1.75  # mm
DEFAULT_FILAMENT_DENSITY = 1.24  # g/cm³ (PLA)

# Semantic budgets for embedded G-code. The archive layer constrains inflated
# bytes; these limits additionally bound the number and size of Python objects
# retained while deriving per-layer usage snapshots.
MAX_GCODE_BYTES = 64 * 1024 * 1024
MAX_GCODE_LINES = 2_000_000
MAX_GCODE_LINE_LENGTH = 16_384
MAX_GCODE_LAYERS = 20_000
MAX_GCODE_LAYER_NUMBER = 100_000
MAX_TOOL_COUNT = MAX_FILAMENT_SLOTS
MAX_GCODE_SNAPSHOTS = MAX_GCODE_LAYERS
MAX_GCODE_SNAPSHOT_ENTRIES = 320_000
MAX_GCODE_SNIPPET_CHARS = 1024 * 1024
MAX_GCODE_OUTPUT_BYTES = MAX_GCODE_BYTES + (2 * MAX_GCODE_SNIPPET_CHARS)
MIN_TEMP_FREE_RESERVE_BYTES = 64 * 1024 * 1024

_BED_TEMPERATURE_KEYS: dict[str, tuple[str, str]] = {
    "cool plate": ("cool_plate_temp_initial_layer", "cool_plate_temp"),
    "engineering plate": ("eng_plate_temp_initial_layer", "eng_plate_temp"),
    "3d effect plate": ("effect_plate_temp_initial_layer", "effect_plate_temp"),
    "high temp plate": ("hot_plate_temp_initial_layer", "hot_plate_temp"),
    "smooth pei plate": ("hot_plate_temp_initial_layer", "hot_plate_temp"),
    "textured pei": ("textured_plate_temp_initial_layer", "textured_plate_temp"),
    "textured pei plate": ("textured_plate_temp_initial_layer", "textured_plate_temp"),
    "textured cool plate": ("textured_cool_plate_temp_initial_layer", "textured_cool_plate_temp"),
    "supertack plate": ("supertack_plate_temp_initial_layer", "supertack_plate_temp"),
    "cool plate supertack": ("supertack_plate_temp_initial_layer", "supertack_plate_temp"),
}
_GENERIC_BED_TEMPERATURE_KEYS = ("bed_temperature_initial_layer", "bed_temperature")


def parse_gcode_layer_filament_usage(gcode_content: str) -> dict[int, dict[int, float]]:
    """Parse G-code to extract per-layer, per-filament cumulative extrusion in mm.

    This function tracks filament extrusion across layers and tool changes,
    building a cumulative usage map that can be used to calculate partial
    usage at any layer.

    Args:
        gcode_content: The raw G-code content as a string

    Returns:
        A nested dictionary mapping layer numbers to filament usage:
        {layer: {filament_id: cumulative_mm}, ...}

    Example:
        {0: {0: 125.5}, 1: {0: 250.0, 1: 50.0}, 2: {0: 375.0, 1: 150.0}}

        This shows:
        - Layer 0: filament 0 used 125.5mm cumulative
        - Layer 1: filament 0 used 250mm cumulative, filament 1 used 50mm
        - Layer 2: filament 0 used 375mm cumulative, filament 1 used 150mm

    G-code commands parsed:
        - M73 L<layer>: Layer change marker
        - M620 S<filament>: Filament/tool change (S255 = unload)
        - M82/M83: Select absolute or relative extrusion. A file that names
          neither is read as relative, which is what the slicers emit; the
          firmware itself powers up absolute, so such a file is ambiguous and
          the run is logged as a warning instead of being taken silently (#627).
        - G92 E<position>: Reset the extrusion coordinate without extruding
        - G0/G1/G2/G3 E<amount>: Net extrusion moves
    """
    layer_filaments: dict[int, dict[int, float]] = {}
    current_layer = 0
    active_filament: int | None = None
    relative_extrusion = True
    extrusion_mode_declared = False
    extrusion_position = 0.0
    cumulative_extrusion: dict[int, float] = {}  # filament_id -> total mm
    line_count = 0
    layer_count = 0
    snapshot_count = 0
    snapshot_entries = 0

    if len(gcode_content) > MAX_GCODE_BYTES:
        raise ArchiveBudgetError("embedded G-code exceeds the character budget")

    for line in io.StringIO(gcode_content):
        line_count += 1
        if line_count > MAX_GCODE_LINES:
            raise ArchiveBudgetError("embedded G-code exceeds the line-count budget")
        if len(line) > MAX_GCODE_LINE_LENGTH:
            raise ArchiveBudgetError("embedded G-code exceeds the line-length budget")
        line = line.strip()
        if not line:
            continue

        # Handle comments - skip but check for layer markers
        if line.startswith(";"):
            # Some slicers use comment-based layer markers
            # e.g., "; CHANGE_LAYER" or ";LAYER_CHANGE"
            continue

        # Split line into command and inline comment
        if ";" in line:
            line = line.split(";")[0].strip()

        # Extract command and parameters
        parts = line.split()
        if not parts:
            continue
        cmd = parts[0].upper()

        # Layer change: M73 L<layer>
        # Bambu printers use M73 with L parameter for layer indication
        if cmd == "M73":
            for part in parts[1:]:
                part_upper = part.upper()
                if part_upper.startswith("L"):
                    try:
                        new_layer = int(part[1:])
                        if not 0 <= new_layer <= MAX_GCODE_LAYER_NUMBER:
                            raise ArchiveBudgetError("embedded G-code contains an unsupported layer number")
                        layer_count += 1
                        if layer_count > MAX_GCODE_LAYERS:
                            raise ArchiveBudgetError("embedded G-code exceeds the layer-count budget")
                        # Save current state before layer change
                        if cumulative_extrusion:
                            snapshot_count += 1
                            snapshot_entries += len(cumulative_extrusion)
                            if snapshot_count > MAX_GCODE_SNAPSHOTS:
                                raise ArchiveBudgetError("embedded G-code exceeds the snapshot-count budget")
                            if snapshot_entries > MAX_GCODE_SNAPSHOT_ENTRIES:
                                raise ArchiveBudgetError("embedded G-code exceeds the snapshot-entry budget")
                            layer_filaments[current_layer] = _snapshot(cumulative_extrusion)
                        current_layer = new_layer
                    except ArchiveBudgetError:
                        raise
                    except ValueError:
                        pass  # Skip G-code lines with unparseable layer numbers

        # Filament change: M620 S<filament>
        # Bambu uses M620 for AMS filament switching
        # S255 means full unload (no active filament)
        elif cmd == "M620":
            for part in parts[1:]:
                part_upper = part.upper()
                if part_upper.startswith("S"):
                    filament_str = part[1:]
                    if filament_str == "255":
                        # Full unload - no active filament
                        active_filament = None
                    else:
                        try:
                            # Extract digits (e.g., "0A" -> 0, "1" -> 1)
                            match = re.match(r"(\d+)", filament_str)
                            if match:
                                tool_id = int(match.group(1))
                                if not 0 <= tool_id < MAX_TOOL_COUNT:
                                    raise ArchiveBudgetError("embedded G-code contains an unsupported tool number")
                                active_filament = tool_id
                        except ArchiveBudgetError:
                            raise
                        except (ValueError, AttributeError):
                            pass  # Skip unparseable filament switch commands

        elif cmd in ("M82", "M83"):
            relative_extrusion = cmd == "M83"
            extrusion_mode_declared = True

        elif cmd in ("G0", "G1", "G2", "G3", "G92"):
            for part in parts[1:]:
                if not part.upper().startswith("E"):
                    continue
                try:
                    value = float(part[1:])
                except ValueError:
                    continue
                if not math.isfinite(value):
                    continue
                if cmd == "G92":
                    extrusion_position = value
                    continue

                # Track the coordinate during unloaded moves too, without charging a spool.
                delta = value if relative_extrusion else value - extrusion_position
                extrusion_position = extrusion_position + value if relative_extrusion else value
                if not math.isfinite(extrusion_position) or not math.isfinite(delta):
                    raise ArchiveBudgetError("embedded G-code extrusion coordinate is not finite")
                if active_filament is None:
                    continue
                updated = cumulative_extrusion.get(active_filament, 0) + delta
                if not math.isfinite(updated):
                    raise ArchiveBudgetError("embedded G-code extrusion total is not finite")
                cumulative_extrusion[active_filament] = updated

    # A file that extrudes without ever naming a mode is ambiguous: the slicers
    # always emit M82/M83, and a file that does not may be absolute (the firmware
    # default) while it is read as relative here. Say so, so a wrong spool weight
    # stays traceable instead of looking like a slicer number (#627).
    if cumulative_extrusion and not extrusion_mode_declared:
        logger.warning(
            "G-code has extrusion but never declares an extrusion mode (M82/M83); "
            "reading it as relative. An absolute file is over-counted.",
        )

    # Save final layer state
    if cumulative_extrusion:
        snapshot_count += 1
        snapshot_entries += len(cumulative_extrusion)
        if snapshot_count > MAX_GCODE_SNAPSHOTS:
            raise ArchiveBudgetError("embedded G-code exceeds the snapshot-count budget")
        if snapshot_entries > MAX_GCODE_SNAPSHOT_ENTRIES:
            raise ArchiveBudgetError("embedded G-code exceeds the snapshot-entry budget")
        layer_filaments[current_layer] = _snapshot(cumulative_extrusion)

    return layer_filaments


def _snapshot(cumulative_extrusion: dict[int, float]) -> dict[int, float]:
    return {filament: max(mm, 0.0) for filament, mm in cumulative_extrusion.items()}


def mm_to_grams(
    length_mm: float,
    diameter_mm: float = DEFAULT_FILAMENT_DIAMETER,
    density_g_cm3: float = DEFAULT_FILAMENT_DENSITY,
) -> float:
    """Convert filament length in mm to weight in grams.

    Uses the formula: mass = volume × density
    where volume = π × r² × length

    Args:
        length_mm: Length of filament in millimeters
        diameter_mm: Filament diameter in millimeters (default: 1.75)
        density_g_cm3: Material density in g/cm³ (default: 1.24 for PLA)

    Returns:
        Weight in grams
    """
    radius_cm = (diameter_mm / 2) / 10  # Convert mm to cm
    length_cm = length_mm / 10  # Convert mm to cm
    volume_cm3 = math.pi * radius_cm * radius_cm * length_cm
    return volume_cm3 * density_g_cm3


def _plate_number_of(name: str) -> int | None:
    filename = name.rsplit("/", 1)[-1]
    if not filename.startswith("plate_") or not filename.endswith(".gcode"):
        return None
    try:
        return int(filename[len("plate_") : -len(".gcode")])
    except ValueError:
        return None


def _layer_gcode_member(names: list[str], plate_id: int | None) -> str | None:
    """Choose one G-code member without confusing zip order for plate order."""
    gcode_names = [name for name in names if name.endswith(".gcode")]
    if not gcode_names:
        return None

    numbered = [(number, name) for name in gcode_names if (number := _plate_number_of(name)) is not None]
    if plate_id is not None:
        for number, name in numbered:
            if number == plate_id:
                return name
        # A lone unnumbered member is unambiguous even when the caller has a
        # queue/archive plate id from a slicer that does not encode it here.
        if len(gcode_names) == 1 and not numbered:
            return gcode_names[0]
        return None
    if numbered:
        return min(numbered)[1]
    return gcode_names[0]


def default_plate_number(names: list[str]) -> int | None:
    """Resolve the default G-code's original plate number, using numeric order.

    Separately exported plates keep their original ``plate_N.gcode`` member
    name. Return ``None`` for unsliced files or unnumbered/non-positive members
    so dispatch can retain its plate-1 fallback.
    """
    selected = _layer_gcode_member(names, None)
    number = _plate_number_of(selected) if selected is not None else None
    return number if number is not None and number > 0 else None


def names_carry_gcode(names: list[str]) -> bool:
    """Return whether 3MF member names include printer-executable G-code.

    Archive capabilities and library imports must use the same answer. 3MF
    filenames are not reliable evidence: sliced exports may be named either
    ``Foo.3mf`` or ``Foo.gcode.3mf`` (issue #132). Only canonical positive
    plate members count because dispatch addresses that exact path.
    """
    return any(re.fullmatch(r"Metadata/plate_[1-9]\d*\.gcode", name) for name in names)


def inspect_3mf_gcode(file_path: Path | str) -> bool | None:
    """Read the central directory, returning None when the ZIP cannot be opened."""
    try:
        with zipfile.ZipFile(file_path, "r") as archive:
            return names_carry_gcode(archive.namelist())
    except (OSError, ValueError, zipfile.BadZipFile):
        return None


def carries_gcode(file_path: Path | str) -> bool:
    """Return whether a readable 3MF contains a dispatchable plate."""
    return inspect_3mf_gcode(file_path) is True


def extract_layer_filament_usage_from_3mf(
    file_path: Path,
    plate_id: int | None = None,
) -> dict[int, dict[int, float]] | None:
    """Extract per-layer filament usage from a 3MF file's embedded G-code.

    Args:
        file_path: Path to the 3MF file.
        plate_id: Plate to read. A missing requested plate returns ``None`` so
            callers can use bounded linear scaling instead of another plate's
            layer data.

    Returns:
        Dictionary mapping layers to filament usage, or None if parsing fails.
        Format: {layer: {filament_id: cumulative_mm}, ...}
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            gcode_path = _layer_gcode_member(zf.namelist(), plate_id)
            if gcode_path is None:
                return None
            gcode_content = read_text_member(zf, gcode_path, max_bytes=MAX_GCODE_BYTES, errors="ignore")

            return parse_gcode_layer_filament_usage(gcode_content)
    except Exception:
        return None


def get_cumulative_usage_at_layer(
    layer_usage: dict[int, dict[int, float]],
    target_layer: int,
) -> dict[int, float]:
    """Get cumulative filament usage (in mm) up to and including target_layer.

    Args:
        layer_usage: The output from parse_gcode_layer_filament_usage()
        target_layer: The layer number to get usage for

    Returns:
        Dictionary of {filament_id: cumulative_mm} for each filament used
        up to target_layer. Returns empty dict if no data available.
    """
    if not layer_usage:
        return {}

    # Find the highest recorded layer <= target_layer
    # (we store snapshots at layer changes, so we need the closest one)
    relevant_layers = [layer for layer in layer_usage if layer <= target_layer]
    if not relevant_layers:
        return {}

    max_layer = max(relevant_layers)
    return layer_usage.get(max_layer, {})


def slicer_grams_at_layer(
    layer_usage: dict[int, dict[int, float]],
    target_layer: int,
    filament_usage: list[dict],
) -> dict[int, float]:
    """Grams per 1-based slot for a print stopped at ``target_layer`` (#3317).

    The slicer's weight for each filament, times the share of that filament's
    whole-print feed the G-code has done by ``target_layer``. A finished print
    is charged the slicer's weight, and the G-code feeds more than the slicer
    counts (the start sequence, the purge at a filament change) and ahead of
    the layers it serves, so its grams on their own charged a print cancelled
    near the end more than the same print finished.

    Only slots the slicer weighed and the G-code fed by then; the caller
    converts the others from millimetres.
    """
    if not layer_usage:
        return {}
    final = layer_usage[max(layer_usage)]
    at_layer = get_cumulative_usage_at_layer(layer_usage, target_layer)
    slicer_grams: dict[int, float] = {}
    for usage in filament_usage:
        slot_id, used_g = usage.get("slot_id"), usage.get("used_g") or 0
        if isinstance(slot_id, int) and used_g > 0:
            slicer_grams.setdefault(slot_id, used_g)
    grams: dict[int, float] = {}
    for filament_id, mm in at_layer.items():
        slot_id = filament_id + 1
        total_mm = final.get(filament_id, 0)
        if slot_id in slicer_grams and total_mm > 0:
            # The end sequence can retract a little after the last snapshot.
            grams[slot_id] = slicer_grams[slot_id] * min(mm / total_mm, 1.0)
    return grams


def extract_filament_properties_from_3mf(file_path: Path) -> dict[int, dict]:
    """Extract filament properties (density, diameter, type) from 3MF metadata.

    Args:
        file_path: Path to the 3MF file

    Returns:
        Dictionary mapping filament IDs to their properties:
        {filament_id: {"diameter": 1.75, "density": 1.24, "type": "PLA"}, ...}

        Note: filament_id is 1-based (matches slot_id in slice_info.config)
    """
    properties: dict[int, dict] = {}
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            # Try slice_info.config first for filament types
            if "Metadata/slice_info.config" in zf.namelist():
                root = read_xml_member(zf, "Metadata/slice_info.config")
                for f in root.findall(".//filament"):
                    try:
                        # id is 1-based in slice_info.config
                        fid = int(f.get("id", 0))
                        properties[fid] = {
                            "type": f.get("type", "PLA"),
                            "diameter": DEFAULT_FILAMENT_DIAMETER,
                            "density": DEFAULT_FILAMENT_DENSITY,
                        }
                    except ValueError:
                        pass  # Skip filament entries with unparseable IDs

            # Try project_settings.config for density values
            if "Metadata/project_settings.config" in zf.namelist():
                try:
                    data = read_json_member(zf, "Metadata/project_settings.config")
                    densities = data.get("filament_density", [])
                    for i, density in enumerate(densities):
                        # project_settings uses 0-based indexing, convert to 1-based
                        fid = i + 1
                        if fid not in properties:
                            properties[fid] = {
                                "type": "",
                                "diameter": DEFAULT_FILAMENT_DIAMETER,
                            }
                        try:
                            properties[fid]["density"] = float(density)
                        except (ValueError, TypeError):
                            properties[fid]["density"] = DEFAULT_FILAMENT_DENSITY
                except ValueError:
                    pass  # Skip malformed project_settings.config JSON
    except Exception:
        pass  # Return whatever properties were collected before the error

    return properties


def _first_settings_id(value: object) -> str | None:
    """A ``*_settings_id`` value is usually a string, occasionally a list (one
    entry per extruder). Return the first non-empty string, else None."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def preview_build_volume(config: object) -> dict[str, int] | None:
    """Get usable dimensions from slicer coordinates and printable height."""
    if not isinstance(config, dict):
        return None

    points: list[tuple[float, float]] = []
    area = config.get("printable_area")
    if isinstance(area, list):
        for coord in area:
            if not isinstance(coord, str) or "x" not in coord:
                continue
            try:
                x, y = map(float, coord.split("x"))
            except ValueError:
                continue
            if math.isfinite(x) and math.isfinite(y):
                points.append((x, y))

    width = depth = 0.0
    if len(points) >= 3:
        xs, ys = zip(*points, strict=True)
        width, depth = max(xs) - min(xs), max(ys) - min(ys)
    dimensions_known = width > 0 and depth > 0 and math.isfinite(width) and math.isfinite(depth)
    try:
        height = float(config.get("printable_height", 0))
    except (TypeError, ValueError, OverflowError):
        height = 0.0
    height_known = height > 0 and math.isfinite(height)
    if not dimensions_known and not height_known:
        return None
    return {
        "x": math.ceil(width) if dimensions_known else 256,
        "y": math.ceil(depth) if dimensions_known else 256,
        "z": math.ceil(height) if height_known else 256,
    }


def preview_metadata_from_3mf(zf: zipfile.ZipFile) -> dict[str, dict[str, int] | list[str] | None]:
    try:
        config = read_json_member(zf, "Metadata/project_settings.config")
    except (KeyError, ValueError, OSError, zipfile.BadZipFile, RecursionError):
        return {}

    colors = config.get("filament_colour") if isinstance(config, dict) else None
    return {
        "build_volume": preview_build_volume(config),
        "filament_colors": [color if isinstance(color, str) else "" for color in colors]
        if isinstance(colors, list)
        else [],
    }


def extract_embedded_presets_from_3mf(zf: zipfile.ZipFile) -> dict[str, str | None]:
    """Read the printer / process preset names a 3MF project was prepared with.

    BambuStudio / OrcaSlicer write the chosen preset names into
    ``Metadata/project_settings.config`` (``printer_settings_id`` and
    ``print_settings_id``). The SliceModal uses them to default its printer
    and process dropdowns to what the file was sliced for (#1325) instead of
    blindly taking the first listed preset.

    Returns ``{"printer": <name|None>, "process": <name|None>}``. Every failure
    mode (missing config, malformed JSON, unexpected shape) yields ``None``
    values so the modal falls back to its own defaults.
    """
    result: dict[str, str | None] = {"printer": None, "process": None}
    try:
        if "Metadata/project_settings.config" not in zf.namelist():
            return result
        data = read_json_member(zf, "Metadata/project_settings.config")
    except (KeyError, ValueError, OSError):
        return result
    if not isinstance(data, dict):
        return result
    result["printer"] = _first_settings_id(data.get("printer_settings_id"))
    result["process"] = _first_settings_id(data.get("print_settings_id"))
    return result


def _nozzle_plate_filaments(root: XmlElement, plate_id: int | None) -> list[XmlElement]:
    if plate_id is None:
        return root.findall(".//filament")
    for plate in root.findall(".//plate"):
        for metadata in plate.findall("metadata"):
            if metadata.get("key") == "index":
                try:
                    if int(metadata.get("value", "")) == plate_id:
                        return plate.findall(".//filament")
                except (TypeError, ValueError):
                    pass
    return []


def extract_nozzle_mapping_from_3mf(zf: zipfile.ZipFile, plate_id: int | None = None) -> dict[int, int] | None:
    """Extract per-slot nozzle/extruder mapping from a 3MF file.

    On dual-nozzle printers (H2D, H2D Pro), each filament slot is assigned to a
    specific nozzle. The slicer may override user preferences when using "Auto For
    Flush" mode, so the actual assignment comes from slice_info.config group_id
    attributes, not from the user's filament_nozzle_map preference.

    Priority:
        1. group_id on <filament> elements in slice_info.config (actual assignment)
        2. filament_nozzle_map in project_settings.config (user preference fallback)

    Both are mapped through physical_extruder_map to get MQTT extruder IDs (0=right, 1=left).

    Args:
        zf: An open ZipFile of the 3MF archive
        plate_id: Optional selected plate; an unknown plate has no mapping.

    Returns:
        Dictionary mapping {slot_id: extruder_id} for dual-nozzle files,
        or None if single-nozzle, missing data, or parse error.
    """
    try:
        if "Metadata/project_settings.config" not in zf.namelist():
            return None

        data = read_json_member(zf, "Metadata/project_settings.config")

        physical_extruder_map = data.get("physical_extruder_map")
        if not physical_extruder_map or len(physical_extruder_map) <= 1:
            return None  # Single-nozzle printer

        # Check if only one extruder is active.
        # If so, we can skip the mapping and just assign all slots to that extruder.
        # extruder_nozzle_stats format: ["Standard#0|High Flow#0", "Standard#1"]
        # Each entry = one extruder. Format: <NozzleVolumeType>#<count>[|...]
        # #N is the count of physical nozzles of that type (0 = none installed).
        # Types: Standard, High Flow, Hybrid, TPU High Flow

        active_extruders = []
        for stats_str in data.get("extruder_nozzle_stats") or []:
            nozzle_counts = [n.partition("#")[2] for n in stats_str.split("|")]
            active_extruders.append(1 if any(c not in ("0", "") for c in nozzle_counts) else 0)

        # Parse slice_info once: needed by both the single-active shortcut
        # (to verify the slice is actually single-group, #1825) and Priority 1.
        si_root: ET.Element | None = None
        filament_elems = []
        distinct_group_ids: set[int] = set()
        if "Metadata/slice_info.config" in zf.namelist():
            si_root = read_xml_member(zf, "Metadata/slice_info.config")
            filament_elems = _nozzle_plate_filaments(si_root, plate_id)
            if plate_id is not None and not filament_elems:
                return None
            for filament_elem in filament_elems:
                gid = filament_elem.get("group_id")
                if gid is not None:
                    try:
                        distinct_group_ids.add(int(gid))
                    except (ValueError, TypeError):
                        pass

        # A single-active shortcut needs stats for every physical extruder.
        # Inherited profiles can carry a shorter list. Stats can also
        # under-report a second High-Flow nozzle (#1825), so a slice
        # showing two groups keeps its own assignments.
        single_active = len(active_extruders) == len(physical_extruder_map) and sum(active_extruders) == 1
        if single_active and len(distinct_group_ids) <= 1:
            nozzle_mapping: dict[int, int] = {}
            active_idx = active_extruders.index(1)
            target_extruder = int(physical_extruder_map[active_idx])
            if si_root is not None:
                for filament_elem in filament_elems:
                    try:
                        nozzle_mapping[int(filament_elem.get("id"))] = target_extruder
                    except (ValueError, TypeError):
                        pass
            return nozzle_mapping or None

        # Priority 1: Use group_id from slice_info filament elements.
        # This reflects the actual slicer assignment (respects "Auto For Flush").
        nozzle_mapping: dict[int, int] = {}
        if si_root is not None:
            for filament_elem in filament_elems:
                group_id_str = filament_elem.get("group_id")
                filament_id_str = filament_elem.get("id")
                if group_id_str is not None and filament_id_str:
                    try:
                        group_id = int(group_id_str)
                        slot_id = int(filament_id_str)
                        if group_id < len(physical_extruder_map):
                            nozzle_mapping[slot_id] = int(physical_extruder_map[group_id])
                    except (ValueError, TypeError, IndexError):
                        pass

        if nozzle_mapping:
            return nozzle_mapping

        # Priority 2: Fall back to filament_nozzle_map (user preference).
        # This is correct when the user manually assigned nozzles, but may be
        # wrong when the slicer overrides via "Auto For Flush".
        filament_nozzle_map = data.get("filament_nozzle_map")
        if not filament_nozzle_map:
            return None

        printed_slots = {int(elem.get("id")) for elem in filament_elems if elem.get("id")}
        for i, slicer_ext_str in enumerate(filament_nozzle_map):
            slot_id = i + 1
            if plate_id is not None and slot_id not in printed_slots:
                continue
            try:
                slicer_ext = int(slicer_ext_str)
                if slicer_ext < len(physical_extruder_map):
                    nozzle_mapping[slot_id] = int(physical_extruder_map[slicer_ext])
            except (ValueError, TypeError, IndexError):
                pass

        return nozzle_mapping if nozzle_mapping else None
    except Exception:
        return None


def slice_filament_is_used(filament: XmlElement, amount: float) -> bool:
    if amount > 0:
        return True
    return amount == 0 and any(
        (filament.get(flag) or "").strip().lower() == "true"
        for flag in ("directly_used", "used_for_object", "used_for_support")
    )


def fed_filament_slot_ids(usage: list[dict]) -> set[int]:
    """Include marked zero-gram support beside a usable slicer weight."""
    if not any((row.get("used_g") or 0) > 0 for row in usage):
        return set()
    return {
        row["slot_id"]
        for row in usage
        if row.get("slot_id") and ((row.get("used_g") or 0) > 0 or row.get("slicer_used"))
    }


def extract_filament_usage_from_3mf(file_path: Path, plate_id: int | None = None) -> list[dict]:
    """Extract per-filament total usage from 3MF slice_info.config.

    This extracts the slicer-estimated total usage per filament slot,
    not the per-layer breakdown.

    Args:
        file_path: Path to the 3MF file
        plate_id: Optional plate index to filter for (for multi-plate files)

    Returns:
        List of filament usage dictionaries:
        [{"slot_id": 1, "used_g": 50.5, "type": "PLA", "color": "#FF0000"}, ...]
    """
    filament_usage = []
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            if "Metadata/slice_info.config" not in zf.namelist():
                return []

            root = read_xml_member(zf, "Metadata/slice_info.config")

            filament_elements = root.findall(".//filament") if plate_id is None else []
            if plate_id is not None:
                for plate_elem in root.findall(".//plate"):
                    meta = plate_elem.find("metadata[@key='index']")
                    try:
                        plate_index = int(meta.get("value", "0")) if meta is not None else None
                    except ValueError:
                        continue
                    if plate_index == plate_id:
                        filament_elements = plate_elem.findall("filament")
                        break

            for filament in filament_elements:
                try:
                    slot_id = int(filament.get("id", ""))
                    used_amount = float(filament.get("used_g", "0"))
                except (ValueError, TypeError):
                    continue
                row = {
                    "slot_id": slot_id,
                    "used_g": used_amount,
                    "type": filament.get("type", ""),
                    "color": filament.get("color", ""),
                }
                if used_amount == 0 and slice_filament_is_used(filament, used_amount):
                    row["slicer_used"] = True
                filament_usage.append(row)
    except Exception:
        pass  # Return whatever usage data was collected before the error

    return filament_usage


def extract_plate_estimates_from_3mf(file_path: Path) -> dict[str, dict] | None:
    """Read each sliced plate's prediction and filament weight in one pass."""
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            names = zf.namelist()
            estimates = {
                str(int(match.group(1))): {"seconds": None, "grams": None}
                for name in names
                if (match := re.fullmatch(r"Metadata/plate_(\d{1,9})\.gcode", name)) and int(match.group(1)) > 0
            }
            if "Metadata/slice_info.config" not in names:
                return estimates
            root = read_xml_member(zf, "Metadata/slice_info.config")
    except Exception as exc:
        logger.debug("Could not read 3MF plate estimates: %s", type(exc).__name__)
        return None

    for plate in root.findall(".//plate"):
        metadata = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
        try:
            index = int(metadata.get("index") or 0)
        except ValueError:
            continue
        if index <= 0:
            continue
        try:
            prediction = int(metadata.get("prediction") or 0)
            seconds = prediction if 0 < prediction <= 2**31 - 1 else None
        except ValueError:
            seconds = None
        grams = 0.0
        for filament in plate.findall("filament"):
            try:
                weight = float(filament.get("used_g") or 0)
            except ValueError:
                continue
            if math.isfinite(weight) and 0 < weight <= 100_000:
                grams += weight
        estimates[str(index)] = {"seconds": seconds, "grams": round(grams, 2) if 0 < grams <= 100_000 else None}
    return estimates


def extract_print_time_from_3mf(file_path: Path, plate_id: int | None = None) -> int | None:
    """Extract the slicer's predicted print time from a 3MF's slice_info.config.

    Multi-plate 3MFs carry one ``<plate><metadata key="prediction" .../></plate>``
    per plate. The archive-level `print_time_seconds` is the sum across all plates
    (see services/archive.py:200-264, #1593). For per-plate UI / notifications,
    callers re-read the 3MF and request the specific plate's value via this helper.

    Args:
        file_path: Path to the 3MF file
        plate_id: Plate index to filter for; if None, returns the first plate's
            ``prediction`` (matches the legacy single-plate read).

    Returns:
        Predicted print time in seconds, or None if not found / unparseable.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            if "Metadata/slice_info.config" not in zf.namelist():
                return None

            root = read_xml_member(zf, "Metadata/slice_info.config")

            if plate_id is not None:
                for plate_elem in root.findall(".//plate"):
                    plate_index = None
                    for meta in plate_elem.findall("metadata"):
                        if meta.get("key") == "index":
                            try:
                                plate_index = int(meta.get("value", "0"))
                            except ValueError:
                                pass  # Skip plate with unparseable index
                            break

                    if plate_index == plate_id:
                        for meta in plate_elem.findall("metadata"):
                            if meta.get("key") == "prediction":
                                try:
                                    return int(meta.get("value", "0"))
                                except ValueError:
                                    return None
                        break
            else:
                plate_elem = root.find(".//plate")
                if plate_elem is not None:
                    for meta in plate_elem.findall("metadata"):
                        if meta.get("key") == "prediction":
                            try:
                                return int(meta.get("value", "0"))
                            except ValueError:
                                return None
    except Exception as e:
        logger.warning("Failed to extract print time from %s: %s", file_path, e)

    return None


def model_plate_names_and_objects(
    root: XmlElement,
) -> tuple[dict[int, str], dict[int, list[str]], dict[str, str]]:
    """Read custom plate names and assignments to named objects."""
    plate_names: dict[int, str] = {}
    plate_object_ids: dict[int, list[str]] = {}
    object_names_by_id: dict[str, str] = {}
    # Build object ID -> name map
    for obj_elem in root.findall(".//object"):
        obj_id = obj_elem.get("id")
        if not obj_id:
            continue
        name_meta = obj_elem.find("metadata[@key='name']")
        obj_name = name_meta.get("value") if name_meta is not None else None
        if obj_name:
            object_names_by_id[obj_id] = obj_name

    for plate_elem in root.findall(".//plate"):
        plater_id = None
        plater_name = None
        for meta in plate_elem.findall("metadata"):
            key = meta.get("key")
            value = meta.get("value")
            if key == "plater_id" and value:
                try:
                    plater_id = int(value)
                except ValueError:
                    pass  # Skip plate with non-numeric plater_id
            elif key == "plater_name" and value:
                plater_name = value.strip()
        if plater_id is not None and plater_name:
            plate_names[plater_id] = plater_name

        if plater_id is not None:
            for instance_elem in plate_elem.findall("model_instance"):
                for inst_meta in instance_elem.findall("metadata"):
                    if inst_meta.get("key") == "object_id":
                        obj_id = inst_meta.get("value")
                        if not obj_id:
                            continue
                        plate_object_ids.setdefault(plater_id, [])
                        if obj_id not in plate_object_ids[plater_id]:
                            plate_object_ids[plater_id].append(obj_id)
    return plate_names, plate_object_ids, object_names_by_id


def _model_settings_bed_type(zf: zipfile.ZipFile, plate_id: int) -> str | None:
    member = "Metadata/model_settings.config"
    if member not in zf.namelist():
        return None
    try:
        root = read_xml_member(zf, member)
    except (ET.ParseError, OSError):
        return None
    for plate in root.findall(".//plate"):
        index = plate.find("metadata[@key='plater_id']")
        try:
            if index is None or int(index.get("value", "")) != plate_id:
                continue
        except ValueError:
            continue
        bed_type = plate.find("metadata[@key='bed_type']")
        return _concrete_bed_type(bed_type.get("value")) if bed_type is not None else None
    return None


def extract_bed_type_from_3mf(file_path: Path, plate_id: int | None = None) -> str | None:
    """Extract the build plate type (`curr_bed_type`) for a specific plate (#1281).

    ``archive.bed_type`` is captured at ingest time but is one value per archive
    (the first plate's `curr_bed_type` — see services/archive.py:235). For a
    multi-plate 3MF where different plates target different beds (e.g. a 40-plate
    file mixing PEI + Engineering), the archive-level value lies. When a queue
    item or print modal targets a specific plate, this re-reads the 3MF and
    returns that plate's actual bed type.

    Args:
        file_path: Path to the 3MF file
        plate_id: Plate index to filter for. Without an index, use the first plate.

    Returns:
        Bed type string (e.g. "Textured PEI Plate"), or None if not found.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            if "Metadata/slice_info.config" not in zf.namelist():
                return None
            if plate_id is None:
                root = read_xml_member(zf, "Metadata/slice_info.config")
                plate = root.find(".//plate")
                meta = plate.find("metadata[@key='curr_bed_type']") if plate is not None else None
                return _concrete_bed_type(meta.get("value")) if meta is not None else None

            bed_type, _, ambiguous = _bed_context_for_plate(zf, plate_id)
            if ambiguous:
                return None
            if bed_type is not None or "Metadata/project_settings.config" not in zf.namelist():
                return bed_type
            data = read_json_member(zf, "Metadata/project_settings.config")
            return _concrete_bed_type(data.get("curr_bed_type"))
    except Exception:
        pass  # Return None on any failure rather than raising — caller decides

    return None


def _positive_temperature(value: object, filament_ids: set[int] | None = None) -> int | None:
    """Return the highest positive temperature from a slicer scalar/list."""
    if isinstance(value, list):
        values = [
            candidate for index, candidate in enumerate(value, start=1) if filament_ids is None or index in filament_ids
        ]
    else:
        values = [value]
    parsed: list[int] = []
    for candidate in values:
        try:
            temperature = int(float(candidate))
        except (TypeError, ValueError):
            continue
        if temperature > 0:
            parsed.append(temperature)
    return max(parsed) if parsed else None


def _normalized_bed_type(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value).strip().lower()).strip()


def _concrete_bed_type(value: object) -> str | None:
    if not isinstance(value, str) or _normalized_bed_type(value) in {"", "default plate"}:
        return None
    return value.strip()


def bed_temperature_from_config(
    data: dict,
    bed_type: str | None = None,
    filament_ids: set[int] | None = None,
) -> int | None:
    """Resolve the target from ``curr_bed_type`` and its matching slicer keys.

    Bambu stores temperatures for every supported plate in one project config.
    Reading the first generic-looking key therefore selects the wrong plate.
    Unknown plate names may use the generic keys.
    """
    selected_type = bed_type if bed_type is not None else data.get("curr_bed_type")
    specific_keys = _BED_TEMPERATURE_KEYS.get(_normalized_bed_type(selected_type), ())
    for key in (*specific_keys, *_GENERIC_BED_TEMPERATURE_KEYS):
        temperature = _positive_temperature(data.get(key), filament_ids)
        if temperature is not None:
            return temperature
    return None


def _bed_context_for_plate(zf: zipfile.ZipFile, plate_id: int | None) -> tuple[str | None, set[int] | None, bool]:
    """Return bed type, used filament slots, and ambiguity for one plate."""
    if "Metadata/slice_info.config" not in zf.namelist():
        return None, None, plate_id is not None
    root = read_xml_member(zf, "Metadata/slice_info.config")
    plates = root.findall(".//plate")
    if plate_id is None and len(plates) != 1:
        return None, None, True

    matches: list[tuple[XmlElement, int | None]] = []
    for plate in plates:
        index_metadata = plate.findall("metadata[@key='index']")
        indices = []
        for meta in index_metadata:
            try:
                indices.append(int(meta.get("value", "")))
            except ValueError:
                continue

        if plate_id is None:
            index = indices[0] if len(index_metadata) == len(indices) == 1 else None
            matches.append((plate, index))
            break
        if plate_id in indices:
            if len(index_metadata) != 1:
                return None, None, True
            matches.append((plate, plate_id))

    if len(matches) != 1:
        return None, None, True
    plate, index = matches[0]
    bed_type = _model_settings_bed_type(zf, index) if index is not None else None
    if bed_type is None:
        bed_meta = plate.find("metadata[@key='curr_bed_type']")
        if bed_meta is not None:
            bed_type = _concrete_bed_type(bed_meta.get("value"))

    used_filament_ids: set[int] = set()
    for filament in plate.findall("filament"):
        try:
            if float(filament.get("used_g", "0")) <= 0:
                continue
            filament_id = int(filament.get("id", "0"))
        except (TypeError, ValueError):
            continue
        if filament_id > 0:
            used_filament_ids.add(filament_id)
    # Known used slots always scope the array. In a multi-plate project,
    # an empty set intentionally refuses unscoped arrays.
    filament_scope = used_filament_ids if used_filament_ids or len(plates) > 1 else None
    return bed_type, filament_scope, False


def extract_bed_temperature_from_3mf(file_path: Path, plate_id: int | None = None) -> int | None:
    """Extract a selected plate's bed target, refusing ambiguous values."""
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            if "Metadata/project_settings.config" not in zf.namelist():
                return None
            bed_type, filament_ids, ambiguous = _bed_context_for_plate(zf, plate_id)
            if ambiguous:
                return None
            data = read_json_member(zf, "Metadata/project_settings.config")
            bed_type = bed_type or _concrete_bed_type(data.get("curr_bed_type"))
            if plate_id is not None and bed_type is None:
                return None
            return bed_temperature_from_config(data, bed_type, filament_ids)
    except Exception:
        return None


def extract_layer_height_from_3mf(file_path: Path, plate_id: int | None = None) -> float | None:
    """Read layer height from the selected plate's embedded G-code header."""
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            validate_zip_archive(zf)
            member = _layer_gcode_member(zf.namelist(), plate_id)
            if member is None:
                return None
            with zf.open(member) as gcode:
                header = gcode.read(64 * 1024).decode("utf-8", errors="ignore")
            match = re.search(r"^;\s*layer_height\s*=\s*([\d.]+)", header, re.IGNORECASE | re.MULTILINE)
            return float(match.group(1)) if match else None
    except Exception:
        return None


# Header values exposed as `{placeholder}` substitutions inside snippets.
# Aliases let users write Prusa-style names (`{max_layer_z}`) that map onto
# Bambu/Orca header keys (`max_z_height`).
_HEADER_PLACEHOLDER_ALIASES = {
    "max_layer_z": "max_z_height",
    "max_print_height": "max_z_height",
    "total_layers": "total_layer_number",
}

_HEADER_KEY_RE = re.compile(r"^;\s*([^:]+?)\s*:\s*(.+?)\s*$")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_START_GCODE_END_MARKER = "; MACHINE_START_GCODE_END"
_EXECUTABLE_BLOCK_END_MARKER = "; EXECUTABLE_BLOCK_END"


def _parse_3mf_gcode_header(content: str) -> dict[str, str]:
    """Parse the `; HEADER_BLOCK_START..END` block into a normalised dict.

    Keys are lowercased, ` [units]` suffixes stripped, and spaces converted
    to underscores so callers can look up `total_layer_number` regardless of
    whether the source line is `; total layer number: 80` or
    `; total filament length [mm] : 12155.34`.
    """
    header: dict[str, str] = {}
    in_header = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if line == "; HEADER_BLOCK_START":
            in_header = True
            continue
        if line == "; HEADER_BLOCK_END":
            break
        if not in_header:
            continue
        m = _HEADER_KEY_RE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        key = re.sub(r"\s*\[[^\]]*\]\s*$", "", key)
        key = key.strip().lower().replace(" ", "_")
        header[key] = value
    return header


def _substitute_placeholders(snippet: str, header: dict[str, str]) -> str:
    """Replace `{var}` placeholders with header values, leaving unknowns intact."""

    def repl(m: re.Match) -> str:
        name = m.group(1)
        value = header.get(name)
        if value is None:
            alias = _HEADER_PLACEHOLDER_ALIASES.get(name)
            if alias is not None:
                value = header.get(alias)
        if value is None:
            logger.warning(
                "G-code injection: placeholder {%s} not found in 3MF header; leaving as-is",
                name,
            )
            return m.group(0)
        return value

    return _PLACEHOLDER_RE.sub(repl, snippet)


def _inject_start_at_marker(content: str, snippet: str) -> str:
    """Insert snippet immediately before `; MACHINE_START_GCODE_END`.

    The marker sits at the bottom of the printer's startup block — bed heat,
    homing, and nozzle prime are already done, so injected snippets land in
    the same place a slicer-side custom-start-gcode would. Falls back to
    prepending if the marker isn't present (older files / non-Bambu slicers).
    """
    marker_idx = content.find(_START_GCODE_END_MARKER)
    if marker_idx == -1:
        logger.warning(
            "G-code injection: '%s' not found, prepending start snippet to whole file",
            _START_GCODE_END_MARKER,
        )
        return snippet.rstrip("\n") + "\n" + content
    line_start = content.rfind("\n", 0, marker_idx)
    line_start = 0 if line_start == -1 else line_start + 1
    return content[:line_start] + snippet.rstrip("\n") + "\n" + content[line_start:]


def _inject_end_before_marker(content: str, snippet: str) -> str:
    """Insert snippet immediately before `; EXECUTABLE_BLOCK_END`.

    The end snippet must run *inside* the executable block. Bambu firmware
    (verified on a P1S) does not execute G-code that sits after
    `; EXECUTABLE_BLOCK_END`, so appending to the file end silently drops the
    snippet — auto-eject / plate-clear moves never fire. Inserting before the
    marker places the snippet after the printer's own machine-end sequence but
    still within the executed block. Falls back to appending at the file end if
    the marker isn't present.
    """
    marker_idx = content.find(_EXECUTABLE_BLOCK_END_MARKER)
    if marker_idx == -1:
        logger.warning(
            "G-code injection: '%s' not found, appending end snippet to file end",
            _EXECUTABLE_BLOCK_END_MARKER,
        )
        return content.rstrip("\n") + "\n" + snippet.rstrip("\n") + "\n"
    line_start = content.rfind("\n", 0, marker_idx)
    line_start = 0 if line_start == -1 else line_start + 1
    return content[:line_start] + snippet.rstrip("\n") + "\n" + content[line_start:]


def inject_gcode_into_3mf(
    source_path: Path,
    plate_id: int,
    start_gcode: str | None,
    end_gcode: str | None,
):
    """Create a temp copy of a 3MF with G-code injected at start/end.

    Snippets support `{placeholder}` substitution against values parsed from
    the 3MF G-code header block (e.g. `{max_layer_z}` → `16.00`). Start
    snippets are anchored to the `; MACHINE_START_GCODE_END` marker so they
    run after the printer's own startup (#422). End snippets are inserted just
    before `; EXECUTABLE_BLOCK_END` so they run inside the executable block —
    Bambu firmware (P1S) ignores g-code placed after that marker.

    The plate's `.gcode.md5` sidecar is recomputed so firmware that validates
    it against the gcode (e.g. P1S) still accepts the modified file.

    Args:
        source_path: Path to the original 3MF file.
        plate_id: Plate number (1-indexed) to inject into.
        start_gcode: G-code to insert after printer startup, or None.
        end_gcode: G-code to append, or None.

    Returns:
        Path to temp file with injected G-code, or None if injection failed.
        Caller is responsible for cleaning up the temp file.
    """
    if not start_gcode and not end_gcode:
        return None
    if (start_gcode and len(start_gcode) > MAX_GCODE_SNIPPET_CHARS) or (
        end_gcode and len(end_gcode) > MAX_GCODE_SNIPPET_CHARS
    ):
        return None

    try:
        # Find the target gcode file inside the 3MF
        with zipfile.ZipFile(source_path, "r") as zf:
            validate_zip_archive(zf)
            all_gcode = [f for f in zf.namelist() if f.endswith(".gcode")]
            if not all_gcode:
                return None

            # Try plate-specific gcode file first
            target_gcode = None
            plate_pattern = f"plate_{plate_id}.gcode"
            for f in all_gcode:
                if f.endswith(plate_pattern):
                    target_gcode = f
                    break

            # Fall back to first gcode file
            if target_gcode is None:
                target_gcode = all_gcode[0]

            # Read and modify gcode content
            gcode_content = read_text_member(zf, target_gcode, max_bytes=MAX_GCODE_BYTES, errors="ignore")
            header = _parse_3mf_gcode_header(gcode_content)

            if start_gcode:
                resolved = _substitute_placeholders(start_gcode, header)
                # Log the post-substitution snippet so the actually-injected G-code
                # (placeholders like {max_layer_z} already resolved) is visible at DEBUG.
                logger.debug("G-code injection [%s]: resolved START snippet:\n%s", target_gcode, resolved)
                gcode_content = _inject_start_at_marker(gcode_content, resolved)
            if end_gcode:
                resolved = _substitute_placeholders(end_gcode, header)
                logger.debug("G-code injection [%s]: resolved END snippet:\n%s", target_gcode, resolved)
                gcode_content = _inject_end_before_marker(gcode_content, resolved)

            # The printer validates the plate gcode against an embedded
            # `<plate>.gcode.md5` sidecar (uppercase hex, no trailing newline).
            # Rewriting the gcode without refreshing this hash makes firmware
            # reject the file at load (P1S: HMS 0500-4003 "unable to parse"),
            # so recompute it from the exact bytes we're about to write.
            gcode_bytes = gcode_content.encode("utf-8")
            if len(gcode_bytes) > MAX_GCODE_OUTPUT_BYTES:
                raise ArchiveBudgetError("modified G-code exceeds the output budget")
            md5_name = target_gcode + ".md5"
            # Not a security hash — this reproduces Bambu's `.gcode.md5` sidecar
            # format, so flag it as non-security for the linters (ruff S324 / bandit B324).
            md5_value = hashlib.md5(gcode_bytes, usedforsecurity=False).hexdigest().upper().encode("ascii")

            infos = zf.infolist()
            target_info = zf.getinfo(target_gcode)
            projected_output_bytes = (
                sum(info.compress_size for info in infos)
                + max(0, len(gcode_bytes) - target_info.file_size)
                + ((len(infos) + 1) * 1024)
            )
            if projected_output_bytes > MAX_UPLOAD_BYTES:
                raise ArchiveBudgetError("modified 3MF exceeds the preflight output estimate")

            temp_dir = Path(tempfile.gettempdir())
            temp_capacity = shutil.disk_usage(temp_dir).free
            required_capacity = projected_output_bytes + MIN_TEMP_FREE_RESERVE_BYTES
            if temp_capacity < required_capacity:
                raise ArchiveBudgetError("insufficient temporary storage capacity for 3MF rewrite")

            # Write modified 3MF to temp file. The adapter enforces the cap
            # while ZipFile writes, so highly incompressible output cannot fill
            # temporary storage before the post-write size check runs.
            with tempfile.NamedTemporaryFile(delete=False, suffix=".3mf") as tmp:
                tmp_path = Path(tmp.name)

            with tmp_path.open("w+b") as raw_output:
                output_budget = ArchiveOutputBudgetWriter(raw_output, MAX_UPLOAD_BYTES)
                with zipfile.ZipFile(output_budget, "w", zipfile.ZIP_DEFLATED) as zf_write:
                    for item in zf.namelist():
                        info = zf.getinfo(item)
                        if item == target_gcode:
                            zf_write.writestr(info, gcode_bytes)
                        elif item == md5_name:
                            zf_write.writestr(info, md5_value)
                        else:
                            zf_write.writestr(info, read_zip_member(zf, info))

            if tmp_path.stat().st_size > MAX_UPLOAD_BYTES:
                raise ValueError(f"modified 3MF exceeds {MAX_UPLOAD_BYTES} byte limit")

        return tmp_path

    except Exception:
        # Clean up temp file on error
        if "tmp_path" in locals() and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        return None


def extract_project_filaments_from_3mf(zf: zipfile.ZipFile) -> list[dict]:
    """Project-wide AMS slot config from ``Metadata/project_settings.config``.

    Returns one dict per configured AMS slot in slot order (1-indexed), with
    ``type`` and ``color`` populated from the project's ``filament_type`` and
    ``filament_colour`` arrays. ``used_grams`` / ``used_meters`` are 0 because
    project_settings carries the configuration, not per-print usage — the
    fields exist for shape compatibility with the slice_info-derived list.

    The SliceModal needs this on **unsliced** project files: slice_info.config
    is empty until Bambu Studio has actually sliced the project, but the user
    can still pick filament profiles for a slice we're about to perform.
    """
    if "Metadata/project_settings.config" not in zf.namelist():
        return []
    try:
        proj = read_json_member(zf, "Metadata/project_settings.config")
    except (ValueError, OSError):
        return []
    if not isinstance(proj, dict):
        return []
    types_arr = proj.get("filament_type") or []
    colors_arr = proj.get("filament_colour") or []
    slot_count = min(
        MAX_FILAMENT_SLOTS,
        max(
            len(types_arr) if isinstance(types_arr, list) else 0, len(colors_arr) if isinstance(colors_arr, list) else 0
        ),
    )
    out: list[dict] = []
    for i in range(slot_count):
        out.append(
            {
                "slot_id": i + 1,
                "type": types_arr[i] if i < len(types_arr) and isinstance(types_arr[i], str) else "",
                "color": colors_arr[i] if i < len(colors_arr) and isinstance(colors_arr[i], str) else "",
                "used_grams": 0,
                "used_meters": 0,
            }
        )
    return out


_SUPPORTS_DISABLED_VALUES = (False, 0, "0", "false", "False", "", None)


def supports_enabled_in_config(config: dict[str, object]) -> bool:
    """Return whether embedded project settings explicitly enable supports."""
    return config.get("enable_support") not in _SUPPORTS_DISABLED_VALUES


def extract_support_filament_slots_from_config(config: dict[str, object]) -> set[int]:
    """Return dedicated support slots from an effective process configuration."""
    if not supports_enabled_in_config(config):
        return set()
    slots: set[int] = set()
    for key in ("support_filament", "support_interface_filament"):
        raw = config.get(key)
        if raw is None:
            continue
        try:
            slot = int(raw)
        except (ValueError, TypeError):
            continue
        if slot > 0:
            slots.add(slot)
    return slots


def extract_support_filament_slots_from_3mf(zf: zipfile.ZipFile) -> set[int]:
    """Slots referenced by the process settings for support material.

    Supports aren't attached to object geometry — they're generated by
    the slicer's process pass — so :func:`extract_plate_extruder_set_from_3mf`,
    which walks per-object extruder metadata + paint_color triangles,
    doesn't see them. Callers that need the complete set of slots a
    plate print will exercise (e.g. the SliceModal's filament-
    substitution logic) must union this in — otherwise a support-only
    slot (typical PLA-model + PVA-support setup) looks "unused" and its
    user-picked profile gets silently overwritten with slot 1's,
    producing a single-material print (#1881).

    Returns the empty set when supports are disabled, ``support_filament``
    / ``support_interface_filament`` are 0 (== "same as model"), the
    project has no embedded settings, or the file isn't a valid 3MF.
    """
    if "Metadata/project_settings.config" not in zf.namelist():
        return set()
    try:
        cfg = read_json_member(zf, "Metadata/project_settings.config")
    except (ValueError, UnicodeDecodeError, OSError):
        return set()
    if not isinstance(cfg, dict):
        return set()
    # BambuStudio serialises bool config options as string "1"/"0" in
    # project_settings.config, but forks / older versions occasionally
    # write real booleans or ints — accept anything that isn't
    # unambiguously falsy.
    return extract_support_filament_slots_from_config(cfg)


_PAINT_COLOR_ATTR_RE = re.compile(rb'paint_color="([0-9A-Fa-f]+)"')

_HEX_PAINT_NIBBLE = bytes.maketrans(b"0123456789ABCDEFabcdef", bytes(range(16)) + bytes(range(10, 16)))


def _painted_states(paint: bytes) -> set[int]:
    """Decode TriangleSelector's reversed hexadecimal tree for one triangle.

    The low two bits give the number of split sides. A split has one more
    child than split sides. A leaf stores its filament in the high bits.
    State 3 and above use another digit, with a second extension at 18.
    State 0 uses the object or part's existing filament.
    """
    nibbles = (_HEX_PAINT_NIBBLE[char] for char in reversed(paint))
    states: set[int] = set()
    pending = 1
    try:
        while pending:
            code = next(nibbles)
            split_sides = code & 0b11
            if split_sides:
                pending += split_sides
                continue
            pending -= 1
            state = code >> 2
            if state == 3:
                extension = next(nibbles)
                state = 18 + next(nibbles) if extension == 15 else 3 + extension
            if state:
                states.add(state)
    except StopIteration:
        # Keep the states decoded before a truncated attribute.
        pass
    return states


def _plate_model_sources(zf: zipfile.ZipFile, object_ids: set[str]) -> tuple[set[str], set[int]]:
    """Collect component paths and inline paint without building the mesh tree."""
    paths: set[str] = set()
    painted_slots: set[int] = set()
    parents: list[XmlElement] = []
    selected_objects: list[bool] = []
    reference_count = 0
    short_paints: set[bytes] = set()
    paint_pattern = re.compile(r"[0-9A-Fa-f]+")
    validate_zip_archive(zf)
    with zf.open("3D/3dmodel.model") as model:
        for event, element in ET.iterparse(model, events=("start", "end"), forbid_dtd=True):
            tag = element.tag.rsplit("}", 1)[-1]
            if event == "start":
                if len(parents) >= DEFAULT_ARCHIVE_BUDGET.max_xml_depth:
                    raise ArchiveBudgetError("3MF model XML exceeds maximum nesting depth")
                parents.append(element)
                if tag == "object":
                    selected_objects.append(element.get("id", "") in object_ids)
                continue

            if selected_objects and selected_objects[-1]:
                if tag == "component":
                    for name, path in element.attrib.items():
                        if name.rsplit("}", 1)[-1] == "path" and path:
                            reference_count += 1
                            if reference_count > MAX_ARCHIVE_REFERENCES:
                                raise ArchiveBudgetError("3MF model has too many component references")
                            paths.add(path.lstrip("/"))
                elif tag == "triangle":
                    for name, paint in element.attrib.items():
                        if name.rsplit("}", 1)[-1] != "paint_color" or not paint_pattern.fullmatch(paint):
                            continue
                        encoded = paint.encode("ascii")
                        if encoded not in short_paints:
                            painted_slots.update(_painted_states(encoded))
                            if len(encoded) <= 3:
                                short_paints.add(encoded)
            if tag == "object":
                selected_objects.pop()
            parents.pop()
            if parents:
                parents[-1].remove(element)
            element.clear()
    return paths, painted_slots


def extract_source_filament_slots(zf: zipfile.ZipFile, plate_id: int) -> set[int]:
    """Find the slots a slice keeps, including the source's support material."""
    geometry = extract_plate_extruder_set_from_3mf(zf, plate_id)
    return geometry | extract_support_filament_slots_from_3mf(zf) if geometry else set()


def extract_plate_extruder_set_from_3mf(zf: zipfile.ZipFile, plate_id: int) -> set[int]:
    """Return 1-indexed filament slots used by the selected plate.

    Include object and part assignments from model_settings.config, inline
    TriangleSelector paint, and paint from referenced component model files.
    """
    members = set(zf.namelist())
    if "Metadata/model_settings.config" not in members:
        return set()
    try:
        root = read_xml_member(zf, "Metadata/model_settings.config")
    except (ET.ParseError, OSError):
        return set()

    object_ids: set[str] = set()
    for plate in root.findall(".//plate"):
        marker = plate.find("metadata[@key='plater_id']")
        try:
            if marker is None or int(marker.get("value", "")) != plate_id:
                continue
        except ValueError:
            continue
        object_ids = {
            value
            for instance in plate.findall("model_instance")[:MAX_ARCHIVE_REFERENCES]
            for entry in instance.findall("metadata[@key='object_id']")
            if (value := entry.get("value"))
        }
        break
    if not object_ids:
        return set()

    used: set[int] = set()
    for obj in root.findall(".//object"):
        if obj.get("id", "") not in object_ids:
            continue
        for part in [obj, *obj.findall(".//part")]:
            metadata = part.find("metadata[@key='extruder']")
            if metadata is None:
                continue
            try:
                slot = int(metadata.get("value", "0"))
            except ValueError:
                continue
            if slot > 0:
                used.add(slot)

    if "3D/3dmodel.model" not in members:
        return used
    try:
        component_paths, inline_paints = _plate_model_sources(zf, object_ids)
    except (ET.ParseError, OSError):
        return used
    used.update(inline_paints)

    # Cache short paint codes shared by triangles and read each component once.
    short_paints: set[bytes] = set()
    for path in component_paths & members:
        try:
            data = read_zip_member(zf, path)
        except OSError:
            continue
        for match in _PAINT_COLOR_ATTR_RE.finditer(data):
            paint = match[1]
            if paint in short_paints:
                continue
            if len(paint) <= 3:
                short_paints.add(paint)
            used.update(_painted_states(paint))
    return used
