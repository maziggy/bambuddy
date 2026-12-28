"""3MF file parsing utilities for filament tracking.

This module provides functions to parse Bambu Lab 3MF files and extract
per-layer filament usage data from the embedded G-code. This enables
accurate partial usage reporting for multi-material prints.
"""

import hashlib
import io
import json
import logging
import math
import re
import zipfile
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import NamedTuple

# Parsing goes through defusedxml; the element type it hands back is the stdlib
# one, and defusedxml does not re-export it, so annotations name it directly.
from xml.etree.ElementTree import Element as XmlElement

import defusedxml.ElementTree as ET

logger = logging.getLogger(__name__)

# Default filament properties
DEFAULT_FILAMENT_DIAMETER = 1.75  # mm
DEFAULT_FILAMENT_DENSITY = 1.24  # g/cm³ (PLA)

# Flags newer Bambu Studio writes on each plate filament in slice_info. Any one
# "true" means the G-code switches to that filament, however little it prints.
_SLICER_USED_FLAGS = ("directly_used", "used_for_object", "used_for_support")


def slice_filament_is_used(filament_elem: XmlElement, used_grams: float) -> bool:
    """Does the printed plate feed this slice_info ``<filament>``?

    Weighed above 0 g, or marked used by the slicer: a support filament can
    print so little that ``used_g`` rounds to 0.00 while the G-code still
    switches to it, and an AMS mapping without it fails on the printer with
    "Failed to get AMS mapping table" (#3939). A 0 g filament the slicer does
    not mark is one the plate does not use.
    """
    if used_grams > 0:
        return True
    return any((filament_elem.get(flag) or "").strip().lower() == "true" for flag in _SLICER_USED_FLAGS)


def fed_slots(filament_usage: list[dict] | None) -> list[dict]:
    """The ``filament_usage`` entries the print feeds, in order.

    Those the slicer weighs above 0 g, and those it lists at 0.00 g while
    marking them used (``slicer_used``, #3939): a support filament the G-code
    switches to for a few millimetres is a filament of the print, so a plate
    with one weighed filament and such a support filament is not a
    single-filament print. Empty when nothing is weighed: a slice with no
    weights at all says nothing about which filaments it feeds.
    """
    usage = [u for u in filament_usage or [] if isinstance(u, dict)]
    if not any((u.get("used_g") or 0) > 0 for u in usage):
        return []
    return [u for u in usage if (u.get("used_g") or 0) > 0 or u.get("slicer_used")]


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

    The commands it reads are listed on ``_read_extrusion``. Only real moves
    count here: a flush the firmware runs itself (``FilamentFeed.virtual``)
    feeds nothing this G-code commands, and per-layer usage has always been
    what the moves feed.
    """
    layer_filaments: dict[int, dict[int, float]] = {}
    current_layer = 0
    cumulative_extrusion: dict[int, float] = {}  # filament_id -> total mm

    for event in _read_extrusion(gcode_content.splitlines()):
        if isinstance(event, int):
            # Layer change: save the state the previous layer ended with.
            if cumulative_extrusion:
                layer_filaments[current_layer] = _snapshot(cumulative_extrusion)
            current_layer = event
        elif event.filament is not None and not event.virtual:
            current = cumulative_extrusion.get(event.filament, 0)
            cumulative_extrusion[event.filament] = current + event.mm

    # Save final layer state
    if cumulative_extrusion:
        layer_filaments[current_layer] = _snapshot(cumulative_extrusion)

    return layer_filaments


# Where a length of filament goes (#3781), in the order they are shown.
# ``model`` is what ends up in the part; the others are what does not.
FILAMENT_PARTS: tuple[str, ...] = ("model", "support", "prime_tower", "purges", "brim_skirt", "prime_line")
WASTE_PARTS = FILAMENT_PARTS[1:]

# ``; FEATURE:`` names that are not the part. Bambu Studio and OrcaSlicer name
# them alike; "wipe tower" is the name slicers of the PrusaSlicer family use.
# A raft is support material under the part.
_FEATURE_PARTS = {
    "support": "support",
    "support interface": "support",
    "support transition": "support",
    "raft": "support",
    "brim": "brim_skirt",
    "skirt": "brim_skirt",
    "prime tower": "prime_tower",
    "wipe tower": "prime_tower",
    "custom": "prime_line",
}

# A float after E, in a move or in the commented-out moves of a virtual flush.
_E_WORD = re.compile(r"(?:^|\s)E(-?\d*\.?\d+)", re.IGNORECASE)


class FilamentFeed(NamedTuple):
    """One E move of a G-code file, as ``_read_extrusion`` reads it.

    ``filament`` is the 0-based slot loaded (None when none is), ``mm`` the
    net length fed, negative for a retraction. ``part`` is where the length
    goes (one of ``FILAMENT_PARTS``). ``reload`` marks a move between
    ``M628 S1`` and ``M629``: after the filament cut, the length the cutter
    pulled back (``M620.11``, which is no move) is fed again, so it nets to
    nothing. ``virtual`` marks a flush the firmware runs on its own
    (``M620.10 ... L<mm>`` on the H2D and H2C), which the G-code records only
    as commented-out ``;VG1 E..`` lines between ``; VFLUSH_START`` and
    ``; VFLUSH_END``.
    """

    filament: int | None
    mm: float
    part: str
    reload: bool = False
    virtual: bool = False


def _read_extrusion(lines: Iterable[str]) -> Iterator[int | FilamentFeed]:
    """Walk G-code once: yield the layer number at each layer change, and a
    ``FilamentFeed`` for each E move.

    G-code commands read:
        - M73 L<layer>: Layer change marker
        - M620 S<filament>: Filament/tool change (S255 = unload)
        - M628 S1 ... M629: the reload after the filament cut
        - M82/M83: Absolute or relative E coordinates (default: relative)
        - G92 E<position>: Set the E coordinate without feeding filament
        - G0/G1/G2/G3 E<amount>: Net length fed, including retractions

    Comments read, as Bambu Studio and OrcaSlicer write them:
        - ``; FEATURE: <name>``: what the moves after it print
        - ``; FLUSH_START`` / ``; FLUSH_END``: a purge on a filament change
        - ``; NOZZLE_CHANGE_START`` / ``; NOZZLE_CHANGE_END``: the purge a
          dual-nozzle printer prints on the prime tower before it changes
          nozzles
        - ``;VG1 E<amount>`` between ``; VFLUSH_START`` and ``; VFLUSH_END``:
          a purge the firmware runs itself (``FilamentFeed.virtual``)
    """
    active_filament: int | None = None
    relative_e = True
    e_position = 0.0
    feature: str | None = None  # None: before the first ``; FEATURE:``
    purging = False  # between FLUSH_START and FLUSH_END
    nozzle_change = False  # between NOZZLE_CHANGE_START and NOZZLE_CHANGE_END
    virtual_flush = False  # between VFLUSH_START and VFLUSH_END
    reload = False  # between M628 S1 and M629

    def part() -> str:
        if purging or nozzle_change:
            return "purges"
        if feature is None:
            return "prime_line"
        return _FEATURE_PARTS.get(feature, "model")

    current_part = part()  # kept up to date when a marker changes it

    for line in lines:
        line = line.strip()
        if not line:
            continue

        if line.startswith(";"):
            if line.startswith("; FEATURE:"):
                feature = line[len("; FEATURE:") :].strip().lower()
            elif line.startswith("; FLUSH_START"):
                purging = True
            elif line.startswith("; FLUSH_END"):
                purging = False
            elif line.startswith("; NOZZLE_CHANGE_START"):
                nozzle_change = True
            elif line.startswith("; NOZZLE_CHANGE_END"):
                nozzle_change = False
            elif line.startswith("; VFLUSH_START"):
                virtual_flush = True
            elif line.startswith("; VFLUSH_END"):
                virtual_flush = False
            elif virtual_flush and line.startswith(";VG1 "):
                match = _E_WORD.search(line[len(";VG1") :])
                if match:
                    yield FilamentFeed(active_filament, float(match.group(1)), "purges", virtual=True)
                continue
            else:
                continue
            current_part = part()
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
            for part_word in parts[1:]:
                if part_word.upper().startswith("L"):
                    try:
                        yield int(part_word[1:])
                    except ValueError:
                        pass  # Skip G-code lines with unparseable layer numbers

        # Filament change: M620 S<filament>
        # Bambu uses M620 for AMS filament switching
        # S255 means full unload (no active filament)
        elif cmd == "M620":
            for part_word in parts[1:]:
                if part_word.upper().startswith("S"):
                    filament_str = part_word[1:]
                    if filament_str == "255":
                        # Full unload - no active filament
                        active_filament = None
                    else:
                        # Extract digits (e.g., "0A" -> 0, "1" -> 1)
                        match = re.match(r"(\d+)", filament_str)
                        if match:
                            active_filament = int(match.group(1))

        elif cmd == "M628":
            reload = any(word.upper() == "S1" for word in parts[1:])
        elif cmd == "M629":
            reload = False
        elif cmd in ("M82", "M83"):
            relative_e = cmd == "M83"
        elif cmd in ("G0", "G1", "G2", "G3", "G92"):
            for part_word in parts[1:]:
                if not part_word.upper().startswith("E"):
                    continue
                try:
                    e = float(part_word[1:])
                except ValueError:
                    continue
                if cmd == "G92":
                    e_position = e
                    continue

                # The E coordinate advances even when no spool is selected.
                delta = e if relative_e else e - e_position
                e_position = e_position + e if relative_e else e
                yield FilamentFeed(active_filament, delta, current_part, reload=reload)


def _snapshot(cumulative_extrusion: dict[int, float]) -> dict[int, float]:
    """Copy the running totals for one layer, never below zero.

    A filament retracted before it has extruded anything would otherwise read
    as negative usage at that layer.
    """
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


# ``; filament_density: 1.24,1.26`` in the header block, or ``= ...`` in the
# settings block at the end. Values separated by commas (OrcaSlicer adds a space).
_FILAMENT_PROPERTY = re.compile(r";\s*(filament_density|filament_diameter)\s*[:=]\s*(.+)")


def parse_gcode_filament_breakdown(lines: Iterable[str]) -> dict | None:
    """Where the filament of a sliced G-code goes (#3781), in grams.

    Splits every length fed into ``FILAMENT_PARTS``, per filament slot, with
    the file's own ``filament_diameter`` and ``filament_density``:

    - ``purges``: what a filament or nozzle change pushes out, including a
      flush the firmware runs itself (see ``_read_extrusion``)
    - ``prime_tower``: ``; FEATURE: Prime tower``
    - ``support``: ``; FEATURE: Support`` and its interface and transition,
      and a raft
    - ``brim_skirt``: ``; FEATURE: Brim`` and ``; FEATURE: Skirt``
    - ``prime_line``: before the first ``; FEATURE:``, and ``; FEATURE: Custom``
    - ``model``: every other feature: walls, infill, surfaces, bridges...

    The reload after a filament cut is left out: it feeds back what the cut
    pulled, so it nets to nothing.

    Returns ``{"parts": {part: g}, "filaments": {"<slot>": {part: g}}}``
    with 1-based slots, or None when the G-code feeds no filament (no G-code,
    or not a print). As sliced: what a print stopped part way used is not
    known from it.
    """
    properties: dict[str, list[float]] = {}
    lengths: dict[int, dict[str, float]] = {}

    def read_properties(source: Iterable[str]) -> Iterator[str]:
        for line in source:
            if "filament_d" in line and len(properties) < 2:
                match = _FILAMENT_PROPERTY.match(line.strip())
                if match and match.group(1) not in properties:
                    values = []
                    for value in re.split(r"[,;]", match.group(2)):
                        try:
                            values.append(float(value))
                        except ValueError:
                            continue
                    if values:
                        properties[match.group(1)] = values
            yield line

    for event in _read_extrusion(read_properties(lines)):
        if isinstance(event, int) or event.filament is None or event.reload:
            continue
        slot = lengths.setdefault(event.filament, dict.fromkeys(FILAMENT_PARTS, 0.0))
        slot[event.part] += event.mm

    if not any(mm > 0 for slot in lengths.values() for mm in slot.values()):
        return None

    def property_of(name: str, filament: int, default: float) -> float:
        values = properties.get(name) or [default]
        value = values[filament] if filament < len(values) else values[0]
        return value if value > 0 else default

    filaments: dict[str, dict[str, float]] = {}
    totals: dict[str, float] = dict.fromkeys(FILAMENT_PARTS, 0.0)
    for filament, parts in sorted(lengths.items()):
        diameter = property_of("filament_diameter", filament, DEFAULT_FILAMENT_DIAMETER)
        density = property_of("filament_density", filament, DEFAULT_FILAMENT_DENSITY)
        # A part can end on a retraction it never fed (the end G-code's), so
        # nothing reads below zero.
        grams = {part: max(mm_to_grams(mm, diameter, density), 0.0) for part, mm in parts.items()}
        filaments[str(filament + 1)] = {part: round(g, 2) for part, g in grams.items()}
        for part, g in grams.items():
            totals[part] += g
    return {"parts": {part: round(g, 2) for part, g in totals.items()}, "filaments": filaments}


# The key of a file's only G-code when it names no plate: a plain ``.gcode``
# file, or a 3MF of a slicer without the ``plate_<n>`` naming.
UNNUMBERED_PLATE = ""


def extract_filament_breakdowns(file_path: Path) -> dict[str, dict]:
    """``parse_gcode_filament_breakdown`` for each plate of a sliced 3MF, by
    plate number like ``extract_plate_estimates_from_3mf``:
    ``{"2": {"parts": {...}, "filaments": {...}}}``. A plain ``.gcode`` file
    has one, under ``UNNUMBERED_PLATE``. A plate that feeds no filament is
    ``{}``, so the file still counts as one of several plates. Empty when no
    plate has a breakdown (not sliced).

    The G-code is streamed from the file rather than read into memory: a large
    print's runs to hundreds of MB.
    """
    if file_path.suffix.lower() == ".gcode":
        with file_path.open(encoding="utf-8", errors="ignore") as handle:
            breakdown = parse_gcode_filament_breakdown(handle)
        return {UNNUMBERED_PLATE: breakdown} if breakdown else {}
    breakdowns: dict[str, dict] = {}
    with zipfile.ZipFile(file_path, "r") as zf:
        names = zf.namelist()
        plates: dict[str, str] = {}
        for name in names:
            if name.endswith(".gcode") and (number := _plate_number_of(name)) is not None:
                plates.setdefault(str(number), name)
        if not plates and (only := default_plate_gcode_name(names)) is not None:
            plates[UNNUMBERED_PLATE] = only
        for plate, name in plates.items():
            with zf.open(name) as raw:
                lines = io.TextIOWrapper(raw, encoding="utf-8", errors="ignore")
                breakdowns[plate] = parse_gcode_filament_breakdown(lines) or {}
    return breakdowns if any(breakdowns.values()) else {}


def extract_layer_filament_usage_from_3mf(
    file_path: Path, plate_id: int | None = None
) -> dict[int, dict[int, float]] | None:
    """Extract per-layer filament usage from a 3MF file's embedded G-code.

    Args:
        file_path: Path to the 3MF file
        plate_id: Plate to read. Required for multi-plate files — zip member
            order is whatever the slicer wrote, and Bambu Studio stores
            ``plate_2.gcode`` ahead of ``plate_1.gcode``, so the old
            "first member" behaviour read a different plate's layers than
            the one that printed. Returns None rather than silently falling
            back to another plate when the requested plate isn't in the
            file; callers degrade to linear scaling, which is bounded.

    Returns:
        Dictionary mapping layers to filament usage, or None if parsing fails.
        Format: {layer: {filament_id: cumulative_mm}, ...}
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            gcode_path = _printed_plate_gcode_name(zf.namelist(), plate_id)
            if gcode_path is None:
                return None

            gcode_content = zf.read(gcode_path).decode("utf-8", errors="ignore")

            return parse_gcode_layer_filament_usage(gcode_content)
    except Exception:
        return None


def _printed_plate_gcode_name(names: list[str], plate_id: int | None) -> str | None:
    """The G-code member of the plate that printed, or None.

    Exactly ``plate_id`` when it is in the file. With no plate asked for, or a
    file whose single G-code member doesn't follow the plate_N naming
    convention (non-Bambu slicers), the lone or lowest member: unambiguous
    either way. Never another plate of a multi-plate file.
    """
    gcode_path = select_plate_gcode_name(names, plate_id)
    if gcode_path is None:
        gcode_files = [f for f in names if f.endswith(".gcode")]
        if plate_id is None or len(gcode_files) == 1:
            gcode_path = default_plate_gcode_name(names)
    return gcode_path


@dataclass(frozen=True)
class PausePoint:
    """A pause the slicer put into the print (#2984).

    ``layer`` is the layer the printer reports while it waits: Bambu Studio and
    OrcaSlicer write the pause after the layer-change G-code (``M73 L<n>``),
    at the start of that layer. ``remaining_minutes`` is the slicer's time left
    at that point, from the last ``M73 P<pct> R<min>`` before it, or None when
    the G-code carries no such line.
    """

    layer: int
    remaining_minutes: int | None


def parse_gcode_pause_points(gcode_content: str) -> list[PausePoint]:
    """The pauses in a plate's G-code, in print order.

    A pause is ``M400 U1``: the pause G-code of every Bambu printer profile,
    written by both slicers after their ``; PAUSE_PRINTING`` tag, and by hand in
    a custom layer G-code. Bambu's start and end G-code never use it. One per
    layer: a second pause on a layer the printer already stopped at adds no
    new point to warn about.
    """
    return _pause_points(gcode_content.splitlines())


def _pause_points(lines: Iterable[str]) -> list[PausePoint]:
    pauses: list[PausePoint] = []
    layer = 0
    remaining: int | None = None
    for raw in lines:
        line = raw.lstrip()
        if not line.startswith(("M73", "M400", "m73", "m400")):
            continue
        parts = line.split(";", 1)[0].split()
        cmd = parts[0].upper() if parts else ""
        params = [p.upper() for p in parts[1:]]
        if cmd == "M73":
            for param in params:
                try:
                    if param.startswith("L"):
                        layer = int(param[1:])
                    elif param.startswith("R"):
                        remaining = int(param[1:])
                except ValueError:
                    pass  # A malformed value leaves the last good one
        elif cmd == "M400" and "U1" in params:
            if not pauses or pauses[-1].layer != layer:
                pauses.append(PausePoint(layer=layer, remaining_minutes=remaining))
    return pauses


def extract_pause_points_from_3mf(file_path: Path, plate_id: int | None = None) -> list[PausePoint]:
    """The pauses of the plate that is printing, or none when unreadable.

    Line by line: a plate's G-code can run to 100 MB, and only its M73 and
    M400 lines are wanted.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            gcode_path = _printed_plate_gcode_name(zf.namelist(), plate_id)
            if gcode_path is None:
                return []
            with zf.open(gcode_path) as member:
                return _pause_points(io.TextIOWrapper(member, encoding="utf-8", errors="ignore"))
    except Exception:
        logger.debug("Could not read pauses from %s", file_path, exc_info=True)
        return []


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
            # Try slice_info.config first for filament types
            if "Metadata/slice_info.config" in zf.namelist():
                content = zf.read("Metadata/slice_info.config").decode()
                root = ET.fromstring(content)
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
                content = zf.read("Metadata/project_settings.config").decode()
                try:
                    data = json.loads(content)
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
                except json.JSONDecodeError:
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
        data = json.loads(zf.read("Metadata/project_settings.config").decode())
    except (KeyError, ValueError, OSError):
        return result
    if not isinstance(data, dict):
        return result
    result["printer"] = _first_settings_id(data.get("printer_settings_id"))
    result["process"] = _first_settings_id(data.get("print_settings_id"))
    return result


# Ceiling on the dense per-slot form below. Deliberately larger than the 32
# entries a print command carries, so a legitimate file is never silently
# truncated at the limit -- it is either usable or rejected outright.
_MAX_DENSE_FILAMENT_SLOTS = 64


def extract_slot_extruders_from_3mf(file_path: Path, plate_id: int | None = None) -> list[int] | None:
    """Per-slot extruder assignment as a dense list, or None (#2800).

    Same data as :func:`extract_nozzle_mapping_from_3mf`, reshaped for the
    dispatcher: index 0 is filament slot 1, and a slot this file does not
    print is ``-1``. Nozzle-rack printers (H2C) need it to build the physical
    ``nozzle_mapping`` the firmware expects — without one they fall back to
    picking a nozzle themselves, which can level with one hotend and print
    with another, several millimetres off the bed.

    ``plate_id`` scopes the answer to the plate actually being dispatched. A
    multi-plate 3MF carries one filament list per plate and they need not
    agree, so without it a slot can take its extruder from a plate this print
    is not going to run.

    Takes a path rather than an open archive because the dispatcher is
    handling the file, not the zip, and a broken file there must not take the
    print down: an unreadable or non-3MF path returns None, and the caller
    dispatches exactly as it did before this existed.
    """
    try:
        with zipfile.ZipFile(file_path) as zf:
            by_slot = extract_nozzle_mapping_from_3mf(zf, plate_id=plate_id)
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Failed to read nozzle mapping from %s: %s", file_path, exc)
        return None

    if not by_slot:
        return None

    # The slot IDs are whatever the file says, so the dense form has to be
    # bounded before it is built: a corrupt or hostile 3MF declaring
    # `filament id="50000000"` would otherwise allocate a fifty-million-entry
    # list here, on the dispatch path. Nothing above 32 is usable anyway --
    # that is the length of the array the printer is sent.
    highest_slot = max(by_slot)
    if highest_slot < 1 or highest_slot > _MAX_DENSE_FILAMENT_SLOTS:
        logger.warning(
            "Ignoring nozzle mapping from %s: highest filament slot %s is out of range",
            file_path,
            highest_slot,
        )
        return None
    return [by_slot.get(slot, -1) for slot in range(1, highest_slot + 1)]


@dataclass(frozen=True)
class RackGroup:
    """One filament group on a nozzle-rack plate, and what hotend it needs.

    A group is the slicer's *logical* nozzle. On an H2C the rack carriage hosts
    six of them, so several groups share one extruder index -- which is exactly
    the case ``extract_nozzle_mapping_from_3mf`` refuses to answer, because the
    physical rack position per group is the operator's choice and is stated
    nowhere in the file.
    """

    group_id: int
    on_rack: bool
    nozzle_diameter: str
    volume_type: str
    # Only a hint, for preferring a rack position already loaded with this
    # colour. Excluded from equality on purpose: two filaments may share a
    # group and differ in colour without the group being contradictory, and
    # the agreement check below must not reject that file.
    filament_color: str = field(default="", compare=False)


@dataclass(frozen=True)
class RackPlan:
    """Everything a rack dispatch needs from the 3MF, short of the choice itself.

    ``slot_groups`` is dense: index 0 is filament slot 1, and a slot the plate
    does not print is ``-1``, matching :func:`extract_slot_extruders_from_3mf`.
    ``groups`` is keyed by group id.
    """

    slot_groups: list[int]
    groups: dict[int, RackGroup]

    @property
    def rack_group_ids(self) -> list[int]:
        """Groups needing a rack position, lowest first, for stable assignment."""
        return sorted(gid for gid, group in self.groups.items() if group.on_rack)

    def group_dicts(self) -> dict[int, dict]:
        """The groups as plain dicts, the form the resolver and the API take.

        Keeps one definition of the shape rather than two that can drift: the
        dispatcher resolves against it and the print dialog renders from it.
        """
        return {
            gid: {
                "on_rack": group.on_rack,
                "nozzle_diameter": group.nozzle_diameter,
                "volume_type": group.volume_type,
                "filament_color": group.filament_color,
            }
            for gid, group in self.groups.items()
        }


def extract_rack_plan_from_3mf(file_path: Path, plate_id: int | None = None) -> RackPlan | None:
    """What a nozzle-rack plate needs per group, or None (#1784).

    :func:`extract_nozzle_mapping_from_3mf` answers "which carriage" and
    withholds the whole mapping when a plate needs several hotends off one
    rack. This answers the question underneath it -- which groups exist, which
    of them are rack-bound, and what nozzle each one wants -- so the caller can
    pair it with a chosen rack position and build a mapping the other function
    cannot.

    Measured basis (maintainer's H2C, 2026-08-14): the same plate was sent
    twice with different rack picks and every member of the two 3MFs was
    identical bar float noise -- ``group_id`` values, the toolchange stream and
    the ``NOZZLE_CHANGE`` markers included. The pick lives only in the
    dispatched ``nozzle_mapping``, so nothing here can or should derive it.

    Returns None whenever the plate cannot be described completely: a partial
    plan would place some slots and leave others at "not printed", which is the
    contradiction the firmware rejects as HMS 0500-4047.

    Takes a path rather than an open archive for the same reason
    :func:`extract_slot_extruders_from_3mf` does -- the dispatcher is holding
    the file, and a broken one must not take the print down.
    """
    try:
        with zipfile.ZipFile(file_path) as zf:
            return _rack_plan(zf, plate_id=plate_id)
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Failed to read rack plan from %s: %s", file_path, exc)
        return None
    except Exception:
        logger.exception("Unreadable rack plan in %s", file_path)
        return None


def _rack_plan(zf: zipfile.ZipFile, plate_id: int | None) -> RackPlan | None:
    """Body of :func:`extract_rack_plan_from_3mf`, on an already-open archive."""
    names = zf.namelist()
    if "Metadata/project_settings.config" not in names:
        return None
    if "Metadata/slice_info.config" not in names:
        return None

    data = json.loads(zf.read("Metadata/project_settings.config").decode())
    physical_extruder_map = data.get("physical_extruder_map")
    if not physical_extruder_map or len(physical_extruder_map) <= 1:
        return None

    # Which extruder index is the rack, taken from the file rather than a
    # constant: the rack is the carriage that can address more than one nozzle.
    # `extruder_max_nozzle_count` is ['1', '6'] on an H2C, and reading it here
    # means a future rack of a different size needs no change.
    rack_indices: set[int] = set()
    for index, count in enumerate(data.get("extruder_max_nozzle_count") or []):
        try:
            if int(count) > 1:
                rack_indices.add(index)
        except (TypeError, ValueError):
            return None
    if not rack_indices:
        return None

    si_root = ET.fromstring(zf.read("Metadata/slice_info.config").decode())
    plates = _plates_in_scope(si_root, plate_id)
    group_extruders = _group_extruder_indices(plates)
    if not group_extruders:
        return None

    filament_elems = [elem for plate in plates for elem in plate.findall(".//filament")]
    if not filament_elems:
        return None

    slot_groups: dict[int, int] = {}
    groups: dict[int, RackGroup] = {}
    for elem in filament_elems:
        group_id_str = elem.get("group_id")
        slot_id_str = elem.get("id")
        if group_id_str is None or not slot_id_str:
            # One ungrouped filament makes the plan partial, and a partial plan
            # dispatches the ungrouped slot as unprinted.
            return None
        try:
            group_id = int(group_id_str)
            slot_id = int(slot_id_str)
        except (TypeError, ValueError):
            return None

        extruder_index = group_extruders.get(group_id)
        if extruder_index is None or not 0 <= extruder_index < len(physical_extruder_map):
            return None

        # Two plates in scope may name the same slot; they must agree, or the
        # dispatched plate is ambiguous.
        if slot_groups.setdefault(slot_id, group_id) != group_id:
            return None

        group = RackGroup(
            group_id=group_id,
            on_rack=extruder_index in rack_indices,
            nozzle_diameter=(elem.get("nozzle_diameter") or "").strip(),
            volume_type=(elem.get("volume_type") or "").strip(),
            filament_color=(elem.get("color") or "").strip(),
        )
        # Filaments sharing a group must want the same hotend, or "the group is
        # one nozzle" is not true and no single position can serve them.
        if groups.setdefault(group_id, group) != group:
            return None

    highest_slot = max(slot_groups)
    if highest_slot < 1 or highest_slot > _MAX_DENSE_FILAMENT_SLOTS:
        return None

    return RackPlan(
        slot_groups=[slot_groups.get(slot, -1) for slot in range(1, highest_slot + 1)],
        groups=groups,
    )


@dataclass(frozen=True)
class SlicedHotend:
    """The rack hotend one filament was sliced for on an H3C or P3C (#3883).

    ``nozzle_diameter`` (``"0.60"``) and ``volume_type`` (``"High Flow"``, ``""``
    when not named) are what the hotend has to be. Which rack position the file
    placed the filament on (its ``group_id``) is not kept: the printer prints a
    filament from the hotend of the slot it is mapped to, in every filament map
    mode (#3895).
    """

    nozzle_diameter: str
    volume_type: str = ""


def extract_rack_nozzles_from_3mf(file_path: Path, plate_id: int | None = None) -> dict[int, SlicedHotend] | None:
    """The hotend each filament was sliced for on a one-extruder rack printer (#3883).

    ``{slot_id: SlicedHotend}``, from the ``nozzle_diameter`` and
    ``volume_type`` the slicer writes on each ``<filament>`` of
    ``slice_info.config``. On an H3C or P3C a slot feeds one hotend of the rack
    and no other, so the filament has to come from a slot whose hotend has that
    size and flow.

    Only for a slice whose single extruder takes several nozzles
    (``physical_extruder_map`` of one entry, ``extruder_max_nozzle_count`` above
    one). Every other file gives None: a dual-nozzle file picks its nozzle with
    ``nozzle_id``, and an H2C's rack is resolved per group by
    :func:`extract_rack_plan_from_3mf`. A filament naming no diameter, or one
    two plates in scope disagree about, is left out. Never
    raises.
    """
    return extract_rack_requirements_from_3mf(file_path, plate_id)[0]


def extract_rack_requirements_from_3mf(
    file_path: Path, plate_id: int | None = None
) -> tuple[dict[int, SlicedHotend] | None, RackPlan | None]:
    """:func:`extract_rack_nozzles_from_3mf` and :func:`extract_rack_plan_from_3mf` from one read of the file.

    Every filament-requirements path asks for both, and each would otherwise
    open and parse the 3MF on its own. Never raises: a file that cannot be
    read gives ``(None, None)``.
    """
    try:
        with zipfile.ZipFile(file_path) as zf:
            nozzles = _rack_nozzles(zf, plate_id)
            try:
                plan = _rack_plan(zf, plate_id=plate_id)
            except Exception:
                logger.exception("Unreadable rack plan in %s", file_path)
                plan = None
            return nozzles, plan
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Failed to read rack nozzles from %s: %s", file_path, exc)
        return None, None


def _rack_nozzles(zf: zipfile.ZipFile, plate_id: int | None) -> dict[int, SlicedHotend] | None:
    """Body of :func:`extract_rack_nozzles_from_3mf`, on an already-open archive. Never raises."""
    try:
        names = zf.namelist()
        if "Metadata/project_settings.config" not in names or "Metadata/slice_info.config" not in names:
            return None
        data = json.loads(zf.read("Metadata/project_settings.config").decode())
        if not isinstance(data, dict):
            return None
        physical = data.get("physical_extruder_map")
        counts = data.get("extruder_max_nozzle_count")
        if not isinstance(physical, list) or len(physical) != 1:
            return None
        if not isinstance(counts, list) or len(counts) != 1 or int(str(counts[0])) <= 1:
            return None
        plates = _plates_in_scope(ET.fromstring(zf.read("Metadata/slice_info.config").decode()), plate_id)
    except Exception as exc:
        logger.warning("Failed to read rack nozzles: %s", exc)
        return None

    nozzles: dict[int, SlicedHotend] = {}
    conflicting: set[int] = set()
    for elem in (elem for plate in plates for elem in plate.findall(".//filament")):
        try:
            slot_id = int(elem.get("id") or "")
        except ValueError:
            continue
        diameter = (elem.get("nozzle_diameter") or "").strip()
        if not diameter:
            continue
        nozzle = SlicedHotend(nozzle_diameter=diameter, volume_type=(elem.get("volume_type") or "").strip())
        if nozzles.setdefault(slot_id, nozzle) != nozzle:
            conflicting.add(slot_id)
    for slot_id in conflicting:
        del nozzles[slot_id]
    return nozzles or None


def _plates_in_scope(si_root: XmlElement, plate_id: int | None) -> list[XmlElement]:
    """The ``<plate>`` elements a lookup should read, narrowed to one if asked.

    A 3MF holds every plate in the project, each with its own filament list, and
    two plates may assign the same slot to different extruders. Falls back to
    every plate when no id is given or none matches, which is what this module
    did before plates were distinguished at all.
    """
    plates = si_root.findall(".//plate")
    if not plates:
        return [si_root]
    if plate_id is None:
        return plates
    for plate in plates:
        for metadata in plate.findall("metadata"):
            if metadata.get("key") != "index":
                continue
            try:
                if int(metadata.get("value") or "") == plate_id:
                    return [plate]
            except (TypeError, ValueError):
                pass
    return plates


def _group_extruder_indices(plates: list[XmlElement]) -> dict[int, int] | None:
    """Map each filament group to the slicer extruder index it prints on.

    ``slice_info.config`` states this directly, as ``<nozzle id="<group>"
    extruder_id="<1-based extruder>"/>``. Reading it matters on nozzle-rack
    printers, where the group id is *not* an extruder index: the H2C's rack
    carriage can host six hotends (``extruder_max_nozzle_count`` is ``['1',
    '6']``), so the slicer emits more groups than the machine has extruders and
    several groups share one carriage. A plate of the reporter's carried groups
    0, 1 and 2 against a two-entry ``physical_extruder_map``.

    Returns None when the file states no table, or when two plates in scope
    disagree about a group — in which case the caller keeps treating the group
    id as the extruder index, which is what every H2D file in practice wants
    and what this module has always done.
    """
    table: dict[int, int] = {}
    for plate in plates:
        for nozzle in plate.findall(".//nozzle"):
            try:
                group_id = int(nozzle.get("id") or "")
                extruder_index = int(nozzle.get("extruder_id") or "") - 1
            except (TypeError, ValueError):
                return None
            if extruder_index < 0:
                return None
            if table.setdefault(group_id, extruder_index) != extruder_index:
                return None
    return table or None


def extract_nozzle_mapping_from_3mf(zf: zipfile.ZipFile, plate_id: int | None = None) -> dict[int, int] | None:
    """Extract per-slot nozzle/extruder mapping from a 3MF file.

    On dual-nozzle printers (H2D, H2D Pro), each filament slot is assigned to a
    specific nozzle. The slicer may override user preferences when using "Auto For
    Flush" mode, so the actual assignment comes from slice_info.config group_id
    attributes, not from the user's filament_nozzle_map preference.

    Priority:
        1. group_id on <filament> elements in slice_info.config (actual assignment),
           resolved through the file's own group-to-extruder table
        2. filament_nozzle_map in project_settings.config (user preference fallback)

    Both are mapped through physical_extruder_map to get MQTT extruder IDs (0=right, 1=left).

    Returns None rather than a partial answer whenever a filament the plate
    prints cannot be placed. The gap does not stay a gap downstream: the dense
    form fills it with -1, which already means "slot not printed", and
    dispatching that against an ams_mapping that *does* name a tray for the slot
    is a contradiction the firmware rejects outright with HMS 0500-4047, "the
    available hotend quantity or model does not match the sliced file". Giving
    no mapping at all costs only the firmware's own nozzle pick.

    Args:
        zf: An open ZipFile of the 3MF archive
        plate_id: 1-based plate to read, or None for every plate in the file

    Returns:
        Dictionary mapping {slot_id: extruder_id} for dual-nozzle files,
        or None if single-nozzle, missing data, unplaceable, or parse error.
    """
    try:
        if "Metadata/project_settings.config" not in zf.namelist():
            return None

        content = zf.read("Metadata/project_settings.config").decode()
        data = json.loads(content)

        physical_extruder_map = data.get("physical_extruder_map")
        if not physical_extruder_map or len(physical_extruder_map) <= 1:
            return None  # Single-nozzle printer

        # Check if only one extruder is active.
        # If so, we can skip the mapping and just assign all slots to that extruder.
        # extruder_nozzle_stats format: ["Standard#0|High Flow#0", "Standard#1"]
        # Each entry = one extruder. Format: <NozzleVolumeType>#<count>[|...]
        # #N is the count of physical nozzles of that type (0 = none installed).
        # Types: Standard, High Flow, Hybrid, TPU High Flow

        # Only an entry per extruder describes this printer: a project made
        # for another model keeps that model's value through a slice (an H3C
        # project sliced for an H2D carries the H3C's one entry), and read as
        # this printer's it put the plate on the left nozzle (#3814).
        stats = data.get("extruder_nozzle_stats")
        if not isinstance(stats, list) or len(stats) != len(physical_extruder_map):
            stats = []
        active_extruders = []
        for stats_str in stats:
            nozzle_counts = [n.partition("#")[2] for n in str(stats_str).split("|")]
            active_extruders.append(1 if any(c not in ("0", "") for c in nozzle_counts) else 0)

        # Parse slice_info once: needed by both the single-active shortcut
        # (to verify the slice is actually single-group, #1825) and Priority 1.
        si_root: XmlElement | None = None
        filament_elems: list[XmlElement] = []
        group_extruders: dict[int, int] | None = None
        distinct_group_ids: set[int] = set()
        if "Metadata/slice_info.config" in zf.namelist():
            si_content = zf.read("Metadata/slice_info.config").decode()
            si_root = ET.fromstring(si_content)
            plates = _plates_in_scope(si_root, plate_id)
            group_extruders = _group_extruder_indices(plates)
            filament_elems = [elem for plate in plates for elem in plate.findall(".//filament")]
            for filament_elem in filament_elems:
                gid = filament_elem.get("group_id")
                if gid is not None:
                    try:
                        distinct_group_ids.add(int(gid))
                    except (ValueError, TypeError):
                        pass

            # Two groups on one extruder means that extruder is a nozzle rack,
            # and the plate wants a *different* hotend from it per group. Which
            # physical rack slot each group takes is the slicer's own choice
            # against the rack's live contents and is stated nowhere in the
            # file -- on the plate that prompted this, both rack groups carry
            # identical nozzle_diameter and volume_type, and BambuStudio still
            # dispatched them to positions 16 and 18 (captured 2026-08-13
            # 17:20; that print completed). Nothing here can reproduce that
            # choice, and answering anyway is what printed in mid-air, so the
            # whole mapping is withheld and the firmware picks for itself.
            if group_extruders and len(set(group_extruders.values())) < len(group_extruders):
                logger.warning(
                    "Ignoring nozzle mapping: groups %s share extruders %s, so the plate "
                    "needs more than one nozzle from a rack and the physical positions "
                    "are not derivable from the file",
                    sorted(group_extruders),
                    sorted(set(group_extruders.values())),
                )
                return None

        # Single-active shortcut: only safe when the slice actually uses one
        # group. extruder_nozzle_stats can under-report a second installed
        # nozzle when its volume-type differs from the profile's enumerated
        # types (HT-AMS / High-Flow asymmetry on H2D, #1825); without this
        # guard the shortcut collapses a real multi-extruder slice onto one
        # nozzle and the group_id mapping below is skipped.
        if sum(active_extruders) == 1 and len(distinct_group_ids) <= 1:
            nozzle_mapping: dict[int, int] = {}
            active_idx = active_extruders.index(1)
            target_extruder = int(physical_extruder_map[active_idx])
            for filament_elem in filament_elems:
                try:
                    nozzle_mapping[int(filament_elem.get("id"))] = target_extruder
                except (ValueError, TypeError):
                    pass
            return nozzle_mapping or None

        # Priority 1: Use group_id from slice_info filament elements.
        # This reflects the actual slicer assignment (respects "Auto For Flush").
        nozzle_mapping: dict[int, int] = {}
        ungrouped = 0
        for filament_elem in filament_elems:
            group_id_str = filament_elem.get("group_id")
            filament_id_str = filament_elem.get("id")
            if not filament_id_str:
                continue
            if group_id_str is None:
                # Counted rather than returned on: a file where *no* filament
                # carries a group falls through to Priority 2 as it always has.
                # Only a file that groups some and not others is unplaceable.
                ungrouped += 1
                continue
            try:
                group_id = int(group_id_str)
                slot_id = int(filament_id_str)
            except (ValueError, TypeError):
                logger.warning(
                    "Ignoring nozzle mapping: unreadable filament id=%r group_id=%r",
                    filament_id_str,
                    group_id_str,
                )
                return None
            # The group id is an extruder index only where the file states no
            # table of its own — true of every H2D slice, not of an H2C one.
            extruder_index = group_id if group_extruders is None else group_extruders.get(group_id)
            if extruder_index is None or not 0 <= extruder_index < len(physical_extruder_map):
                logger.warning(
                    "Ignoring nozzle mapping: filament slot %s is in group %s, which "
                    "resolves to extruder %r outside physical_extruder_map %r",
                    slot_id,
                    group_id,
                    extruder_index,
                    physical_extruder_map,
                )
                return None
            nozzle_mapping[slot_id] = int(physical_extruder_map[extruder_index])

        if nozzle_mapping and ungrouped:
            logger.warning(
                "Ignoring nozzle mapping: %d filament(s) carry no group_id while %d do, "
                "so the ungrouped slots would dispatch as unprinted",
                ungrouped,
                len(nozzle_mapping),
            )
            return None

        if nozzle_mapping:
            return nozzle_mapping

        # Priority 2: Fall back to filament_nozzle_map (user preference).
        # This is correct when the user manually assigned nozzles, but may be
        # wrong when the slicer overrides via "Auto For Flush".
        filament_nozzle_map = data.get("filament_nozzle_map")
        if not filament_nozzle_map:
            return None

        for i, slicer_ext_str in enumerate(filament_nozzle_map):
            slot_id = i + 1
            try:
                slicer_ext = int(slicer_ext_str)
                if slicer_ext < len(physical_extruder_map):
                    nozzle_mapping[slot_id] = int(physical_extruder_map[slicer_ext])
            except (ValueError, TypeError, IndexError):
                pass

        return nozzle_mapping if nozzle_mapping else None
    except Exception:
        return None


def extract_build_volume_from_3mf(zf: zipfile.ZipFile) -> dict[str, float] | None:
    """The printer's bed as the 3MF was prepared for it, or None (#3813).

    ``{"x", "y", "z"}`` in mm, from ``project_settings.config``: the size of
    ``printable_area`` (a list like ``["0x0", "350x0", "350x320", "0x320"]``,
    corners that may carry decimals or start below 0) and
    ``printable_height``. A side the file does not state is 256, the viewers'
    default; None when it states neither, so a viewer keeps its own. Never
    raises.
    """
    try:
        data = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    xs: list[float] = []
    ys: list[float] = []
    area = data.get("printable_area")
    for corner in area if isinstance(area, list) else []:
        parts = corner.split("x") if isinstance(corner, str) else []
        if len(parts) != 2:
            continue
        try:
            x, y = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        if math.isfinite(x) and math.isfinite(y):
            xs.append(x)
            ys.append(y)
    width = max(xs) - min(xs) if xs else 0.0
    depth = max(ys) - min(ys) if ys else 0.0
    has_area = width > 0 and depth > 0
    height = data.get("printable_height")
    if isinstance(height, list):
        height = height[0] if height else None
    try:
        z = float(str(height))
    except (TypeError, ValueError):
        z = 0.0
    has_height = math.isfinite(z) and z > 0
    if not has_area and not has_height:
        return None
    return {
        "x": width if has_area else 256.0,
        "y": depth if has_area else 256.0,
        "z": z if has_height else 256.0,
    }


def extract_extruder_nozzles_from_3mf(file_path: Path, plate_id: int | None = None) -> dict[int, float] | None:
    """The nozzle size each extruder the plate prints with was sliced for (#3814).

    Keyed by MQTT extruder id (0 right, 1 left on a dual-nozzle printer), for
    the extruders the plate's filaments are on and no other. A single-nozzle
    file, an unreadable one, and one whose filaments carry no ``group_id``
    (the slicer's own placement) give None: the assignment is then only the
    project's preference (``extract_nozzle_mapping_from_3mf`` priority 2),
    which "Auto For Flush" can override, and a print must not be held on it.

    The size is the filament's own ``nozzle_diameter`` in ``slice_info.config``
    where the slicer writes one, else the project's ``nozzle_diameter`` for
    that extruder. Never raises.
    """
    try:
        with zipfile.ZipFile(file_path) as zf:
            names = zf.namelist()
            if "Metadata/slice_info.config" not in names or "Metadata/project_settings.config" not in names:
                return None
            plates = _plates_in_scope(ET.fromstring(zf.read("Metadata/slice_info.config").decode()), plate_id)
            filament_elems = [elem for plate in plates for elem in plate.findall(".//filament")]
            if not filament_elems or any(elem.get("group_id") is None for elem in filament_elems):
                return None
            by_slot = extract_nozzle_mapping_from_3mf(zf, plate_id=plate_id)
            data = json.loads(zf.read("Metadata/project_settings.config").decode())
    except Exception as exc:
        logger.warning("Failed to read extruder nozzle sizes from %s: %s", file_path, exc)
        return None
    if not by_slot or not isinstance(data, dict):
        return None
    sizes = data.get("nozzle_diameter")
    physical = data.get("physical_extruder_map")
    if not isinstance(sizes, list) or not isinstance(physical, list) or len(physical) != len(sizes):
        return None
    try:
        physical_ids = [int(str(entry)) for entry in physical]
    except ValueError:
        return None

    def _size(value: object) -> float | None:
        try:
            size = float(str(value))
        except (TypeError, ValueError):
            return None
        return size if size > 0 else None

    needed: dict[int, float] = {}
    for elem in filament_elems:
        try:
            extruder_id = by_slot[int(elem.get("id") or "")]
        except (KeyError, ValueError):
            return None
        size = _size(elem.get("nozzle_diameter"))
        if size is None and extruder_id in physical_ids:
            size = _size(sizes[physical_ids.index(extruder_id)])
        if size is None:
            return None
        # Two filaments on one extruder that disagree on its size: no answer.
        if abs(needed.setdefault(extruder_id, size) - size) > 1e-6:
            return None
    return needed or None


@dataclass(frozen=True)
class PlateMetadata:
    """Combined per-plate slice_info.config values from a single 3MF parse.

    Bundles the three fields the queue listing needs so a queue poll opens and
    parses each 3MF once instead of three times (#2573). ``filament_usage`` is
    the full per-filament list (other callers — usage tracking, Spoolman — need
    it); ``filament_used_grams`` is its ``used_g`` sum, precomputed here so the
    queue path doesn't re-sum on every hit.
    """

    print_time_seconds: int | None = None
    filament_usage: list[dict] = field(default_factory=list)
    bed_type: str | None = None
    filament_used_grams: float = 0.0


_EMPTY_PLATE_METADATA = PlateMetadata()

# Revision-keyed cache for parsed per-plate metadata. Queue polling re-lists the
# same unchanged 3MFs every few seconds per connected client (#2573); without a
# cache each row costs a ZIP open + XML parse. The key includes the file's
# mtime_ns and size so a replaced or edited file transparently gets a fresh
# entry — no manual invalidation needed. Bounded LRU + lock so it stays small
# and is safe to touch from worker threads.
_PLATE_METADATA_CACHE: "OrderedDict[tuple, PlateMetadata]" = OrderedDict()
_PLATE_METADATA_CACHE_LOCK = Lock()
_PLATE_METADATA_CACHE_MAX = 512


def clear_plate_metadata_cache() -> None:
    """Drop all cached per-plate metadata (used by tests)."""
    with _PLATE_METADATA_CACHE_LOCK:
        _PLATE_METADATA_CACHE.clear()


def _parse_plate_metadata_uncached(file_path: Path, plate_id: int | None) -> PlateMetadata:
    """Open the 3MF once and pull print time, filament usage and bed type.

    Replicates the per-field ``plate_id=None`` behaviour of the three legacy
    helpers exactly: usage collects every ``<filament>`` in the file, while
    print time and bed type come from the first ``<plate>``.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            if "Metadata/slice_info.config" not in zf.namelist():
                return _EMPTY_PLATE_METADATA
            content = zf.read("Metadata/slice_info.config").decode()
            root = ET.fromstring(content)
    except Exception as e:
        logger.warning("Failed to read plate metadata from %s: %s", file_path, e)
        return _EMPTY_PLATE_METADATA

    def _plate_index(plate_elem) -> int | None:
        for meta in plate_elem.findall("metadata"):
            if meta.get("key") == "index":
                try:
                    return int(meta.get("value", "0"))
                except ValueError:
                    return None
        return None

    def _collect_filaments(plate_elem) -> list[dict]:
        out: list[dict] = []
        for f in plate_elem.findall("filament"):
            filament_id = f.get("id")
            # Both the used_g float() and the id int() must stay inside the guard:
            # a non-numeric id or used_g is silently skipped (matches the legacy
            # helpers, which tolerated garbage rows rather than raising — a raise
            # here would 500 the whole queue listing).
            try:
                used_amount = float(f.get("used_g", "0"))
                if filament_id:
                    out.append(
                        {
                            "slot_id": int(filament_id),
                            "used_g": used_amount,
                            "type": f.get("type", ""),
                            "color": f.get("color", ""),
                            "slicer_used": slice_filament_is_used(f, used_amount),
                        }
                    )
            except (ValueError, TypeError):
                continue
        return out

    print_time: int | None = None
    bed_type: str | None = None
    filament_usage: list[dict] = []
    matched_plate = None

    if plate_id is not None:
        for plate_elem in root.findall(".//plate"):
            if _plate_index(plate_elem) == plate_id:
                matched_plate = plate_elem
                break
    else:
        matched_plate = root.find(".//plate")

    if matched_plate is not None:
        for meta in matched_plate.findall("metadata"):
            key = meta.get("key")
            if key == "prediction" and print_time is None:
                try:
                    print_time = int(meta.get("value", "0"))
                except ValueError:
                    print_time = None
            elif key == "curr_bed_type" and meta.get("value"):
                bed_type = (meta.get("value") or "").strip()

    if plate_id is not None:
        if matched_plate is not None:
            filament_usage = _collect_filaments(matched_plate)
    else:
        # Legacy plate_id=None usage: every filament in the file, not just plate 1.
        for f in root.findall(".//filament"):
            filament_id = f.get("id")
            # int()/float() both guarded — a garbage id/used_g row is skipped, not raised.
            try:
                used_amount = float(f.get("used_g", "0"))
                if filament_id:
                    filament_usage.append(
                        {
                            "slot_id": int(filament_id),
                            "used_g": used_amount,
                            "type": f.get("type", ""),
                            "color": f.get("color", ""),
                            "slicer_used": slice_filament_is_used(f, used_amount),
                        }
                    )
            except (ValueError, TypeError):
                continue

    return PlateMetadata(
        print_time_seconds=print_time,
        filament_usage=filament_usage,
        bed_type=bed_type,
        filament_used_grams=sum(f["used_g"] for f in filament_usage),
    )


def extract_plate_metadata_from_3mf(file_path: Path, plate_id: int | None = None) -> PlateMetadata:
    """Return combined per-plate metadata, cached by file revision (#2573).

    The result is keyed by ``(path, plate_id, mtime_ns, size)`` so an unchanged
    file is parsed at most once; a replaced/edited file re-parses automatically.
    The returned ``PlateMetadata`` is shared and MUST be treated as read-only —
    callers that need a mutable filament list get a copy from the wrappers below.
    """
    file_path = Path(file_path)
    try:
        stat = file_path.stat()
    except OSError:
        # File missing/unreadable: parse (which will return empty) but don't
        # cache — the file may appear later and we don't want a sticky miss.
        return _parse_plate_metadata_uncached(file_path, plate_id)

    key = (str(file_path), plate_id, stat.st_mtime_ns, stat.st_size)
    with _PLATE_METADATA_CACHE_LOCK:
        cached = _PLATE_METADATA_CACHE.get(key)
        if cached is not None:
            _PLATE_METADATA_CACHE.move_to_end(key)
            return cached

    metadata = _parse_plate_metadata_uncached(file_path, plate_id)

    with _PLATE_METADATA_CACHE_LOCK:
        _PLATE_METADATA_CACHE[key] = metadata
        _PLATE_METADATA_CACHE.move_to_end(key)
        while len(_PLATE_METADATA_CACHE) > _PLATE_METADATA_CACHE_MAX:
            _PLATE_METADATA_CACHE.popitem(last=False)
    return metadata


def extract_plate_estimates_from_3mf(file_path: Path) -> dict[str, dict] | None:
    """The slicer's estimate for each plate of a sliced 3MF, by plate index:
    ``{"2": {"seconds": 5400, "grams": 41.2}}``. ``seconds`` is None when the
    plate carries no prediction. Empty for a file without slice info (not
    sliced); None when the file cannot be read, so a caller can try again."""
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            if "Metadata/slice_info.config" not in zf.namelist():
                return {}
            root = ET.fromstring(zf.read("Metadata/slice_info.config").decode())
    except Exception as e:
        logger.warning("Failed to read plate estimates from %s: %s", file_path, e)
        return None

    estimates: dict[str, dict] = {}
    for plate in root.findall(".//plate"):
        meta = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
        try:
            index = int(meta.get("index") or "")
        except ValueError:
            continue
        try:
            seconds = int(meta.get("prediction") or "") or None
        except ValueError:
            seconds = None
        grams = 0.0
        for f in plate.findall("filament"):
            try:
                grams += float(f.get("used_g", "0"))
            except (ValueError, TypeError):
                continue
        estimates[str(index)] = {"seconds": seconds, "grams": round(grams, 2)}
    return estimates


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
    # Delegate to the cached combined parse (#2573). Return fresh dicts so callers
    # that mutate the list don't corrupt the shared cached PlateMetadata.
    return [dict(f) for f in extract_plate_metadata_from_3mf(file_path, plate_id).filament_usage]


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
    return extract_plate_metadata_from_3mf(file_path, plate_id).print_time_seconds


# Bed temperature is not one key in a BambuStudio project. Every plate type has
# its own per-filament array, and the plate actually fitted is named separately
# in ``curr_bed_type`` -- so reading a bed temperature means picking the array
# the plate points at. Keys and mapping are BambuStudio's own
# ``get_bed_temp_1st_layer_key`` / ``get_bed_temp_key`` (PrintConfig.hpp), and
# the plate names are the ``curr_bed_type`` enum values (PrintConfig.cpp).
# First-layer temperature first: that is what the printer heats to before the
# print starts, which is what preheat is trying to reach.
#
# ``Default Plate`` is deliberately absent -- BambuStudio maps it to no key at
# all, so there is nothing to read and guessing a plate would invent a bed
# temperature the slice never specified.
_BED_TEMP_KEYS: dict[str, tuple[str, str]] = {
    "Cool Plate": ("cool_plate_temp_initial_layer", "cool_plate_temp"),
    "Engineering Plate": ("eng_plate_temp_initial_layer", "eng_plate_temp"),
    "High Temp Plate": ("hot_plate_temp_initial_layer", "hot_plate_temp"),
    "Textured PEI Plate": ("textured_plate_temp_initial_layer", "textured_plate_temp"),
    "Supertack Plate": ("supertack_plate_temp_initial_layer", "supertack_plate_temp"),
    # OrcaSlicer only (PrintConfig.hpp get_bed_temp_key).
    "Textured Cool Plate": ("textured_cool_plate_temp_initial_layer", "textured_cool_plate_temp"),
}

# Fallback for a config that names no plate: the Orca/PrusaSlicer spelling,
# which is a single value rather than a per-plate array.
_GENERIC_BED_TEMP_KEYS = ("bed_temperature_initial_layer", "bed_temperature")


def _plate_temperature(val, filament_indexes: list[int] | None = None) -> int | None:
    """Bed temperature from one plate-temperature entry, or None.

    The plate arrays carry one entry per filament in the project, and a 0 means
    that filament cannot print on this plate. The bed only has one temperature,
    so the print runs at the highest its filaments ask for -- taking entry 0 the
    way the neighbouring scalar settings do would store a 0 for any project
    whose first filament is not one this plate is heated for.

    ``filament_indexes`` (0-based) are the filaments the printed plate uses:
    only theirs count, so a PLA plate of a project that also holds PETG is not
    heated to the PETG temperature. Without them every filament counts.
    """
    values = val if isinstance(val, list) else [val]
    if filament_indexes and isinstance(val, list):
        picked = [values[i] for i in filament_indexes if 0 <= i < len(values)]
        values = picked or values
    temps = []
    for entry in values:
        if isinstance(entry, bool) or not isinstance(entry, (int, float, str)):
            continue
        try:
            temps.append(int(float(entry)))
        except (TypeError, ValueError):
            continue
    return max(temps) if temps else None


def bed_temperature_from_config(data: dict, filament_indexes: list[int] | None = None) -> int | None:
    """Bed temperature for the plate *data* is sliced for, or None (#2989).

    *data* is a parsed ``Metadata/project_settings.config``. Lives here rather
    than beside the archive parser so the ingest path and the one-shot backfill
    that repairs archives written before the fix read it exactly the same way.
    ``filament_indexes``: the printed plate's filaments, see _plate_temperature.
    """
    bed_type = str(data.get("curr_bed_type") or "").strip()
    for key in (*_BED_TEMP_KEYS.get(bed_type, ()), *_GENERIC_BED_TEMP_KEYS):
        if key not in data:
            continue
        temperature = _plate_temperature(data[key], filament_indexes)
        # A plate array of all zeros means no filament in the project prints on
        # this plate, which is not a bed temperature -- keep looking rather than
        # recording a 0 that reads as "cold bed".
        if temperature:
            return temperature
    return None


def extract_bed_temperature_from_3mf(file_path: Path) -> int | None:
    """Read a 3MF's bed temperature straight off disk, or None.

    For the backfill, which has a ``file_path`` and nothing else. Opens only
    ``Metadata/project_settings.config`` -- the archive parser reads thumbnails,
    the model and the slice info as well, and none of that is wanted here.

    Every failure is None. Deliberately broader than the handful of exceptions a
    malformed zip is expected to raise: the caller runs inside the startup
    migration, which has no handler above it, so anything unlisted escaping here
    does not skip one archive -- it stops Bambuddy from booting, and keeps
    stopping it, because the one-shot flag is written in the same transaction
    that just rolled back. A bed temperature is not worth that.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            if "Metadata/project_settings.config" not in zf.namelist():
                return None
            data = json.loads(zf.read("Metadata/project_settings.config").decode())
        return bed_temperature_from_config(data) if isinstance(data, dict) else None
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


def _plate_number_of(name: str) -> int | None:
    """Plate index encoded in a ``…/plate_<n>.gcode`` member, or None.

    Parsed as an int rather than string-matched so a zero-padded
    ``plate_01.gcode`` resolves to the same 1 the plates endpoint reports.
    """
    marker = "plate_"
    idx = name.rfind(marker)
    if idx < 0 or not name.endswith(".gcode"):
        return None
    try:
        return int(name[idx + len(marker) : -len(".gcode")])
    except ValueError:
        return None


def used_filament_indexes(plates: list, plate_number: int | None) -> list[int]:
    """Positions, in the project's per-filament settings, of the filaments the
    printed plate uses, sorted: empty when that can't be told.

    *plates* are the ``<plate>`` elements of ``slice_info.config``, whose
    filament ids are 1-based. ``project_settings`` lists one value per filament
    of the whole project, so the printed plate's own filaments pick which apply.
    Without a plate number, the only plate decides.
    """
    if plate_number:
        printed = [
            plate
            for plate in plates
            if any(
                meta.get("key") == "index" and meta.get("value") == str(plate_number)
                for meta in plate.findall("metadata")
            )
        ]
    else:
        printed = plates if len(plates) == 1 else []
    used: list[int] = []
    for plate in printed[:1]:
        for filament in plate.findall("filament"):
            try:
                if float(filament.get("used_g", "0")) > 0:
                    used.append(int(filament.get("id", "")))
            except (TypeError, ValueError):
                continue
    return sorted(fid - 1 for fid in set(used) if fid > 0)


def plate_bed_temperature(file_path: Path, plate_id: int | None) -> int | None:
    """Bed temperature for the plate of *file_path* that prints, or None.

    An archive stores one bed temperature, the highest any filament of the
    project asks for, while a queued job may print any plate of it: a PLA plate
    of a project that also holds PETG is heated for PLA. *plate_id* as a queue
    job holds it; none (or 0) means the file's default plate, the one dispatched.
    None when the file can't be read or names no bed temperature, so the caller
    falls back to the stored value.

    Every failure is None, as in extract_bed_temperature_from_3mf: preheat and
    keep-warm run this for every job, and a damaged file raises well beyond the
    expected few (zlib.error from corrupt deflate data, OverflowError from an
    "inf" temperature). Escaping here would fail the dispatch every round, or
    end keep-warm for every printer.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()
            if "Metadata/project_settings.config" not in names:
                return None
            data = json.loads(zf.read("Metadata/project_settings.config").decode())
            slice_info = zf.read("Metadata/slice_info.config") if "Metadata/slice_info.config" in names else None
        if not isinstance(data, dict):
            return None
        plates = ET.fromstring(slice_info).findall("plate") if slice_info else []
        plate_number = plate_id if plate_id is not None and plate_id > 0 else default_plate_number(names)
        return bed_temperature_from_config(data, used_filament_indexes(plates, plate_number))
    except Exception:
        return None


def select_plate_gcode_name(names: list[str], plate_id: int | None) -> str | None:
    """The ``.gcode`` member for exactly ``plate_id``, or None if it isn't there.

    Returns None for a ``plate_id`` the file doesn't hold — callers that want a
    fallback compose this with ``default_plate_gcode_name``; callers serving a
    user's explicit plate choice want the None so they can 404 instead of
    quietly rendering a different plate.
    """
    if plate_id is None:
        return None
    for name in names:
        if name.endswith(".gcode") and _plate_number_of(name) == plate_id:
            return name
    return None


def default_plate_gcode_name(names: list[str]) -> str | None:
    """The ``.gcode`` member to show when no plate was asked for.

    The lowest plate number, NOT the first member in the archive: zip order is
    whatever the slicer happened to write, and Bambu Studio does not write
    plates in order — a two-plate file measured here stores ``plate_2.gcode``
    ahead of ``plate_1.gcode``, so taking the first member opened plate 2. Files
    from slicers that don't use the plate naming convention keep the old
    first-member behaviour, since there is no numbering to sort by.
    """
    gcodes = [n for n in names if n.endswith(".gcode")]
    if not gcodes:
        return None
    numbered = [(num, n) for n in gcodes if (num := _plate_number_of(n)) is not None]
    if numbered:
        return min(numbered)[1]
    return gcodes[0]


def names_carry_gcode(names: list[str]) -> bool:
    """Is this 3MF a sliced file — does it carry printer-executable G-code?

    One definition, because several of them is the bug (#2993). The archive
    side judged a file by what it holds -- the card's GCODE badge reads the
    layer count and print time parsed out of the plate G-code, and
    ``/archives/{id}/capabilities`` scanned the zip -- while the library judged
    it by its filename. So a sliced 3MF stored as ``Foo.3mf`` rather than
    ``Foo.gcode.3mf`` carried the badge and still re-imported as a source-only
    project. This is the answer for anything asking the zip directly.

    Defers to ``default_plate_gcode_name`` rather than testing for
    ``Metadata/plate_<n>.gcode``, so a slicer that lays its output out some
    other way is judged by the same rule everywhere.
    """
    return default_plate_gcode_name(names) is not None


def carries_gcode(file_path: Path | str) -> bool:
    """``names_carry_gcode`` for a file on disk. False for anything unreadable.

    Only the zip's central directory is read — no member is decompressed — so
    this is cheap enough to run on every ingested file.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            return names_carry_gcode(zf.namelist())
    except (OSError, zipfile.BadZipFile):
        # Not a zip, gone, or unreadable. Callers treat that as "no G-code
        # visible", which is what they did before this check existed.
        return False


def is_unsliced_3mf(file_path: Path | str) -> bool:
    """A readable 3MF that carries no G-code: a project, whatever its name says.

    The strict counterpart of ``carries_gcode``, which reads an unreadable file
    as "no G-code". Here only a zip that opens and holds no plate G-code counts,
    so a file that is missing or not a zip is never called unsliced -- the
    callers re-type rows and refuse jobs on this answer (#3435).
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            return not names_carry_gcode(zf.namelist())
    except (OSError, zipfile.BadZipFile):
        return False


def default_plate_number(names: list[str]) -> int | None:
    """The plate index to dispatch when the caller didn't ask for one.

    Composes :func:`default_plate_gcode_name` with the numeric index its
    chosen member encodes, so a caller that needs the integer ``plate_id`` a
    print command takes gets the same "lowest plate, not first zip member"
    answer the plate viewer already relies on.

    None when the archive holds no G-code at all, or its default member
    doesn't follow the ``plate_N`` naming convention ``default_plate_gcode_name``
    falls back to a bare first member for — callers dispatching a real print
    command should fall back to plate 1 themselves in that case rather than
    treat None as a plate number.

    A single-plate export cut out of a larger project keeps its ORIGINAL
    plate number, so a caller that instead hardcodes a plate-1 fallback sends
    a print command for a plate the archive may not contain. A real printer
    accepts that command, can't find the G-code, and wedges (#2947).
    """
    selected = default_plate_gcode_name(names)
    return _plate_number_of(selected) if selected is not None else None


# The header block sits at the very top of the plate G-code. Read only that
# much: a sliced plate is routinely tens of megabytes and `ZipFile.read()`
# would inflate all of it to reach ~40 lines.
_HEADER_READ_LIMIT_BYTES = 64 * 1024


def extract_max_z_height_from_3mf(file_path: Path, plate_id: int | None = None) -> float | None:
    """Return the plate's ``max_z_height`` in mm, or None if not knowable.

    This is the Z the toolhead sat at for the final layer — the same value
    Bambu's own end G-code adds its bed-drop offset to (``G1 Z{max_layer_z +
    100}``). #2547 uses it to put the plate back into camera framing before the
    finish photo, which is only safe because it is a height the printer was
    physically at seconds earlier.

    None means "don't know" and callers must treat it as such rather than
    substituting a default: the file may be unreadable, carry no plate G-code,
    or come from a slicer that writes no ``max_z_height`` header. Guessing a
    height here would command a Z move to somewhere the nozzle has never been.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()
            target = select_plate_gcode_name(names, plate_id) or default_plate_gcode_name(names)
            if target is None:
                return None
            with zf.open(target, "r") as fh:
                head = fh.read(_HEADER_READ_LIMIT_BYTES)
    except (OSError, zipfile.BadZipFile, KeyError) as e:
        logger.debug("max_z_height: cannot read %s: %s", file_path, e)
        return None

    raw = _parse_3mf_gcode_header(head.decode("utf-8", errors="ignore")).get("max_z_height")
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        logger.debug("max_z_height: unusable value %r in %s", raw, file_path)
        return None
    # Zero or negative means the header key is present but meaningless. Passed
    # on as a height it would become a move *toward* the bed, so drop it.
    return value if value > 0 else None


# The end G-code is a few KB; the tail kept while streaming the plate G-code
# only has to be sure to hold all of it.
_END_GCODE_TAIL_BYTES = 256 * 1024
_END_GCODE_MARKER = "; MACHINE_END_GCODE_START"
# OrcaSlicer writes no MACHINE_END_GCODE_START; its end G-code follows the last
# filament end G-code, as Bambu Studio's does the marker.
_ORCA_END_GCODE_MARKER = "; filament end gcode"
_MOVE_COMMANDS = frozenset({"G0", "G1", "G2", "G3"})
_Z_WORD = re.compile(r"^Z(-?\d+(?:\.\d*)?|-?\.\d+)$", re.IGNORECASE)


def end_z_from_gcode_tail(tail: str) -> float | None:
    """The Z the end G-code leaves the plate at, or None if it can't be told.

    Follows every Z the end G-code sets after ``; MACHINE_END_GCODE_START``
    (Bambu Studio) or, in a file without it, after the last ``; filament end
    gcode`` (OrcaSlicer, which writes it right before the machine end G-code).
    Anything that makes the final position uncertain gives None rather than a
    guess: no marker, a Z move inside an ``M622``/``M623`` block (run or
    skipped by the firmware, we can't know which), a relative Z with no known
    start, ``G28``/``G92`` touching Z, or any other G-code carrying a Z word.
    The print body before the marker is absolute in Bambu and Orca G-code, so
    absolute is the mode the end G-code starts in unless the tail says G91.
    """
    start = tail.rfind(_END_GCODE_MARKER)
    if start < 0:
        start = tail.rfind(_ORCA_END_GCODE_MARKER)
    if start < 0:
        return None

    absolute = True
    for line in tail[:start].splitlines():
        code = line.split(";", 1)[0].split()
        if code and code[0].upper() in ("G90", "G91"):
            absolute = code[0].upper() == "G90"

    z: float | None = None
    conditional = 0
    for line in tail[start:].splitlines():
        words = line.split(";", 1)[0].split()
        if not words:
            continue
        command = words[0].upper()
        if command == "M622":
            conditional += 1
            continue
        if command == "M623":
            conditional = max(0, conditional - 1)
            continue
        if command == "G90":
            absolute = True
            continue
        if command == "G91":
            absolute = False
            continue
        if command == "G28":
            # A bare G28 homes every axis, Z included.
            if len(words) == 1 or any(w.upper().startswith("Z") for w in words[1:]):
                z = None
            continue
        if not command.startswith("G"):
            continue
        z_words = [w for w in words[1:] if w[:1] in ("Z", "z")]
        if not z_words:
            continue
        match = _Z_WORD.match(z_words[0])
        if command not in _MOVE_COMMANDS or match is None or conditional:
            z = None
            continue
        value = float(match.group(1))
        if absolute:
            z = value
        else:
            z = None if z is None else z + value
    return z if z is not None and z > 0 else None


def extract_end_z_from_3mf(file_path: Path, plate_id: int | None = None) -> float | None:
    """The Z the plate's end G-code leaves the plate at, or None (#2547).

    The finish-photo plate restore parks the plate back here, so it never
    sends a Z the printer's own G-code didn't: Bambu's templates keep their
    end moves inside each model's travel (``G1 Z{max_layer_z + 100}`` only
    while that fits), and the firmware does not clamp G-code sent over MQTT
    (#2579). The whole plate G-code is streamed through, because the end
    G-code is its last few KB and a deflated entry can't be read from the end.
    """
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()
            target = select_plate_gcode_name(names, plate_id) or default_plate_gcode_name(names)
            if target is None:
                return None
            tail = b""
            with zf.open(target, "r") as fh:
                while chunk := fh.read(1024 * 1024):
                    tail = (tail + chunk)[-_END_GCODE_TAIL_BYTES:]
    except (OSError, zipfile.BadZipFile, KeyError) as e:
        logger.debug("end Z: cannot read %s: %s", file_path, e)
        return None
    return end_z_from_gcode_tail(tail.decode("utf-8", errors="ignore"))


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
    import tempfile

    if not start_gcode and not end_gcode:
        return None

    try:
        # Find the target gcode file inside the 3MF
        with zipfile.ZipFile(source_path, "r") as zf:
            # Plate-specific gcode first, else the lowest-numbered plate.
            names = zf.namelist()
            target_gcode = select_plate_gcode_name(names, plate_id) or default_plate_gcode_name(names)
            if target_gcode is None:
                return None

            # Read and modify gcode content
            gcode_content = zf.read(target_gcode).decode("utf-8", errors="ignore")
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
            md5_name = target_gcode + ".md5"
            # Not a security hash — this reproduces Bambu's `.gcode.md5` sidecar
            # format, so flag it as non-security for the linters (ruff S324 / bandit B324).
            md5_value = hashlib.md5(gcode_bytes, usedforsecurity=False).hexdigest().upper().encode("ascii")

            # Write modified 3MF to temp file
            with tempfile.NamedTemporaryFile(delete=False, suffix=".3mf") as tmp:
                tmp_path = Path(tmp.name)

            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf_write:
                for item in zf.namelist():
                    info = zf.getinfo(item)
                    if item == target_gcode:
                        zf_write.writestr(info, gcode_bytes)
                    elif item == md5_name:
                        zf_write.writestr(info, md5_value)
                    else:
                        zf_write.writestr(info, zf.read(item))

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

    Mixed slots are left out (#3919): Bambu Studio keeps the physical slots at
    1..N and the mixes after them, so the list stays positional.
    """
    if "Metadata/project_settings.config" not in zf.namelist():
        return []
    try:
        proj = json.loads(zf.read("Metadata/project_settings.config").decode())
    except (ValueError, OSError):
        return []
    if not isinstance(proj, dict):
        return []
    types_arr = proj.get("filament_type") or []
    colors_arr = proj.get("filament_colour") or []
    slot_count = max(
        len(types_arr) if isinstance(types_arr, list) else 0, len(colors_arr) if isinstance(colors_arr, list) else 0
    )
    mixed = proj.get("filament_is_mixed")
    mixed = mixed if isinstance(mixed, list) else []
    out: list[dict] = []
    for i in range(slot_count):
        # A mixed slot (#3919) is printed from physical slots; nothing is loaded for it.
        if i < len(mixed) and str(mixed[i]) == "1":
            continue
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


def expand_to_project_slots(zf: zipfile.ZipFile, used: list[dict]) -> list[dict]:
    """Widen a used-only filament list to one entry per project slot.

    ``used`` is the slice_info-derived list: only the slots whose G-code
    actually consumed filament, each carrying real usage figures. That is the
    right answer for print-time AMS matching, and the wrong one for the slice
    modal, because the list the modal builds is **positional** — index 0 is
    slot 1 all the way down to the ``filament_N.json`` parts handed to the CLI.
    A source whose only used slot is 4 therefore produced a single dropdown
    whose pick the CLI bound to slot 1, leaving slot 4 — the one the model
    prints with — on whatever the source had baked in (#2712).

    Returns the project's slots in slot order, each flagged ``used_in_plate``.
    Rows present in ``used`` are kept whole, so their usage figures, resolved
    type/colour and ``tray_info_idx`` survive; the rest come from the project
    configuration with zero usage. A used slot beyond the project's slot count
    is appended rather than dropped — the caller asked for a superset, and
    silently losing the one slot that prints would be the original bug again.

    ``used`` is returned unchanged when the file carries no project settings
    to widen against: a narrower-than-ideal list still prints correctly, an
    invented one might not.
    """
    project = extract_project_filaments_from_3mf(zf)
    if not project:
        return used

    by_slot = {f["slot_id"]: f for f in used}
    out: list[dict] = []
    for slot in project:
        known = by_slot.pop(slot["slot_id"], None)
        if known is not None:
            known["used_in_plate"] = True
            out.append(known)
        else:
            slot["used_in_plate"] = False
            out.append(slot)
    # Anything slice_info reported that the project doesn't declare.
    for leftover in by_slot.values():
        leftover["used_in_plate"] = True
        out.append(leftover)
    out.sort(key=lambda f: f["slot_id"])
    return out


# BambuStudio serialises bool config options as string "1"/"0" in
# project_settings.config, but forks / older versions occasionally write real
# booleans or ints — accept anything that isn't unambiguously falsy. A missing
# key counts as off: a 3MF that never declares `enable_support` gives us no
# support intent to act on.
_SUPPORTS_DISABLED_VALUES = (False, 0, "0", "false", "False", "", None)


def supports_enabled_in_config(cfg: dict[str, object]) -> bool:
    """Whether a 3MF's ``project_settings.config`` has supports switched on.

    Shared by the callers that read support intent out of a source file so
    they agree on what "on" means: the slot extractor below and the slice
    route's process-preset support carry-over (#1881 / #2820).
    """
    return cfg.get("enable_support") not in _SUPPORTS_DISABLED_VALUES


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
        cfg = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return set()
    if not isinstance(cfg, dict):
        return set()
    return process_slots_in_config(cfg)


# Process keys whose value names a filament slot (1..N, 0 = "the object's own
# filament"). The support pair only counts while supports are on; the region
# pickers (walls, surfaces, infill) count whenever they name a slot (#3736).
SUPPORT_SLOT_KEYS = ("support_filament", "support_interface_filament")
REGION_SLOT_KEYS = (
    "outer_wall_filament_id",
    "inner_wall_filament_id",
    "top_surface_filament_id",
    "bottom_surface_filament_id",
    "internal_solid_filament_id",
    "sparse_infill_filament_id",
)


def process_slots_in_config(cfg: dict[str, object]) -> set[int]:
    """The slots a set of process settings prints with beyond the object geometry.

    Support / support-interface slots while supports are on, and the slots
    the region pickers name (walls, surfaces, infill). Read from a 3MF's
    ``project_settings.config`` above, and by the slice route from the
    settings the slice really runs with (#3736): a slot picked in the slice
    dialog lives only there.
    """
    # A preset JSON may carry a value as a one-element list.
    cfg = {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in cfg.items()}
    keys = REGION_SLOT_KEYS + (SUPPORT_SLOT_KEYS if supports_enabled_in_config(cfg) else ())
    out: set[int] = set()
    for key in keys:
        raw = cfg.get(key)
        if not isinstance(raw, (int, str)):
            continue
        try:
            slot = int(raw)
        except (ValueError, TypeError):
            continue
        # Slot 0 means "same as model" — no dedicated slot to preserve.
        if slot > 0:
            out.add(slot)
    return out


_PAINT_COLOR_ATTR_RE = re.compile(rb'paint_color="([0-9A-Fa-f]+)"')
# The tags and attributes Pass 2 of extract_plate_extruder_set_from_3mf reads
# out of 3D/3dmodel.model, with or without a namespace prefix (``p:path``).
# ``component\b`` leaves ``<components>`` alone.
_MODEL_OBJECT_TAG_RE = re.compile(rb"<(?:[\w.-]+:)?object\b([^>]*)>")
_MODEL_COMPONENT_TAG_RE = re.compile(rb"<(?:[\w.-]+:)?component\b([^>]*)>")
_MODEL_ID_ATTR_RE = re.compile(rb'\sid="([^"]+)"')
_MODEL_PATH_ATTR_RE = re.compile(rb'\s(?:[\w.-]+:)?path="([^"]+)"')


def _painted_states(paint_color: bytes) -> set[int]:
    """Filament numbers a triangle's ``paint_color`` paints with (#3355).

    The string is the slicer's TriangleSelector tree, one hex digit per
    4-bit node, written last node first. Each node: bits 0-1 are the
    number of split sides; a split node (1-3) keeps the special side in bits
    2-3 and is followed by split + 1 children. A leaf keeps its state in bits
    2-3 (0 = unpainted, 1 or 2 = that filament); ``0b11`` there means the next
    node holds ``state - 3``, and a ``0xF`` in that one means one more holds
    ``state - 18``. Unpainted leaves print with the object's or part's own
    filament, which the caller already counts. Reading each digit as a
    filament number instead (extruder 1 is written ``4``, 2 ``8``, 3 ``0C``)
    left real colours out, and the slice then overwrote them.

    A string that ends early is malformed: what was read is kept.
    """
    nibbles = [int(chr(c), 16) for c in reversed(paint_color)]
    states: set[int] = set()
    pos = 0
    pending = 1  # nodes still to read
    try:
        while pending:
            pending -= 1
            code = nibbles[pos]
            pos += 1
            split_sides = code & 0b11
            if split_sides:
                pending += split_sides + 1
                continue
            if code & 0b1100 == 0b1100:
                low = nibbles[pos]
                pos += 1
                if low == 0b1111:
                    state = nibbles[pos] + 18
                    pos += 1
                else:
                    state = low + 3
            else:
                state = code >> 2
            if state:
                states.add(state)
    except IndexError:
        pass
    return states


def extract_plate_extruder_set_from_3mf(zf: zipfile.ZipFile, plate_id: int) -> set[int]:
    """Extruder/AMS slot indices (1-indexed) used by objects on ``plate_id``.

    Three sources are unioned because Bambu Studio splits per-object extruder
    info across THREE places depending on how the user assigned colours:

    1. ``model_settings.config`` — top-level ``<metadata key="extruder">``
       on each ``<object>`` (the "default extruder" for the whole object).
    2. ``model_settings.config`` — per-``<part>`` ``<metadata key="extruder">``
       overrides (used when the user split an object into multiple parts
       with distinct filaments).
    3. ``3D/Objects/object_*.model`` — ``paint_color`` attributes on
       individual ``<triangle>`` elements (used when the user "painted" a
       face with a different filament), decoded by :func:`_painted_states`.
       An object whose mesh is inline in ``3D/3dmodel.model`` keeps them
       there instead (#3792).
       Every painted leaf counts, however small: the slicer prints it with
       that filament, so the slot is used.

    Without (3) the painted-face data is invisible: model_settings says
    every object on a multi-color plate uses extruder 1 by default but the
    actual print uses 3, 4, 12 etc. via face paint, so the SliceModal would
    render only one filament dropdown for what's clearly a multi-colour
    print (#1150 follow-up).
    """
    if MODEL_SETTINGS_PATH not in zf.namelist():
        return set()
    try:
        root = read_model_settings(zf)
    except (ET.ParseError, OSError):
        return set()

    # Pass 1: object → set of extruders from XML metadata (sources 1 + 2)
    # plus the per-object .model file path so we can later scan source 3.
    object_extruders: dict[str, set[int]] = {}
    object_model_paths: dict[str, list[str]] = {}
    for obj_elem in root.findall(".//object"):
        obj_id = obj_elem.get("id")
        if not obj_id:
            continue
        extruders: set[int] = set()
        top = obj_elem.find("metadata[@key='extruder']")
        if top is not None:
            try:
                v = int(top.get("value", "0"))
                if v > 0:
                    extruders.add(v)
            except (ValueError, TypeError):
                pass
        for part_elem in obj_elem.findall(".//part"):
            part_ext = part_elem.find("metadata[@key='extruder']")
            if part_ext is None:
                continue
            try:
                v = int(part_ext.get("value", "0"))
                if v > 0:
                    extruders.add(v)
            except (ValueError, TypeError):
                pass
        object_extruders[obj_id] = extruders

    # Pass 2: 3dmodel.model maps each <object id="N"> to its component
    # .model file path(s): Bambu wraps object IDs that match
    # model_settings.config IDs around <components><component
    # path="/3D/Objects/object_K.model" objectid="..." /></components>.
    # An object can carry its <mesh> inline here instead, and then its
    # paint is here too (#3792). Read as bytes with the same kind of
    # regex as Pass 3, never as a tree: for an inline mesh this entry is
    # the whole model, and decoding it and building an ElementTree took
    # about 18 times its size (1.9 GB for a 104 MB mesh).
    object_inline_paint: dict[str, set[int]] = {}
    if "3D/3dmodel.model" in zf.namelist():
        try:
            data = zf.read("3D/3dmodel.model")
        except OSError:
            data = b""  # No 3dmodel — paint scan just won't apply
        objects = list(_MODEL_OBJECT_TAG_RE.finditer(data))
        for index, obj_match in enumerate(objects):
            id_match = _MODEL_ID_ATTR_RE.search(obj_match.group(1))
            if not id_match:
                continue
            oid = id_match.group(1).decode(errors="ignore")
            # Objects are not nested in a 3MF: this one runs to the next.
            body_end = objects[index + 1].start() if index + 1 < len(objects) else len(data)
            paths = []
            for comp in _MODEL_COMPONENT_TAG_RE.finditer(data, obj_match.end(), body_end):
                path_match = _MODEL_PATH_ATTR_RE.search(comp.group(1))
                if path_match:
                    paths.append(path_match.group(1).decode(errors="ignore").lstrip("/"))
            if paths:
                object_model_paths[oid] = paths
            painted: set[int] = set()
            # Whole-triangle paints repeat: decode each string once.
            for paint in {m.group(1) for m in _PAINT_COLOR_ATTR_RE.finditer(data, obj_match.end(), body_end)}:
                painted |= _painted_states(paint)
            if painted:
                object_inline_paint[oid] = painted

    # Pass 3: scan paint_color attrs in each per-object .model file. Cache
    # by file path because two objects often share the same component tree.
    paint_cache: dict[str, set[int]] = {}

    def _scan_paint(path: str) -> set[int]:
        if path in paint_cache:
            return paint_cache[path]
        out: set[int] = set()
        if path not in zf.namelist():
            paint_cache[path] = out
            return out
        try:
            data = zf.read(path)
        except OSError:
            paint_cache[path] = out
            return out
        # Whole-triangle paints repeat ("4", "8", ...): decode each string once.
        for paint in {match.group(1) for match in _PAINT_COLOR_ATTR_RE.finditer(data)}:
            out |= _painted_states(paint)
        paint_cache[path] = out
        return out

    # Walk plates — collect extruders for objects on the requested plate.
    used: set[int] = set()
    for plate_elem in root.findall(".//plate"):
        plater_id = None
        for meta in plate_elem.findall("metadata"):
            if meta.get("key") == "plater_id":
                try:
                    plater_id = int(meta.get("value", ""))
                except (ValueError, TypeError):
                    pass
                break
        if plater_id != plate_id:
            continue
        for inst in plate_elem.findall("model_instance"):
            for inst_meta in inst.findall("metadata"):
                if inst_meta.get("key") != "object_id":
                    continue
                obj_id = inst_meta.get("value")
                if not obj_id:
                    continue
                used.update(object_extruders.get(obj_id, set()))
                used.update(object_inline_paint.get(obj_id, set()))
                for path in object_model_paths.get(obj_id, []):
                    used.update(_scan_paint(path))
        break
    return used


# Keys in ``Metadata/project_settings.config`` that Bambu Studio writes an
# "inherit / unset" marker into, mapped to the marker it uses for that key.
# The slicer CLI's ``StaticPrintConfig`` validator runs against the embedded
# settings *before* ``--load-settings`` overrides apply, so a marker the CLI's
# own range check rejects makes it exit non-zero before our profile triplet is
# ever consulted.
#
# There are two markers because there are two conventions, and which one a
# given CLI rejects depends on the build:
#
#   "-1" -- inherit from the parent process preset (#1201, MakerWorld P2S
#   3MFs). ``raft_first_layer_expansion`` and ``tree_support_wall_count`` are
#   min 0 in every OrcaSlicer to date, so those still fail on the current
#   sidecar; ``prime_tower_brim_width`` gained min -1 in Orca 2.4.2 and now
#   passes there, but not on older builds.
#
#   "0" -- "use the active object/part filament", the default Bambu Studio
#   writes for the three feature-filament indices (#3030). Bambu Studio and
#   OrcaSlicer 2.4.0+ both define these min 0, so 0 is legal there; OrcaSlicer
#   2.3.x and earlier still used the 1-based scheme (min 1, default 1) and
#   reject it with ``0 not in range [1.000000,...]``. Sidecar images are
#   version-tagged, so an install can be pinned to one of those.
#
# Removing the key rather than rewriting it is what makes this safe on every
# build: the CLI then falls back to its own compiled default, which is 0 on
# the builds where 0 was legal (so nothing changes) and 1 on the older ones,
# which is what "the active filament" means under that scheme.
#
# Allowlisted (rather than "strip every marker-shaped value") because some
# fields legitimately take the marker value -- z_offset, translations, and any
# feature index a user really did set to a first filament -- and a blanket
# strip would silently corrupt those.
#
# Add new entries as reports surface: the slicer names the offending field
# directly, e.g. ``<field>: <value> not in range [...]``.
PROJECT_SETTINGS_SENTINELS: dict[str, str] = {
    # Reported in #1201 (MakerWorld P2S 3MFs).
    "raft_first_layer_expansion": "-1",
    "tree_support_wall_count": "-1",
    # Known sentinel case from earlier reports, cited in #1201.
    "prime_tower_brim_width": "-1",
    # Reported in #3030 (MakerWorld 3MF, OrcaSlicer sidecar).
    "wall_filament": "0",
    "sparse_infill_filament": "0",
    "solid_infill_filament": "0",
}

PROJECT_SETTINGS_PATH = "Metadata/project_settings.config"


def _is_sentinel(value: object, sentinel: str) -> bool:
    """Does ``value`` carry ``sentinel``, whether stored as text or a number?

    Bambu Studio writes every ``project_settings.config`` value as a string,
    but a 3MF that has been round-tripped through another tool can carry the
    same field as a JSON number. ``bool`` is excluded explicitly: it is an
    ``int`` subclass in Python, and ``str(False)`` would otherwise never match
    anyway -- the exclusion is there so a future numeric sentinel like ``0``
    cannot be matched by ``False``.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, (str, int)):
        return str(value) == sentinel
    return False


MODEL_SETTINGS_PATH = "Metadata/model_settings.config"

# One ``<metadata key=".." value=".."/>`` line of a model_settings.config, its
# value taken greedily up to the line's closing ``"/>``. Bambu Studio writes
# each on a line of its own.
_METADATA_VALUE_LINE = re.compile(rb'^(\s*<metadata key="[^"]*" value=")(.*)("\s*/>\s*)$')


def repair_model_settings_xml(data: bytes) -> bytes:
    """A ``model_settings.config`` with the quotes inside its values escaped (#3898).

    Bambu Studio's command-line slicer, given settings files, copies the
    process settings onto every object and writes a list value with its own
    quotes unescaped: ``value=""Bambu Lab H3C 0.4 nozzle""`` (upstream
    BambuStudio#9699). The XML then does not parse: Bambu Studio and its
    slicer refuse the file, and Bambuddy's own readers lose the plate and
    object names. Each such value gets its inner ``"`` written as ``&quot;``,
    which is what the value means.

    Returns ``data`` unchanged when it parses already, or when the repair
    would not make it parse.
    """
    try:
        ET.fromstring(data)
        return data
    except ET.ParseError:
        pass
    lines = data.split(b"\n")
    repaired_lines = 0
    for index, line in enumerate(lines):
        match = _METADATA_VALUE_LINE.match(line)
        if match and b'"' in match.group(2):
            lines[index] = match.group(1) + match.group(2).replace(b'"', b"&quot;") + match.group(3)
            repaired_lines += 1
    if not repaired_lines:
        return data
    repaired = b"\n".join(lines)
    try:
        ET.fromstring(repaired)
    except ET.ParseError:
        return data
    logger.info("model_settings.config: escaped the quotes in %d value(s) the slicer wrote unescaped", repaired_lines)
    return repaired


def read_model_settings(zf: zipfile.ZipFile) -> XmlElement:
    """A 3MF's ``model_settings.config``, parsed through :func:`repair_model_settings_xml`.

    Raises ``KeyError`` when the archive has none, and ``ParseError`` when it
    does not parse even after the repair.
    """
    return ET.fromstring(repair_model_settings_xml(zf.read(MODEL_SETTINGS_PATH)))


_PLATE_FILE_RE = re.compile(r"^Metadata/plate_(\d+)\.(gcode|json|png)$")


def plate_indices_in_3mf(zf: zipfile.ZipFile, namelist: list[str]) -> list[int]:
    """The plate numbers a 3MF holds, sorted.

    A sliced file names its plates by ``Metadata/plate_N.gcode``. Without
    G-code, the plate JSON and PNG files a slicer writes on save name them.
    A 3MF that has neither still lists its plates in ``model_settings.config``
    (#4126); a plate there counts only when an object is placed on it, since
    an empty plate cannot be sliced.
    """
    by_kind: dict[str, set[int]] = {"gcode": set(), "json": set(), "png": set()}
    for name in namelist:
        match = _PLATE_FILE_RE.match(name)
        if match:
            by_kind[match.group(2)].add(int(match.group(1)))
    if by_kind["gcode"]:
        return sorted(by_kind["gcode"])
    if by_kind["json"] or by_kind["png"]:
        return sorted(by_kind["json"] | by_kind["png"])
    if MODEL_SETTINGS_PATH not in namelist:
        return []
    try:
        root = read_model_settings(zf)
    except Exception:
        return []  # A malformed config names no plates
    indices: set[int] = set()
    for plate_elem in root.findall(".//plate"):
        if plate_elem.find("model_instance") is None:
            continue
        for meta in plate_elem.findall("metadata"):
            if meta.get("key") == "plater_id":
                try:
                    indices.add(int(meta.get("value", "")))
                except ValueError:
                    pass  # A non-numeric plater_id names no plate
    return sorted(indices)


def repair_3mf_model_settings(zip_bytes: bytes) -> bytes:
    """``zip_bytes`` with its ``model_settings.config`` repaired (:func:`repair_model_settings_xml`).

    Every other entry is kept byte for byte. Returns the input unchanged when
    nothing needs repairing, and for anything that is not a readable zip.
    """
    from io import BytesIO

    try:
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zin:
            if MODEL_SETTINGS_PATH not in zin.namelist():
                return zip_bytes
            original = zin.read(MODEL_SETTINGS_PATH)
            repaired = repair_model_settings_xml(original)
            if repaired is original:
                return zip_bytes
            dst = BytesIO()
            with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    zout.writestr(item, repaired if item.filename == MODEL_SETTINGS_PATH else zin.read(item.filename))
            return dst.getvalue()
    except (zipfile.BadZipFile, OSError):
        return zip_bytes


def sanitize_project_settings_sentinels(zip_bytes: bytes) -> bytes:
    """Strip inherit/unset sentinels from a 3MF's ``project_settings.config``
    so the slicer CLI's range validator accepts the file (#1201, #3030).

    Removes only allowlisted keys (see ``PROJECT_SETTINGS_SENTINELS``) and only
    when the value is exactly that key's sentinel. The rest of the config --
    and every other entry in the zip -- is preserved byte-for-byte. Unlike a
    whole-file strip this leaves ``StaticPrintConfig`` initialisation intact:
    the file is still present, still parses, and the slicer falls back to the
    supplied ``--load-settings`` value, or to its own default, for the removed
    key.

    Returns the original bytes unchanged when no sanitisation is needed (input
    isn't a valid zip, no ``project_settings.config``, no allowlisted sentinels
    present, or any other parse failure) so the caller can pass the result on
    without further checks.
    """
    from io import BytesIO

    try:
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zin:
            if PROJECT_SETTINGS_PATH not in zin.namelist():
                return zip_bytes
            try:
                config = json.loads(zin.read(PROJECT_SETTINGS_PATH).decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return zip_bytes
            if not isinstance(config, dict):
                return zip_bytes
            removed = {
                key: sentinel
                for key, sentinel in PROJECT_SETTINGS_SENTINELS.items()
                if _is_sentinel(config.get(key), sentinel)
            }
            if not removed:
                return zip_bytes
            for key in removed:
                config.pop(key, None)
            patched = json.dumps(config)
            logger.info(
                "3MF sanitiser: removed inherit sentinels %s - slicer will use its defaults for those keys",
                sorted(f"{key}={sentinel}" for key, sentinel in removed.items()),
            )
            dst = BytesIO()
            with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename == PROJECT_SETTINGS_PATH:
                        zout.writestr(item, patched)
                    else:
                        zout.writestr(item, zin.read(item.filename))
            return dst.getvalue()
    except (zipfile.BadZipFile, OSError):
        return zip_bytes


def printed_3mf_without_model(model_bytes: bytes) -> bool:
    """Whether ``model_bytes`` is a sliced 3MF that carries no 3D model (#4065).

    A print file saved by Bambu Studio or downloaded from a printer keeps the
    plate G-code but empties ``3D/3dmodel.model`` (no objects, an empty
    ``<build/>``). The slicer reports such a file as "empty", so it cannot be
    sliced again; only the original project file can. False for anything that
    is not a sliced 3MF, or that still has a mesh in any model part.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(model_bytes)) as zf:
            names = zf.namelist()
            if not names_carry_gcode(names):
                return False
            # The same mesh test as the archive capabilities' ``has_model``,
            # which the Slice dialog reads to say so before anything is sent.
            return not any(
                b"<mesh" in data or b"<vertex" in data for data in (zf.read(n) for n in names if n.endswith(".model"))
            )
    except (zipfile.BadZipFile, OSError, KeyError):
        return False


PRINTED_3MF_WITHOUT_MODEL_DETAIL = (
    "This file is a print file without a 3D model: the slicer that made it kept only the G-code. "
    "It cannot be sliced again. Slice the original project file instead."
)
PRINTED_ARCHIVE_WITHOUT_MODEL_DETAIL = (
    "This archive has only the printed file, which has no 3D model: the slicer that made it kept only the "
    "G-code. Attach the original project file with Upload Source 3MF, then slice again."
)
