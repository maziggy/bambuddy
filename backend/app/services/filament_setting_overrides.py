"""Apply the user's own filament-setting choices to an outgoing slice (#3878).

The filament counterpart of :mod:`process_overrides` and of the designer's
process settings in :mod:`design_settings`. A slice with presets takes every
filament value from the picked filament preset, so a filament no system preset
describes (a TPU that wants 260 °C, a flow ratio of 0.58 and no retraction)
could only be sliced right on the printer its 3MF was made for. The Slice
dialog can now set a handful of filament values per slot.

Two request fields, as on the process side:

* ``design_filament_setting_keys``: per slot, the settings to carry from the
  source 3MF's own filament in that slot. Like ``design_overrides``, only the
  keys are sent; the values are read from the file, and only keys the file
  lists as changed for that slot are honoured.
* ``filament_setting_overrides``: per slot, the values the user typed.

The picked preset is the base, the file's values sit on top of it, and a typed
value wins over both. The keys are a closed list (:data:`FILAMENT_SETTING_KEYS`)
with a range each; like ``process_overrides``, a key or value that does not fit
is dropped with a warning rather than failing the slice.

A filament preset holds a list per setting, one entry per nozzle variant on a
dual-nozzle printer. A typed value is written into every variant entry of that
slot's profile; a value carried from the file into the variant it belongs to,
matched by name, where the profile names its variants (see
:func:`_slot_entries`).
"""

from __future__ import annotations

import json
import logging
import math
import re
import zipfile
from collections.abc import Mapping, Sequence
from io import BytesIO
from typing import Any, NamedTuple

from backend.app.services.design_settings import _split_changed_keys
from backend.app.services.process_overrides import _KEY_RE, _normalise_scalar

logger = logging.getLogger(__name__)

_PROJECT_SETTINGS = "Metadata/project_settings.config"


class FilamentSettingSpec(NamedTuple):
    """The values one filament setting may take."""

    integer: bool
    minimum: float
    maximum: float
    # A value equal to the minimum is refused: a flow ratio or a volumetric
    # speed of 0 extrudes nothing, so it can only be a mistake.
    minimum_exclusive: bool = False


# The settings the Slice dialog edits per filament slot, in its display order.
# Temperatures are integers in both slicers' configs (``ConfigOptionInts``); a
# fractional one makes the CLI refuse the profile. The ranges are the tighter
# of the two slicers' own bounds, because the CLI validates the whole config
# and fails the slice on a value outside them: Bambu Studio 02.09.02.62 takes
# nozzle temperatures from 165 (``min_print_temp``) to 360 (``max_temp``), a
# flow ratio up to 2 and a max volumetric speed from 0 to 200 (OrcaSlicer: 0 to
# 1500 °C, the same flow and speed limits). A flow ratio or a max volumetric
# speed of 0 is in range there but extrudes nothing, so it is refused here.
# Neither slicer bounds the retraction length; 0 switches retraction off, and
# 20 mm is far past any real filament's.
FILAMENT_SETTING_KEYS: dict[str, FilamentSettingSpec] = {
    "nozzle_temperature": FilamentSettingSpec(integer=True, minimum=165, maximum=360),
    "nozzle_temperature_initial_layer": FilamentSettingSpec(integer=True, minimum=165, maximum=360),
    "filament_flow_ratio": FilamentSettingSpec(integer=False, minimum=0, maximum=2, minimum_exclusive=True),
    "filament_retraction_length": FilamentSettingSpec(integer=False, minimum=0, maximum=20),
    "filament_max_volumetric_speed": FilamentSettingSpec(integer=False, minimum=0, maximum=200, minimum_exclusive=True),
}

# A plain decimal, as the Slice dialog accepts one. Python's own parsers also
# take "2_20", "inf" and non-ASCII digits, which the dialog does not.
_DECIMAL = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", re.ASCII)


def _number(value: object) -> int | float | None:
    """``value`` as a finite number, or ``None`` when it is not one.

    Numeric strings are accepted because that is how a preset and a 3MF store
    every value, but only plain decimals (:data:`_DECIMAL`); one without a
    fraction or exponent reads as an int, so ``"0"`` stays ``"0"``. A bool is
    not a number here, even though Python says it is.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not _DECIMAL.fullmatch(text):
            return None
        try:
            return int(text)
        except ValueError:
            value = float(text)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def normalise_filament_setting(key: str, value: object) -> str:
    """One filament setting in the string form a filament preset stores.

    Raises ``ValueError`` naming the problem for a key that is not on the list
    or a value that is not a number in its range.
    """
    if not isinstance(key, str) or not _KEY_RE.match(key) or key not in FILAMENT_SETTING_KEYS:
        raise ValueError(f"unknown filament setting {key!r}, expected one of: {', '.join(FILAMENT_SETTING_KEYS)}")
    spec = FILAMENT_SETTING_KEYS[key]
    number = _number(value)
    if number is None:
        raise ValueError(f"{key} must be a number, got {value!r}")
    if spec.integer:
        if isinstance(number, float) and not number.is_integer():
            raise ValueError(f"{key} must be a whole number, got {value!r}")
        number = int(number)
    too_low = number <= spec.minimum if spec.minimum_exclusive else number < spec.minimum
    if too_low or number > spec.maximum:
        low = f"more than {spec.minimum:g}" if spec.minimum_exclusive else f"at least {spec.minimum:g}"
        raise ValueError(f"{key} must be {low} and at most {spec.maximum:g}, got {value!r}")
    # The same rendering ``process_overrides`` gives a number.
    rendered = _normalise_scalar(number)
    assert rendered is not None
    return rendered


def normalise_filament_setting_overrides(
    overrides: Sequence[Mapping[str, Any] | None] | None, slots: int | None = None
) -> list[dict[str, str]]:
    """Filter and normalise the request's per-slot maps.

    The same rules as ``normalise_process_overrides``: a key that is not one
    of :data:`FILAMENT_SETTING_KEYS`, and a value that is not a number in its
    range, is dropped with a warning rather than failing the slice, so the
    user's other settings still apply. ``slots`` is the number of filaments
    the slice has; maps past it name a slot no preset fills and are dropped
    the same way.
    """
    clean: list[dict[str, str]] = []
    for index, slot in enumerate(overrides or []):
        if slots is not None and index >= slots:
            logger.warning(
                "Ignoring filament settings for %d slot(s) past the %d filament(s) of the slice",
                len(overrides or []) - slots,
                slots,
            )
            break
        normalised: dict[str, str] = {}
        if not isinstance(slot, Mapping):
            if slot is not None:
                logger.warning("Ignoring filament %d settings: not a map of setting to value", index + 1)
            clean.append(normalised)
            continue
        for key, value in slot.items():
            try:
                normalised[key] = normalise_filament_setting(key, value)
            except ValueError as exc:
                logger.warning("Ignoring filament %d setting: %s", index + 1, exc)
        clean.append(normalised)
    return clean


class FileSetting(NamedTuple):
    """One setting a source 3MF's filament changed, as read from the file."""

    # The slot's value: its first entry the request would take.
    value: str
    # A dual-nozzle project keeps one entry per nozzle variant of the filament
    # ("Direct Drive Standard", "Direct Drive High Flow"); those, by variant
    # name, when the file names them. Empty when it does not.
    by_variant: dict[str, str]


class FileSlotSettings(NamedTuple):
    """What a source 3MF's filament in one slot changed."""

    # The settings the slice may carry.
    values: dict[str, FileSetting]
    # Settings the file lists as changed but whose value cannot be carried,
    # with the reason, so a pick of one is reported as such.
    unusable: dict[str, str]


# A slot's settings once merged: a typed value, or one carried from the file.
SlotSettings = dict[str, str | FileSetting]


def _slot_entries(profile: dict, key: str, value: str | FileSetting) -> list[str]:
    """The entries to write for ``key`` into a slot's filament profile.

    A dual-nozzle filament preset keeps one value per nozzle variant, laid out
    like its ``filament_extruder_variant``. A typed value goes into every one
    of them: the dialog has one field per setting, for the filament, not for
    one nozzle type. A value carried from the file goes into each variant the
    file has a value for, matched by variant name, as Bambu Studio lays out a
    project's per-variant entries; a variant the file does not name, or a
    profile that does not name its variants (a standard preset's ``inherits``
    stub), gets the file's first value. A profile without the key gets one
    entry per variant it names, else a single entry, the shape
    ``filament_colour`` is written in; the slicer reads a single entry for
    every variant.
    """
    variants = profile.get("filament_extruder_variant")
    names = variants if isinstance(variants, list) and all(isinstance(v, str) for v in variants) else []
    if isinstance(value, FileSetting):
        if names and any(name in value.by_variant for name in names):
            return [value.by_variant.get(name, value.value) for name in names]
        value = value.value
    existing = profile.get(key)
    if isinstance(existing, list) and existing:
        return [value] * len(existing)
    if names:
        return [value] * len(names)
    return [value]


def apply_filament_setting_overrides(
    filament_jsons: list[str], overrides: Sequence[Mapping[str, str | FileSetting] | None] | None
) -> list[str]:
    """Write each slot's settings into that slot's filament profile JSON.

    ``overrides`` is plate-slot-ordered like ``filament_jsons`` and already
    filtered: typed values by :func:`normalise_filament_setting_overrides`,
    file values by :func:`file_filament_settings`, merged by
    :func:`merge_filament_settings`. A slot without settings, and a profile
    that is not a JSON object, is passed through unchanged, on the same
    reasoning as ``apply_process_overrides``.
    """
    if not overrides or not any(overrides):
        return filament_jsons
    patched: list[str] = []
    for index, raw in enumerate(filament_jsons):
        settings = overrides[index] if index < len(overrides) else None
        if not settings:
            patched.append(raw)
            continue
        try:
            profile = json.loads(raw)
        except json.JSONDecodeError:
            profile = None
        if not isinstance(profile, dict):
            logger.warning("Filament %d profile is not a JSON object; skipping %d setting(s)", index + 1, len(settings))
            patched.append(raw)
            continue
        for key, value in settings.items():
            profile[key] = _slot_entries(profile, key, value)
        logger.info("Applying %d filament %d setting(s): %s", len(settings), index + 1, sorted(settings))
        patched.append(json.dumps(profile))
    return patched


def _config_slot_entries(config: dict, key: str, slot: int, count: int) -> list[tuple[str | None, object]]:
    """The project config's entries of ``key`` for 0-based filament ``slot``.

    One entry per filament, or on a dual-nozzle project one per (filament,
    variant) pair laid out like ``filament_self_index``. Each comes with its
    variant's name from ``filament_extruder_variant`` when that list is laid
    out the same way, else ``None``. Empty when the list fits neither layout.
    """
    values = config.get(key)
    if not isinstance(values, list):
        return []
    names = config.get("filament_extruder_variant")
    if not isinstance(names, list) or len(names) != len(values):
        names = [None] * len(values)
    if len(values) == count:
        return [(_variant_name(names[slot]), values[slot])]
    owners = config.get("filament_self_index")
    if isinstance(owners, list) and len(owners) == len(values):
        return [
            (_variant_name(name), value)
            for owner, name, value in zip(owners, names, values, strict=True)
            if str(owner) == str(slot + 1)
        ]
    return []


def _variant_name(name: object) -> str | None:
    return name if isinstance(name, str) and name else None


def _file_setting(config: dict, key: str, slot: int, count: int) -> FileSetting | str:
    """The file's value of ``key`` for ``slot``, or why there is none to carry."""
    entries = _config_slot_entries(config, key, slot, count)
    if not entries:
        return "the file has no value for it"
    usable: list[tuple[str | None, str]] = []
    reason = ""
    for name, raw in entries:
        if raw == "nil":
            reason = "the file leaves it to the printer profile (nil)"
            continue
        try:
            usable.append((name, normalise_filament_setting(key, raw)))
        except ValueError as exc:
            reason = str(exc)
    if not usable:
        return reason
    return FileSetting(value=usable[0][1], by_variant={name: value for name, value in usable if name})


def file_filament_settings(config: Any) -> list[FileSlotSettings]:
    """Per filament slot of a 3MF's project config, the settings its filament changed.

    Only keys from :data:`FILAMENT_SETTING_KEYS` that the file lists as changed
    from the system preset for that slot (``different_settings_to_system``,
    laid out ``[process, *filaments, printer]``). A value outside the range the
    request takes, or ``nil``, cannot be carried: such a key goes to
    ``unusable`` with the reason. Empty for anything that is not a project
    config whose layout we understand.
    """
    if not isinstance(config, dict):
        return []
    changed = config.get("different_settings_to_system")
    filaments = config.get("filament_settings_id")
    if not isinstance(changed, list) or not isinstance(filaments, list) or len(changed) != len(filaments) + 2:
        return []
    count = len(filaments)
    slots: list[FileSlotSettings] = []
    for slot in range(count):
        values: dict[str, FileSetting] = {}
        unusable: dict[str, str] = {}
        for key in _split_changed_keys(changed[slot + 1]):
            if key not in FILAMENT_SETTING_KEYS:
                continue
            setting = _file_setting(config, key, slot, count)
            if isinstance(setting, FileSetting):
                values[key] = setting
            else:
                unusable[key] = setting
        slots.append(FileSlotSettings(values, unusable))
    return slots


def file_filament_setting_overrides(config: Any) -> list[dict[str, str]]:
    """What the plates endpoints offer: per slot, each carryable setting's value.

    A setting with a value per nozzle variant shows its first; a slice that
    carries it writes each variant's own (:func:`_slot_entries`).
    """
    return [{key: setting.value for key, setting in slot.values.items()} for slot in file_filament_settings(config)]


def file_filament_settings_from_3mf(zip_bytes: bytes) -> list[FileSlotSettings]:
    """:func:`file_filament_settings` read from a 3MF's project config."""
    try:
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
            if _PROJECT_SETTINGS not in zf.namelist():
                return []
            config = json.loads(zf.read(_PROJECT_SETTINGS).decode("utf-8"))
    except (zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError, OSError, KeyError):
        return []
    return file_filament_settings(config)


def merge_filament_settings(
    offered: list[FileSlotSettings],
    file_keys: Sequence[Sequence[str] | None] | None,
    typed: list[dict[str, str]],
    slots: int,
) -> list[SlotSettings]:
    """Per slot, the file's values for the keys picked, with the typed values on top.

    ``offered`` is what the file changed per slot (:func:`file_filament_settings`).
    A picked key the file did not change for that slot, or a slot past the
    file's own (an added one has no filament in the file), carries nothing, as
    ``apply_design_overrides`` ignores a key the file does not offer; one the
    file changed to a value that cannot be carried is reported with a
    warning. ``slots`` is the number of filaments the slice has: picks past it
    are dropped with a warning, as :func:`normalise_filament_setting_overrides`
    drops typed ones.
    """
    file_keys = list(file_keys or [])
    if len(file_keys) > slots:
        logger.warning(
            "Ignoring file filament settings for %d slot(s) past the %d filament(s) of the slice",
            len(file_keys) - slots,
            slots,
        )
        file_keys = file_keys[:slots]
    merged: list[SlotSettings] = []
    for index in range(max(len(file_keys), len(typed))):
        keys = file_keys[index] if index < len(file_keys) else None
        from_file = offered[index] if index < len(offered) else FileSlotSettings({}, {})
        slot: SlotSettings = {}
        for key in keys or []:
            if key in from_file.values:
                slot[key] = from_file.values[key]
            elif key in from_file.unusable:
                logger.warning("Filament %d: not carrying the file's %s: %s", index + 1, key, from_file.unusable[key])
            else:
                logger.info("Filament %d: the file does not change %s; not carried", index + 1, key)
        if slot:
            logger.info("Carrying filament %d setting(s) from the file: %s", index + 1, sorted(slot))
        slot.update(typed[index] if index < len(typed) else {})
        merged.append(slot)
    return merged
