"""Add a filament to a Bambu Studio mixed-color project (#3919).

Bambu Studio keeps a project's physical filament slots at 1..N and its mixed
ones after them (``FilamentRemapper.cpp``: "physical filaments must occupy
contiguous leading slots before mixed filaments"), and a mix's components are
always physical slots. Appending an added filament after the mixes, as
``pad_project_filaments`` does for other projects (#3826), would break that.
The added filament goes in at N+1 instead and every mix moves up.

That renumbering has to reach every object, part and painted triangle on a mix
slot, so it is left to the slicer's own remap mode
(``--old-to-new-filament-map``), run through the sidecar without slicing.
Bambuddy builds the remap's input here and repairs what the remap gets wrong:
Bambu Studio 02.09.02.62 resets two per-slot settings for every slot and never
puts them back (``remap_project_filaments`` in ``FilamentRemapper.cpp``, checked
against a real remap of a 31-slot project):

- ``filament_mixed_gradient_per_part``: all ``0``, so a per-part gradient would
  run over the whole object instead;
- ``filament_colour_type``: ``2`` for every mix, where Studio's own slices keep
  ``1``.

Every other per-slot key came through the remap unchanged.
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import dataclass
from io import BytesIO

from backend.app.services.slicer_3mf_pad import _UNREADABLE_ZIP, PROJECT_CONFIG_PATH

# Restored from the source project at each slot's new position after a remap.
RESET_BY_REMAP = ("filament_mixed_gradient_per_part", "filament_colour_type")


@dataclass(frozen=True)
class FilamentRemap:
    """The slicer remap's input: ``old_to_new`` has one 1-based new slot per old
    slot, every other list one entry per new slot."""

    old_to_new: list[int]
    colours: list[str]
    is_mixed: list[bool]
    components: list[str]
    ratios: list[str]
    gradient: list[bool]
    gradient_range: list[str]
    gradient_curve: list[str]

    def as_sidecar_json(self) -> str:
        """The sidecar's ``filamentRemap`` form field."""
        return json.dumps(
            {
                "oldToNew": self.old_to_new,
                "colours": self.colours,
                "isMixed": self.is_mixed,
                "components": self.components,
                "ratios": self.ratios,
                "gradient": self.gradient,
                "gradientRange": self.gradient_range,
                "gradientCurve": self.gradient_curve,
            }
        )


def _read_config(model_bytes: bytes) -> dict | None:
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as archive:
            config = json.loads(archive.read(PROJECT_CONFIG_PATH))
    except (KeyError, ValueError, *_UNREADABLE_ZIP):
        return None
    return config if isinstance(config, dict) else None


def _per_slot(config: dict, key: str, count: int, fill: str = "") -> list[str]:
    values = config.get(key)
    values = [str(v) for v in values] if isinstance(values, list) else []
    return (values + [fill] * count)[:count]


def physical_slot_count(model_bytes: bytes) -> int | None:
    """How many physical filament slots the project has, or None without a readable config.

    Every slot of ``filament_settings_id`` that is not a mix.
    """
    config = _read_config(model_bytes)
    if config is None:
        return None
    ids = config.get("filament_settings_id")
    if not isinstance(ids, list):
        return None
    mixed = _per_slot(config, "filament_is_mixed", len(ids), "0")
    return sum(1 for flag in mixed if flag != "1")


def build_remap(model_bytes: bytes, added_colours: list[str]) -> FilamentRemap | None:
    """The remap that inserts ``added_colours`` as physical slots after the last
    physical one, or None when the project has no mixes (or no readable config).

    Components stay as they are: they point at physical slots, which keep their
    numbers. Mix edits already applied to *model_bytes* are carried.
    """
    config = _read_config(model_bytes)
    if config is None:
        return None
    colours = config.get("filament_colour")
    if not isinstance(colours, list) or not colours:
        return None
    count = len(colours)
    mixed = [flag == "1" for flag in _per_slot(config, "filament_is_mixed", count, "0")]
    if not any(mixed):
        return None
    physical = sum(1 for flag in mixed if not flag)
    extra = len(added_colours)

    def insert(values: list, new: list) -> list:
        return values[:physical] + new + values[physical:]

    return FilamentRemap(
        old_to_new=[slot + 1 if slot < physical else slot + 1 + extra for slot in range(count)],
        colours=insert([str(c) for c in colours], list(added_colours)),
        is_mixed=insert(mixed, [False] * extra),
        components=insert(_per_slot(config, "filament_mixed_components", count), [""] * extra),
        ratios=insert(_per_slot(config, "filament_mixed_sublayer_ratios", count), [""] * extra),
        gradient=insert([g == "1" for g in _per_slot(config, "filament_mixed_gradient", count, "0")], [False] * extra),
        gradient_range=insert(_per_slot(config, "filament_mixed_gradient_range", count), [""] * extra),
        gradient_curve=insert(_per_slot(config, "filament_mixed_gradient_curve", count), [""] * extra),
    )


def repair_after_remap(original: bytes, remapped: bytes, remap: FilamentRemap) -> bytes:
    """*remapped* with the settings the remap resets (:data:`RESET_BY_REMAP`) put
    back from *original*, each at its slot's new position. Added slots keep what
    the remap wrote. Other archive entries keep their bytes and order."""
    source = _read_config(original) or {}
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(remapped)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == PROJECT_CONFIG_PATH:
                config = json.loads(data)
                for key in RESET_BY_REMAP:
                    old = source.get(key)
                    new = config.get(key)
                    if not isinstance(old, list) or not isinstance(new, list):
                        continue
                    for old_slot, new_slot in enumerate(remap.old_to_new):
                        if old_slot < len(old) and new_slot - 1 < len(new):
                            new[new_slot - 1] = old[old_slot]
                data = json.dumps(config, indent=4, ensure_ascii=False).encode()
            dst.writestr(info, data)
    return out.getvalue()


def is_remap_result(data: bytes, expected_slots: int) -> bool:
    """Whether *data* is the sidecar's remapped, unsliced project: no G-code, and
    ``expected_slots`` colors. An older sidecar ignores the remap and slices."""
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            if any(name.endswith(".gcode") for name in archive.namelist()):
                return False
    except _UNREADABLE_ZIP:
        return False
    config = _read_config(data)
    colours = config.get("filament_colour") if config else None
    return isinstance(colours, list) and len(colours) == expected_slots
