"""What an AMS dryer should dry its spools at: one plan for auto-drying and the drying popover (#3892).

Auto-drying and the popover used to decide this separately. Auto-drying took
the lowest temperature and longest time of every tray in the unit from the
material table (one row per material family); the popover took the first
spool's row. They disagreed on any mixed unit, and neither knew that the H3C's
AMS 3H dries only the two slots of its drying zone. ``plan_drying`` answers for
both, so they cannot disagree again.

Where a tray's settings come from, in order:

1. ``studio``: Bambu Studio's settings for the tray's filament_id
   (``tray_info_idx``), per AMS type, from the generated FILAMENT_DRYING.
2. ``tag``: the drying temperature and time on the spool's RFID tag
   (``drying_temp`` / ``drying_time``), for a filament Studio has no profile for.
3. ``material``: the user's material table (the ``drying_presets`` setting,
   DEFAULT_MATERIAL_TABLE until edited), by the tray's material. It stays
   editable for filaments without a Studio profile; it has no AMS 3H column, so
   that unit reads the AMS HT one, as the popover always has.

Studio's settings win over an edited material table row: the table is the
fallback, not an override. One thing in the table still applies to every spool:
an empty row (``"PLA": {}``) has always meant "do not auto-dry this material",
and it keeps meaning it, Studio profile or not. It is an opt-out rather than a
value, and drying a spool its owner opted out of could deform it. Such a tray
is reported (``opted_out``) and adds nothing to the plan.

A tag's temperature is not per AMS type (a PLA tag says 55 °C whichever unit
dries it), so it is held to the material table's temperature for the same
material and AMS column when the table has one: a PLA tag does not dry at 55 °C
in an AMS 2 Pro whose PLA row says 45 °C.

The combination is Studio's: every spool in the dryer is heated together, so
the unit dries at the lowest temperature any of them takes, for the longest
time any of them needs, and the spool that set the temperature is named.

- Idle, a Studio row takes its idle temperature (DevDryer.cpp,
  GetRecommendedTemp). The softening temperature does not cap an idle cycle;
  Studio sends it as the start command's ``cooling_temp`` (AMSDryControl.cpp,
  the start handler).
- While the printer prints, a Studio row takes the lowest of its temperature
  for printing and its softening and heat distortion temperatures in that AMS
  (GetRecommendedTemp). A tag or material row has none of those, so it keeps
  the cap auto-drying has always used mid-print: 5 °C under its idle
  temperature, never below 40 °C.

``temp`` is that recommendation. A filament end left in the AMS inlet can
soften above its spool's heat distortion temperature and clog the inlet, so
Studio's drying window marks every loaded spool whose heat distortion
temperature is below the chosen temperature and will not start until they are
pulled out (AMSDryControl.cpp, update_filament_guide_info: "Pull out the
filaments marked with an exclamation mark before drying"). The plan names those
slots (``pull_out_slots``) and the highest temperature that needs none pulled
out (``inlet_safe_temp``: ``temp`` held to the lowest heat distortion
temperature of the Studio-profiled spools). The popover can offer either;
auto-drying runs unattended and cannot pull filament out, so it dries at
``inlet_safe_temp``.

A spool the user put in a slot without feeding its filament leaves the slot
blank to the printer, but it is in the dryer all the same. When the inventory
has a spool assigned to such a slot, the slot is planned from that spool
(``assigned_trays``) as a loaded tray of the same filament would be, and
marked ``assigned_not_loaded``. That is the built-in inventory's assignment,
or in Spoolman mode Spoolman's slot row, which is kept for a blank slot while
the presence bit says a spool is there (main._expire_spoolman_empty_slots).
Its filament end is not in the inlet, so it names no slot to pull out and does
not hold ``inlet_safe_temp`` down. A tray the printer reports wins over an
assignment.

Soft TPU on a rack printer (H3C, P3C) is fed through the hotend's bypass inlet
while its spool sits in the rack AMS slot of the same hotend. The printer then
reports the slot physically empty and the filament on that hotend's external
input (``vt_tray``; input ``v`` feeds hotend ``255 - v``, rack slot ``k``
hotend ``k``), which is how the printer card shows it since #3927. Such a
dryer slot is planned from the external input's tray (``bypass_trays``),
marked ``bypass``: real printer data, so it wins over a spool assigned to the
blank slot, and its filament is fed, so it counts as loaded for every rule,
the inlet one included.

A filament Studio says this AMS type cannot dry completely
(``FULLY_DRYABLE_IN``, e.g. PA in an AMS 2 Pro) is reported as such but still
counted: Studio only warns about it, and leaving it out of the combination
would let the spool next to it heat it above its own temperature.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services.bambu_mqtt import drying_zone_slots
from backend.app.services.inventory_mode import spoolman_owns_assignments
from backend.app.utils.ams_humidity import ams_humidity_percent
from backend.app.utils.filament_drying import FILAMENT_DRYING, FULLY_DRYABLE_IN
from backend.app.utils.filament_ids import setting_id_to_filament_id
from backend.app.utils.filament_names import BUILTIN_FILAMENT_NAMES
from backend.app.utils.tray_ids import AmsType, external_hotend, unit_ams_type

logger = logging.getLogger(__name__)

# The material table's built-in rows, per material family, from Bambu Studio's
# filament profiles: { n3f temp, n3s temp, n3f hours, n3s hours }. The user's
# copy is the ``drying_presets`` setting. (Was PrintScheduler.DEFAULT_DRYING_PRESETS.)
DEFAULT_MATERIAL_TABLE: dict[str, dict[str, int]] = {
    "PLA": {"n3f": 45, "n3s": 45, "n3f_hours": 12, "n3s_hours": 12},
    "PETG": {"n3f": 65, "n3s": 65, "n3f_hours": 12, "n3s_hours": 12},
    "TPU": {"n3f": 65, "n3s": 75, "n3f_hours": 12, "n3s_hours": 18},
    "ABS": {"n3f": 65, "n3s": 80, "n3f_hours": 12, "n3s_hours": 8},
    "ASA": {"n3f": 65, "n3s": 80, "n3f_hours": 12, "n3s_hours": 8},
    "PA": {"n3f": 65, "n3s": 85, "n3f_hours": 12, "n3s_hours": 12},
    "PC": {"n3f": 65, "n3s": 80, "n3f_hours": 12, "n3s_hours": 8},
    "PVA": {"n3f": 65, "n3s": 85, "n3f_hours": 12, "n3s_hours": 18},
}

# Materials whose AMS spelling differs from the key the material table uses.
# Bambu labels nylon "PA" while its own composites spell the family out, so
# PA6, PA11, PA12 and PAHT would otherwise miss a table with a perfectly good
# PA row (#3067).
#
# Mirrors DRYING_MATERIAL_ALIASES in frontend/src/utils/dryingPresets.ts.
# The drying popover has resolved these correctly since #2774 and the
# scheduler never did, which is exactly why #3067's reporter could dry a
# PA6-CF spool by hand while auto-drying skipped it every pass.
#
# PPA is here too. Polyphthalamide is a distinct polymer rather than a grade
# of nylon, so it is the one entry that is a judgement rather than a
# spelling -- but it is an aromatic polyamide, it absorbs moisture the same
# way, and PA's row is the hottest the table has. Drying it there is closer
# to right than not drying it at all, which is what it got before.
MATERIAL_KEY_ALIASES: dict[str, str] = {
    "NYLON": "PA",
    "PA6": "PA",
    "PA11": "PA",
    "PA12": "PA",
    "PAHT": "PA",
    "PPA": "PA",
}

# The AMS types that dry, by Bambuddy's module_type. The AMS 2 Pro and AMS HT
# dry every slot; the rack AMS of the H3C (AMS 3H) and P3C (AMS 3P) dry only
# the slots of their drying zone.
WHOLE_UNIT_DRYERS = ("n3f", "n3s")
RACK_DRYERS: dict[AmsType, str] = {AmsType.ZMULTI_A: "n10a", AmsType.ZMULTI_B: "n11a"}

# The material table's column for each dryer. It only has AMS 2 Pro and AMS HT
# columns. The AMS 3H dries at 45-85 °C like the AMS HT and the popover has
# always used the HT column for it; the AMS 3P's range is not known here, so it
# takes the cooler AMS 2 Pro column, which is what any unknown type got before.
MATERIAL_COLUMNS = {"n3f": "n3f", "n3s": "n3s", "n10a": "n3s", "n11a": "n3f"}

# Mid-print cap for tag and material rows, unchanged from auto-drying's: Bambu
# warns the drying temperature must not exceed the filament's softening
# temperature during Print While Drying, and these rows do not know it.
MID_PRINT_MARGIN = 5
MID_PRINT_FLOOR = 40

# A tag's temperature is not per AMS type: a PLA tag says 55 °C whatever dries
# it. It is held to the hottest temperature Studio gives any filament in the
# dryer's type (65 °C for the AMS 2 Pro), as no setting above that exists.
DRYER_MAX_TEMP: dict[str, int] = {
    dryer: max((values[dryer][0] for values in FILAMENT_DRYING.values()), default=65) for dryer in MATERIAL_COLUMNS
}

Source = Literal["studio", "tag", "material"]


def normalize_material(tray_type: str | None) -> str:
    """The tray's material as the material table spells it: first word, upper case ("PLA Basic" -> "PLA").

    "PA-CF" stays "PA-CF" (no space to split on). A tray_type of spaces is
    truthy and splits to nothing, so the split is indexed rather than the input
    tested.
    """
    words = (tray_type or "").split()
    return words[0].upper() if words else ""


def resolve_material_key(tray_type: str | None, table: Mapping[str, object]) -> str | None:
    """The key in *table* that answers for this tray's material, or None.

    The printer reports the material in ``tray_type``, and it spells filled
    and foamed variants out: PLA-CF, PETG-CF, ABS-GF, PLA-AERO, PA6-CF. The
    tables are keyed by base material, so matching the raw string alone found a
    row for 8 of the 41 types a printer can report and skipped the rest (#3067).

    Exact match first, so a table the user has extended with a row of its own
    -- ``PA6-CF`` at a temperature they picked -- still wins over the base
    material's. Then the suffix is dropped, then the alias map above answers
    for the polyamide spellings.

    Returns None rather than a default: what to do with an unrecognised
    material differs per caller. Nothing here invents a temperature for a
    material the table does not list.
    """
    raw = normalize_material(tray_type)
    if not raw:
        return None
    for candidate in (raw, raw.split("-")[0]):
        key = MATERIAL_KEY_ALIASES.get(candidate, candidate)
        if key in table:
            return key
    return None


async def load_material_table(db: AsyncSession) -> dict[str, dict[str, int]]:
    """The user's material table (the ``drying_presets`` setting), else the built-in one."""
    result = await db.execute(select(Settings).where(Settings.key == "drying_presets"))
    setting = result.scalar_one_or_none()
    if setting and setting.value:
        try:
            table = json.loads(setting.value)
            if isinstance(table, dict) and table:
                return table
        except json.JSONDecodeError:
            pass
    return DEFAULT_MATERIAL_TABLE


def _int_id(value: object) -> int | None:
    """An MQTT id (int or numeric string) as an int, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def dryer_type(unit: Mapping[str, Any]) -> str | None:
    """The dryer an AMS unit is, by module_type ("n3f", "n3s", "n10a", "n11a"), or None when it cannot dry.

    A rack AMS is known by its AMS type (``info`` bits, else unit id 32 / 33),
    which arrives before get_version names the module; the AMS 2 Pro and AMS HT
    by module_type, as auto-drying always required.
    """
    ams_id = _int_id(unit.get("id")) or 0
    rack = RACK_DRYERS.get(unit_ams_type(ams_id, unit.get("info")))
    if rack:
        return rack
    module_type = str(unit.get("module_type") or "")
    if module_type in RACK_DRYERS.values():
        return module_type
    return module_type if module_type in WHOLE_UNIT_DRYERS else None


def dryer_slots(unit: Mapping[str, Any]) -> tuple[int, ...] | None:
    """The slots the dryer heats: None for a whole-unit dryer, else the drying zone's (empty when unknown).

    An AMS 3H's nine slots are not all dried: only the two of its drying zone,
    which the printer reports as ``zone_info`` and the MQTT layer lifts onto the
    unit as ``dry_zone_slots``. Until it does, no slot is known to be in the
    dryer, and none must be read as one: reading all nine is the bug #3892
    fixes in auto-drying.
    """
    if dryer_type(unit) in WHOLE_UNIT_DRYERS:
        return None
    return drying_zone_slots(dict(unit))


# Marks a tray built from an assigned spool rather than reported by the printer.
ASSIGNED_NOT_LOADED = "assigned_not_loaded"
# Marks a tray taken from the external input that feeds a blank rack slot's hotend.
BYPASS = "bypass"


def is_blank_tray(tray: Mapping[str, Any]) -> bool:
    """Whether the printer reports no filament in this tray (no tray_type)."""
    return not normalize_material(str(tray.get("tray_type") or ""))


def is_physically_empty(tray: Mapping[str, Any]) -> bool:
    """Whether the printer reports no spool in this tray at all, as the card's getEmptySlotKind reads it.

    ``exists`` (from tray_exist_bits) decides when it is known; else the state
    the firmware gives an empty slot (9 / 10). A blank tray with a spool in it
    is one the printer cannot identify, not an empty one.
    """
    if not is_blank_tray(tray):
        return False
    exists = tray.get("exists")
    if isinstance(exists, bool):
        return not exists
    return _int_id(tray.get("state")) in (9, 10)


def dryer_trays(
    unit: Mapping[str, Any], assigned: Mapping[int, Mapping[str, Any]] | None = None
) -> list[tuple[int, dict]]:
    """(slot, tray) for each tray the dryer heats, in slot order.

    A tray's slot is its ``id`` when the unit's ids are distinct, else its
    position, as the printer card reads it (trayForSlot in amsHelpers.ts).
    ``assigned`` (from ``blank_slot_trays``) stands in for a slot the printer
    reports blank; a slot outside the dryer stays outside it.
    """
    raw = unit.get("tray")
    trays = [tray for tray in raw if isinstance(tray, dict)] if isinstance(raw, list) else []
    ids = [_int_id(tray.get("id")) for tray in trays]
    known = [tray_id for tray_id in ids if tray_id is not None]
    usable = len(known) == len(trays) and len(set(known)) == len(known)
    slotted = [(known[i] if usable else i, tray) for i, tray in enumerate(trays)]
    slots = dryer_slots(unit)
    if slots is not None:
        slotted = [(slot, tray) for slot, tray in slotted if slot in slots]
    if assigned:
        slotted = [
            (slot, dict(assigned[slot]) if slot in assigned and is_blank_tray(tray) else tray) for slot, tray in slotted
        ]
    return sorted(slotted, key=lambda pair: pair[0])


def bypass_trays(unit: Mapping[str, Any], vt_tray: object) -> dict[int, dict[str, Any]]:
    """{slot: tray} for a rack AMS's physically empty dryer slots whose hotend's external input is loaded.

    The spool is in the slot, its filament fed through the hotend's bypass
    inlet (see the module docstring); the card shows the same tray on the slot
    (#3927). Each tray is a copy of the external input's, marked ``bypass``.
    Empty for any AMS but a rack one, which has no per-hotend inputs.
    """
    if dryer_type(unit) not in RACK_DRYERS.values() or not isinstance(vt_tray, list):
        return {}
    loaded: dict[int, dict[str, Any]] = {}
    for vt in vt_tray:
        vt_id = _int_id(vt.get("id")) if isinstance(vt, dict) else None
        if vt_id is not None and not is_blank_tray(vt):
            loaded.setdefault(external_hotend(vt_id), vt)
    return {
        slot: {**loaded[slot], BYPASS: True}
        for slot, tray in dryer_trays(unit)
        if slot in loaded and is_physically_empty(tray)
    }


def assigned_spool_tray(spool: Spool | Mapping[str, Any]) -> dict[str, Any]:
    """A tray as the printer would report this spool once its filament is fed, for the plan.

    ``spool`` is a built-in inventory spool, or a Spoolman spool as
    ``_map_spoolman_spool`` maps it (the same field names; Spoolman keeps the
    Studio preset in the spool's ``bambu_slicer_filament`` extra field).
    ``slicer_filament`` is a filament_id ("GFA01") or a setting_id ("GFSA01_07");
    either names the Studio profile. A custom preset (PFUS…, a local preset id)
    names none, and the spool falls back to the material table like a tray
    without a known filament_id.
    """

    def field(key: str) -> str:
        value = spool.get(key) if isinstance(spool, Mapping) else getattr(spool, key, None)
        return value.strip() if isinstance(value, str) else ""

    material = field("material")
    preset = field("slicer_filament")
    name = field("slicer_filament_name") or " ".join(part for part in (material, field("subtype")) if part)
    return {
        "tray_type": material,
        "tray_info_idx": setting_id_to_filament_id(preset) if preset else "",
        "tray_sub_brands": name,
        ASSIGNED_NOT_LOADED: True,
    }


async def _spoolman_assigned_trays(
    db: AsyncSession, printer_id: int, ams_id: int, blank_slots: set[int]
) -> dict[int, dict[str, Any]]:
    """{slot: tray} for the blank dryer slots Spoolman has a spool assigned to.

    Spoolman keeps a blank slot's row while the presence bit says a spool is
    there, and deletes it once the slot has stayed empty for the unlink grace
    period (main._expire_spoolman_empty_slots), so a row that is still here is
    planned like a built-in assignment. The spool's filament comes from
    Spoolman; a spool it cannot return, or an archived one, is left out.
    """
    from backend.app.api.routes._spoolman_helpers import _map_spoolman_spool
    from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
    from backend.app.services.spoolman import get_spoolman_client

    rows = (
        await db.execute(
            select(SpoolmanSlotAssignment.tray_id, SpoolmanSlotAssignment.spoolman_spool_id).where(
                SpoolmanSlotAssignment.printer_id == printer_id,
                SpoolmanSlotAssignment.ams_id == ams_id,
                SpoolmanSlotAssignment.tray_id.in_(blank_slots),
            )
        )
    ).all()
    if not rows:
        return {}
    client = await get_spoolman_client()
    if client is None:
        logger.info(
            "Drying plan: Spoolman is not connected, so spools assigned to printer %d AMS %d blank slots are not read",
            printer_id,
            ams_id,
        )
        return {}
    trays: dict[int, dict[str, Any]] = {}
    for tray_id, spool_id in rows:
        try:
            raw = await client.get_spool(spool_id)
            spool = _map_spoolman_spool(raw)
        except Exception as exc:  # noqa: BLE001 — one unreadable spool must not drop the others
            logger.warning(
                "Drying plan: Spoolman spool %d (printer %d AMS %d) not read: %s", spool_id, printer_id, ams_id, exc
            )
            continue
        if not raw.get("archived"):
            trays[int(tray_id)] = assigned_spool_tray(spool)
    return trays


async def assigned_trays(db: AsyncSession, printer_id: int, unit: Mapping[str, Any]) -> dict[int, dict[str, Any]]:
    """{slot: tray} for the dryer's blank slots that have an inventory spool assigned.

    The popover's plan and auto-drying both read this, so they plan the same
    spools. Empty when no dryer slot is blank, which is the usual case and
    needs no query.

    The inventory is the one that holds the assignments: the built-in one, or
    in Spoolman mode Spoolman's slot rows (``_spoolman_assigned_trays``).
    """
    if dryer_type(unit) is None:
        return {}
    blank_slots = {slot for slot, tray in dryer_trays(unit) if is_blank_tray(tray)}
    if not blank_slots:
        return {}
    ams_id = _int_id(unit.get("id")) or 0
    try:
        if await spoolman_owns_assignments(db):
            return await _spoolman_assigned_trays(db, printer_id, ams_id, blank_slots)
        result = await db.execute(
            select(SpoolAssignment.tray_id, Spool)
            .join(Spool, SpoolAssignment.spool_id == Spool.id)
            .where(
                SpoolAssignment.printer_id == printer_id,
                SpoolAssignment.ams_id == ams_id,
                Spool.archived_at.is_(None),
            )
        )
        return {int(tray_id): assigned_spool_tray(spool) for tray_id, spool in result.all()}
    except Exception as exc:  # noqa: BLE001 — the plan still stands on what the printer reports
        logger.warning("Drying plan: spools assigned to printer %d AMS %d not read: %s", printer_id, ams_id, exc)
        return {}


async def blank_slot_trays(
    db: AsyncSession, printer_id: int, unit: Mapping[str, Any], vt_tray: object
) -> dict[int, dict[str, Any]]:
    """{slot: tray} for the dryer's blank slots that hold a spool anyway: ``dryer_trays``'s ``assigned``.

    Bypass-fed filament (``bypass_trays``) first: the printer reports it, an
    assignment is only what the user last told Bambuddy. Then an assigned spool
    (``assigned_trays``). The popover's plan and auto-drying both read this.
    """
    return {**await assigned_trays(db, printer_id, unit), **bypass_trays(unit, vt_tray)}


def dryer_humidity_percent(unit: Mapping[str, Any]) -> float | None:
    """The humidity that drying acts on: the drying zone's for a rack AMS, else the unit's.

    The AMS 3H's own humidity is its ambient zone's (the seven slots outside the
    dryer, as Studio shows it). Drying cannot move that reading, so starting
    cycles on it would loop until auto-drying suspends the unit; the drying
    zone's ``dry_zone_humidity_raw`` is what a cycle lowers.
    """
    if dryer_type(unit) in RACK_DRYERS.values():
        return ams_humidity_percent({"humidity_raw": unit.get("dry_zone_humidity_raw")})
    return ams_humidity_percent(unit)


@dataclass(frozen=True)
class TrayDrying:
    """One tray of the dryer and what it should be dried at.

    ``source`` None with a ``material`` means no settings were found for it, or
    that the material table opts it out (``opted_out``); with no ``material`` the
    slot is empty. Either way it adds nothing to the plan. ``fully_dryable`` and
    ``heat_distortion_temp`` are None when the source does not say (tag, material).
    """

    slot: int
    material: str | None
    filament_id: str | None
    name: str | None
    filament: str | None
    source: Source | None
    temp: int | None
    hours: int | None
    fully_dryable: bool | None
    heat_distortion_temp: int | None = None
    opted_out: bool = False
    limiting: bool = False
    longest: bool = False
    assigned_not_loaded: bool = False
    bypass: bool = False


@dataclass(frozen=True)
class DryingPlan:
    """What one AMS dryer should dry at; ``temp`` / ``hours`` / ``filament`` are None when nothing counts.

    ``filament`` is the material the start command names, the limiting tray's
    (the AMS 3H derives its cooling temperature from it). ``inlet_safe_temp`` /
    ``pull_out_slots``: see the module docstring; ``temp`` and no slots when
    no spool's heat distortion temperature is below ``temp``.
    """

    ams_id: int
    dryer: str
    printing: bool
    dryer_slots: tuple[int, ...] | None
    trays: tuple[TrayDrying, ...]
    temp: int | None
    hours: int | None
    filament: str | None
    inlet_safe_temp: int | None = None
    pull_out_slots: tuple[int, ...] = ()

    @property
    def limiting_slots(self) -> tuple[int, ...]:
        """The slots whose spool set the temperature."""
        return tuple(tray.slot for tray in self.trays if tray.limiting)

    @property
    def longest_slots(self) -> tuple[int, ...]:
        """The slots whose spool set the time."""
        return tuple(tray.slot for tray in self.trays if tray.longest)


def _number(value: object) -> int | None:
    """A tag number ("55", "8.0", 55) as a positive int, else None ("", "0", missing)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return int(round(number)) if math.isfinite(number) and number > 0 else None


def _mid_print_cap(temp: int) -> int:
    return max(MID_PRINT_FLOOR, temp - MID_PRINT_MARGIN)


def plan_tray(
    slot: int, tray: Mapping[str, Any], dryer: str, material_table: Mapping[str, Mapping[str, int]], printing: bool
) -> TrayDrying:
    """What one tray should be dried at in a dryer of type ``dryer``."""
    tray_type = str(tray.get("tray_type") or "")
    material = normalize_material(tray_type) or None
    filament_id = str(tray.get("tray_info_idx") or "") or None
    name = (BUILTIN_FILAMENT_NAMES.get(filament_id) if filament_id else None) or (
        str(tray.get("tray_sub_brands") or "").strip() or tray_type.strip() or None
    )
    row = TrayDrying(
        slot,
        material,
        filament_id,
        name,
        None,
        None,
        None,
        None,
        None,
        assigned_not_loaded=bool(tray.get(ASSIGNED_NOT_LOADED)),
        bypass=bool(tray.get(BYPASS)),
    )
    if material is None:
        # An empty slot. Studio does the same: a tray with no filament type has no settings.
        return row
    key = resolve_material_key(tray_type, material_table)
    preset = material_table[key] if key is not None else None
    # The table is user-editable JSON with no per-row validation, so a row can
    # be present and empty. That has always meant "do not dry this material",
    # and it has to keep meaning it whatever else knows the filament: an
    # opt-out, not a value Studio's settings override (#3892). The material
    # reads below would otherwise fall back to 55C/12h per missing field, a
    # temperature nobody chose that would deform a PLA spool.
    if preset is not None and not preset:
        return replace(row, opted_out=True)
    row = replace(row, filament=key or material)
    column = MATERIAL_COLUMNS[dryer]

    studio = FILAMENT_DRYING.get(filament_id or "")
    if studio is not None:
        idle_temp, idle_hours, print_temp, print_hours, softening, distortion = studio[dryer]
        if printing:
            temp, hours = min(print_temp, softening, distortion), print_hours
        else:
            temp, hours = idle_temp, idle_hours
        fully = dryer in FULLY_DRYABLE_IN.get(filament_id or "", ())
        return replace(
            row, source="studio", temp=temp, hours=hours, fully_dryable=fully, heat_distortion_temp=distortion
        )

    tag_temp, tag_hours = _number(tray.get("drying_temp")), _number(tray.get("drying_time"))
    if tag_temp is not None and tag_hours is not None:
        temp = min(tag_temp, DRYER_MAX_TEMP[dryer])
        # Held to the table's temperature for this material and column, where
        # it has one: the tag does not know which AMS dries it.
        table_temp = _number(preset.get(column)) if preset else None
        if table_temp is not None:
            temp = min(temp, table_temp)
        return replace(row, source="tag", temp=_mid_print_cap(temp) if printing else temp, hours=tag_hours)

    if not preset:
        return row
    temp = preset.get(column, 55)
    hours = preset.get(f"{column}_hours", 12)
    return replace(row, source="material", temp=_mid_print_cap(temp) if printing else temp, hours=hours)


def plan_drying(
    unit: Mapping[str, Any],
    material_table: Mapping[str, Mapping[str, int]],
    *,
    printing: bool,
    assigned: Mapping[int, Mapping[str, Any]] | None = None,
) -> DryingPlan | None:
    """The drying plan for one AMS unit (as in ``raw_data["ams"]``), or None when it is not a dryer.

    ``printing``: whether the printer is printing, which lowers each Studio row
    to its printing / softening / heat distortion limit and caps the rest.
    ``assigned``: ``blank_slot_trays`` for the unit, the spools sitting in
    slots the printer reports blank.
    """
    dryer = dryer_type(unit)
    if dryer is None:
        return None
    rows = [plan_tray(slot, tray, dryer, material_table, printing) for slot, tray in dryer_trays(unit, assigned)]
    temps = {row.slot: row.temp for row in rows if row.source is not None and row.temp is not None}
    hours_by_slot = {row.slot: row.hours for row in rows if row.source is not None and row.hours is not None}
    temp = min(temps.values(), default=None)
    hours = max(hours_by_slot.values(), default=None)
    # Studio will not start above a loaded spool's heat distortion temperature
    # until that spool's filament end is out of the inlet (AMSDryControl.cpp,
    # update_filament_guide_info). While printing each Studio row is already at
    # or below its own, so only an idle cycle has slots to pull out. A spool
    # whose filament was never fed has no end in the inlet to pull out.
    distortions = {
        row.slot: row.heat_distortion_temp
        for row in rows
        if row.slot in temps and row.heat_distortion_temp is not None and not row.assigned_not_loaded
    }
    pull_out = tuple(slot for slot, hdt in distortions.items() if temp is not None and hdt < temp)
    inlet_safe = min([temp, *(distortions[slot] for slot in pull_out)]) if temp is not None else None
    rows = [
        replace(
            row,
            limiting=row.slot in temps and temps[row.slot] == temp,
            longest=row.slot in hours_by_slot and hours_by_slot[row.slot] == hours,
        )
        for row in rows
    ]
    limiting = next((row for row in rows if row.limiting), None)
    return DryingPlan(
        ams_id=_int_id(unit.get("id")) or 0,
        dryer=dryer,
        printing=printing,
        dryer_slots=dryer_slots(unit),
        trays=tuple(rows),
        temp=temp,
        hours=hours,
        filament=limiting.filament if limiting else None,
        inlet_safe_temp=inlet_safe,
        pull_out_slots=pull_out,
    )
