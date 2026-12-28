"""Mixed filament slots in 3MFs sliced by Bambu Studio (#3901).

Bambu Studio 02.09.02.62 added color mixing for the P3C and H3C: a project can
define "mixed" virtual filament slots that the slicer prints by alternating thin
sub-layers of two or more physical filaments (a CMYKW kit). A mix is a slot
number in the project like any other, but nothing is ever loaded for it.

In a sliced file:

- ``Metadata/slice_info.config`` lists, per ``<plate>``, the physical slots as
  ``<filament>`` and every mix that plate prints as
  ``<mixed_filament id type color components>`` (``components`` are 1-based
  physical slots, e.g. ``"2,3"``). There are no ratios here.
- ``Metadata/project_settings.config`` holds the recipe per project slot
  (index = slot - 1): ``filament_mixed_sublayer_ratios`` (``"0.3500,0.6500"``),
  ``filament_mixed_gradient`` (``"1"`` for a gradient along Z) and
  ``filament_mixed_gradient_range`` (the first component's ratio at the bottom
  and the top, ``"0.9000,0.1000"``).

Mixes are deliberately kept apart from the ``filaments`` lists the rest of
Bambuddy works from: a mix is never a slot to fill, match or charge.
"""

from __future__ import annotations

import json
import logging
import zipfile
from collections.abc import Callable
from xml.etree.ElementTree import Element as XmlElement

import defusedxml.ElementTree as ET

logger = logging.getLogger(__name__)

_SLICE_INFO = "Metadata/slice_info.config"
_PROJECT_SETTINGS = "Metadata/project_settings.config"

# Bambu Studio's MAX_PHYSICAL_FILAMENT_COUNT. An H3C or H2D hangs at the start of
# a print with a longer mapping (#4089).
MAX_AMS_MAPPING_LENGTH = 32


# Reading a member can fail in more ways than a missing file: a corrupt deflate
# stream (zlib.error), an encrypted member (RuntimeError), an unsupported
# compression (NotImplementedError), or XML defusedxml refuses (EntitiesForbidden,
# a ValueError). The dispatcher reads these on its way to the printer, so every
# failure means "no mixes", never an exception.


def _read_slice_info(zf: zipfile.ZipFile) -> XmlElement | None:
    try:
        return ET.fromstring(zf.read(_SLICE_INFO).decode())
    except Exception:
        return None


def _read_project_settings(zf: zipfile.ZipFile) -> dict:
    try:
        data = json.loads(zf.read(_PROJECT_SETTINGS).decode())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _plate_index(plate: XmlElement) -> int | None:
    for metadata in plate.findall("metadata"):
        if metadata.get("key") == "index":
            try:
                return int(metadata.get("value") or "")
            except ValueError:
                return None
    return None


def _per_slot(project: dict, key: str, slot_id: int) -> str:
    values = project.get(key)
    if not isinstance(values, list) or not 0 < slot_id <= len(values):
        return ""
    value = values[slot_id - 1]
    return value if isinstance(value, str) else ""


def _floats(text: str) -> list[float] | None:
    try:
        return [float(part) for part in text.split(",")] if text.strip() else None
    except ValueError:
        return None


def _ints(text: str | None) -> list[int] | None:
    try:
        return [int(part) for part in (text or "").split(",")] if (text or "").strip() else None
    except ValueError:
        return None


def _recipe(project: dict, slot_id: int, components: list[int]) -> tuple[list[float], dict | None]:
    ratios = _floats(_per_slot(project, "filament_mixed_sublayer_ratios", slot_id))
    gradient = None
    if _per_slot(project, "filament_mixed_gradient", slot_id) == "1":
        span = _floats(_per_slot(project, "filament_mixed_gradient_range", slot_id))
        if span is not None and len(span) == 2:
            gradient = {"start": span[0], "end": span[1]}
    return (ratios if ratios is not None and len(ratios) == len(components) else []), gradient


def mixed_slot_ids(zf: zipfile.ZipFile) -> set[int]:
    """Project slots that are mixes (``filament_is_mixed == "1"``); empty without project settings."""
    flags = _read_project_settings(zf).get("filament_is_mixed")
    if not isinstance(flags, list):
        return set()
    return {i + 1 for i, flag in enumerate(flags) if str(flag) == "1"}


def project_mixed_filaments(zf: zipfile.ZipFile, used_slots: set[int] | None = None) -> list[dict]:
    """The mixes a project defines, from ``project_settings.config`` (#3919).

    For a project Bambu Studio has not sliced, which has no ``<mixed_filament>``
    entries. Same entry shape as :func:`extract_mixed_filaments_from_3mf`. The
    project does not say which plate prints which mix: pass the plate's
    ``used_slots`` (``plate_used_slots``) to keep only those; None keeps every
    mix. Only for unsliced files: a sliced plate lists exactly the mixes it
    prints, and one that lists none prints none.
    """
    project = _read_project_settings(zf)
    out: list[dict] = []
    for slot_id in sorted(mixed_slot_ids(zf)):
        if used_slots is not None and slot_id not in used_slots:
            continue
        components = _ints(_per_slot(project, "filament_mixed_components", slot_id))
        if not components:
            continue
        ratios, gradient = _recipe(project, slot_id, components)
        out.append(
            {
                "slot_id": slot_id,
                "type": _per_slot(project, "filament_type", slot_id),
                "color": _per_slot(project, "filament_colour", slot_id),
                "components": components,
                "ratios": ratios,
                "gradient": gradient,
            }
        )
    return out


def with_mix_components(used: set[int], mixes: list[dict]) -> set[int]:
    """``used`` plus the physical components of every mix in it: a plate that prints a
    mix of Cyan and Magenta uses both spools even when no object is assigned to them."""
    out = set(used)
    for mix in mixes:
        if mix["slot_id"] in used:
            out.update(mix["components"])
    return out


def extract_mixed_filaments_from_3mf(zf: zipfile.ZipFile, plate_id: int | None = None) -> list[dict]:
    """The mixed slots a plate prints, sorted by slot.

    Each entry is ``{slot_id, type, color, components, ratios, gradient}``:
    ``components`` are 1-based physical slots in file order, ``ratios`` one per
    component (``[]`` when the project settings don't give a usable set), and
    ``gradient`` ``{"start", "end"}`` for the first component, or None.

    ``plate_id=None`` gives every mix on any plate (first occurrence wins). A
    ``plate_id`` no plate carries gives ``[]``: unlike the physical-slot readers,
    this does not fall back to every plate, because a mix listed for the wrong
    plate would claim a color that plate never prints.

    An unsliced project has no ``<mixed_filament>``: see
    :func:`project_mixed_filaments`.

    Never raises; a malformed entry is skipped and an unreadable file gives ``[]``.
    """
    root = _read_slice_info(zf)
    if root is None:
        return []

    plates = root.findall(".//plate")
    if plate_id is not None:
        plates = [plate for plate in plates if _plate_index(plate) == plate_id]

    project = _read_project_settings(zf)
    by_slot: dict[int, dict] = {}
    for plate in plates:
        for entry in plate.findall("mixed_filament"):
            try:
                slot_id = int(entry.get("id") or "")
            except ValueError:
                continue
            components = _ints(entry.get("components"))
            if slot_id in by_slot or not components:
                continue

            ratios, gradient = _recipe(project, slot_id, components)
            by_slot[slot_id] = {
                "slot_id": slot_id,
                "type": entry.get("type") or "",
                "color": entry.get("color") or "",
                "components": components,
                "ratios": ratios,
                "gradient": gradient,
            }
    return [by_slot[slot] for slot in sorted(by_slot)]


def project_slot_count(zf: zipfile.ZipFile) -> int | None:
    """How many filament slots the project has, physical and mixed together.

    Bambu Studio's print command carries one mapping entry per project slot, up to 32.
    Read from ``filament_colour`` (one color per slot), else from the length of
    the first plate's ``filament_maps``; None when the file gives neither.
    """
    colours = _read_project_settings(zf).get("filament_colour")
    if isinstance(colours, list) and colours:
        return len(colours)

    root = _read_slice_info(zf)
    if root is not None:
        for metadata in root.iter("metadata"):
            if metadata.get("key") == "filament_maps":
                values = (metadata.get("value") or "").split()
                if values:
                    return len(values)
    return None


def pad_mapping_for_mixed_slots(mapping: list, slot_count: int) -> list:
    """Extend a flat AMS mapping with -1 up to ``slot_count``, at most 32 entries.

    Bambu Studio sends -1 for every mixed slot (captured from a P3C print, 31
    entries for 5 physical slots and 26 mixes), and the MQTT command builder
    turns each -1 into ``{ams_id: 255, slot_id: 255}``, as Studio does.
    A longer mapping is cut to 32 only if every entry after that is -1 (#4089).
    """
    if len(mapping) > MAX_AMS_MAPPING_LENGTH and all(slot == -1 for slot in mapping[MAX_AMS_MAPPING_LENGTH:]):
        return mapping[:MAX_AMS_MAPPING_LENGTH]
    target = min(slot_count, MAX_AMS_MAPPING_LENGTH)
    if len(mapping) >= target:
        return mapping
    return [*mapping, *([-1] * (target - len(mapping)))]


def _is_sliced(zf: zipfile.ZipFile) -> bool:
    return any(name.startswith("Metadata/plate_") and name.endswith(".gcode") for name in zf.namelist())


def plate_mixed_filaments(
    zf: zipfile.ZipFile, model_bytes: Callable[[], bytes | None], plate_id: int | None
) -> list[dict]:
    """The mixes ``plate_id`` prints, for a sliced file or an unsliced project (#3919).

    A sliced file lists them per plate in ``slice_info.config``. An unsliced
    project only defines them; the plate's objects say which it uses
    (``plate_used_slots`` on the whole file), and without that every mix counts.
    ``model_bytes`` reads the whole file, so it is called only for an unsliced
    project that has mixes.
    """
    if _is_sliced(zf):
        return extract_mixed_filaments_from_3mf(zf, plate_id=plate_id)
    if not mixed_slot_ids(zf):
        return []
    from backend.app.services.slicer_3mf_convert import plate_used_slots

    data = model_bytes()
    used = plate_used_slots(data, plate_id) if data is not None else None
    return project_mixed_filaments(zf, used)


def mark_used_through_mixes(
    zf: zipfile.ZipFile, filaments: list[dict], used_slot_ids: set[int], mixed_filaments: list[dict]
) -> list[dict]:
    """Flag ``used_in_plate`` on an unsliced project's physical rows and return its plate's mixes.

    ``used_slot_ids`` are the slots the plate prints with (mixes included); empty
    means unknown, and every row counts as used. ``mixed_filaments`` already read
    from the file win; otherwise the project's own mixes, limited to the used ones.
    A physical slot is used when the plate prints it directly or through a used mix.
    """
    mixes = mixed_filaments or project_mixed_filaments(zf, used_slot_ids or None)
    used = with_mix_components(used_slot_ids, mixes)
    for filament in filaments:
        filament["used_in_plate"] = not used_slot_ids or filament["slot_id"] in used
    return mixes


def has_layer_height_profile(zf: zipfile.ZipFile) -> bool:
    """Whether the project has a variable layer height profile (Bambu Studio writes
    ``Metadata/layer_heights_profile.txt`` only when one is set)."""
    try:
        return bool(zf.read("Metadata/layer_heights_profile.txt").strip())
    except Exception:
        return False
