"""Mixed filaments in the 3MF sent to the slicer (#3919).

The Slice dialog lets the user tune a mix of a Bambu Studio color-mixing project
for one slice: a plain mix's sub-layer ratios, or a gradient mix's range. The
edit goes into ``Metadata/project_settings.config`` of the copy that is sent to
the slicer; the library file or archive is never touched.

Validation follows Bambu Studio's own (``FilamentMixer.cpp``,
``try_parse_mixed_ratios_strict`` and ``validate_gradient_range_strict``): one
positive share per component, and a gradient range of two values in (0, 1).
The shares must also add up to 1, as Studio's dialog keeps them.
"""

from __future__ import annotations

import json
import zipfile
import zlib
from io import BytesIO

from backend.app.schemas.slicer import MixedEdit
from backend.app.services.slicer_3mf_pad import PROJECT_CONFIG_PATH

_UNREADABLE_ZIP = (zipfile.BadZipFile, OSError, UnicodeDecodeError, zlib.error, NotImplementedError, RuntimeError)


class MixedEditError(ValueError):
    """A mixed edit that does not fit the project it is applied to."""


def _read_config(model_bytes: bytes) -> dict | None:
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as archive:
            config = json.loads(archive.read(PROJECT_CONFIG_PATH))
    except (KeyError, ValueError, *_UNREADABLE_ZIP):
        return None
    return config if isinstance(config, dict) else None


def _slot_value(config: dict, key: str, slot_id: int) -> str:
    values = config.get(key)
    if not isinstance(values, list) or not 0 < slot_id <= len(values):
        return ""
    return str(values[slot_id - 1])


def _set_slot_value(config: dict, key: str, slot_id: int, value: str) -> None:
    values = config.get(key)
    if not isinstance(values, list) or len(values) < slot_id:
        raise MixedEditError(f"Mixed filament {slot_id}: the project has no {key} entry for it")
    values[slot_id - 1] = value


def _join(values) -> str:
    return ",".join(f"{value:.4f}" for value in values)


def has_mixed_slots(model_bytes: bytes) -> bool:
    """Whether the 3MF's project defines any mixed filament."""
    config = _read_config(model_bytes)
    flags = config.get("filament_is_mixed") if config else None
    return isinstance(flags, list) and any(str(flag) == "1" for flag in flags)


def _apply(config: dict, edit: MixedEdit) -> None:
    slot = edit.slot_id
    if _slot_value(config, "filament_is_mixed", slot) != "1":
        raise MixedEditError(f"Filament {slot} is not a mixed filament in this project")
    gradient = _slot_value(config, "filament_mixed_gradient", slot) == "1"

    if edit.ratios is not None:
        if gradient:
            raise MixedEditError(f"Mixed filament {slot} is a gradient: change its range, not its ratios")
        components = [part for part in _slot_value(config, "filament_mixed_components", slot).split(",") if part]
        if len(edit.ratios) != len(components):
            raise MixedEditError(
                f"Mixed filament {slot} has {len(components)} components, got {len(edit.ratios)} ratios"
            )
        if any(not ratio > 0 for ratio in edit.ratios):
            raise MixedEditError(f"Mixed filament {slot}: every share must be above 0")
        if abs(sum(edit.ratios) - 1) > 0.001:
            raise MixedEditError(f"Mixed filament {slot}: the shares must add up to 1")
        _set_slot_value(config, "filament_mixed_sublayer_ratios", slot, _join(edit.ratios))
    else:
        # The schema holds exactly one of ratios and gradient_range.
        ends = edit.gradient_range or ()
        if not gradient:
            raise MixedEditError(f"Mixed filament {slot} is not a gradient")
        if any(not 0 < end < 1 for end in ends):
            raise MixedEditError(f"Mixed filament {slot}: both ends of a gradient must be between 0 and 1")
        _set_slot_value(config, "filament_mixed_gradient_range", slot, _join(ends))

    _set_slot_value(config, "filament_colour", slot, edit.color)


def apply_mixed_edits(model_bytes: bytes, edits: list[MixedEdit]) -> bytes:
    """*model_bytes* with *edits* written into its project settings.

    Returns the same object when there is nothing to apply. Every other archive
    entry keeps its bytes, order and compression. Raises :class:`MixedEditError`
    for an edit that does not fit the project (a slot that is not a mix, the
    wrong number of shares, ...), and for a file without project settings.
    """
    if not edits:
        return model_bytes
    config = _read_config(model_bytes)
    if config is None:
        raise MixedEditError(f"Filament {edits[0].slot_id} is not a mixed filament in this project")
    for edit in edits:
        _apply(config, edit)

    out = BytesIO()
    with zipfile.ZipFile(BytesIO(model_bytes)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == PROJECT_CONFIG_PATH:
                data = json.dumps(config, indent=4, ensure_ascii=False).encode()
            target.writestr(info, data)
    return out.getvalue()
