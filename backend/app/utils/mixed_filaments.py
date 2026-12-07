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
from xml.etree.ElementTree import Element as XmlElement

import defusedxml.ElementTree as ET

logger = logging.getLogger(__name__)

_SLICE_INFO = "Metadata/slice_info.config"
_PROJECT_SETTINGS = "Metadata/project_settings.config"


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

            ratios = _floats(_per_slot(project, "filament_mixed_sublayer_ratios", slot_id))
            gradient = None
            if _per_slot(project, "filament_mixed_gradient", slot_id) == "1":
                span = _floats(_per_slot(project, "filament_mixed_gradient_range", slot_id))
                if span is not None and len(span) == 2:
                    gradient = {"start": span[0], "end": span[1]}

            by_slot[slot_id] = {
                "slot_id": slot_id,
                "type": entry.get("type") or "",
                "color": entry.get("color") or "",
                "components": components,
                "ratios": ratios if ratios is not None and len(ratios) == len(components) else [],
                "gradient": gradient,
            }
    return [by_slot[slot] for slot in sorted(by_slot)]


def project_slot_count(zf: zipfile.ZipFile) -> int | None:
    """How many filament slots the project has, physical and mixed together.

    Bambu Studio's print command carries one mapping entry per project slot.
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
    """Extend a flat AMS mapping with -1 up to ``slot_count``; never shorten it.

    Bambu Studio sends -1 for every mixed slot (captured from a P3C print, 31
    entries for 5 physical slots and 26 mixes), and the MQTT command builder
    turns each -1 into ``{ams_id: 255, slot_id: 255}``, as Studio does.
    """
    if len(mapping) >= slot_count:
        return mapping
    return [*mapping, *([-1] * (slot_count - len(mapping)))]
