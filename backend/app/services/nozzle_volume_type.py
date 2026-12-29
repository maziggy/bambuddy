"""The nozzle flow a slice is cut for: Standard, High Flow or E3D High Flow (#3136).

Sliced with profiles, the slicer CLI sets every extruder to Standard unless
``--nozzle-volume-type`` says otherwise. A printer with a High Flow nozzle
fitted then gets a file for a Standard nozzle, slices it with the Standard
speeds, and warns at the start of the print that "the current nozzle setting
does not match the slicing file" (HMS 0500-803C). Measured on the sidecar:
the flag sets ``nozzle_volume_type`` in the G-code and in ``slice_info.config``,
which is what the printer compares, and picks the High Flow process variant.

The flow is read from the printers: H2-series and P2S report the fitted
nozzle's type as a flow code, ``HH01`` (High Flow), ``HS01`` (Standard) or
``HB01`` (E3D High Flow, #4152; both slicers take it as a flow of its own).
X1 / P1 report the nozzle material instead, which says nothing about flow, so
they never decide it. The first printer of the model, by name, whose nozzles
all report a flow and match the profile's nozzle size decides, the same
printer the Slice dialog takes its default from.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.printer import Printer
from backend.app.services.filament_map import DEFAULT_PHYSICAL_EXTRUDER_MAP
from backend.app.services.printer_manager import printer_manager

logger = logging.getLogger(__name__)

STANDARD = "Standard"
HIGH_FLOW = "High Flow"
E3D_HIGH_FLOW = "E3D High Flow"


@dataclass(frozen=True, slots=True)
class FittedNozzle:
    """One nozzle as the printer reports it. ``extruder_id`` is the MQTT id."""

    extruder_id: int
    diameter: str | None
    flow: str | None  # STANDARD, HIGH_FLOW, E3D_HIGH_FLOW, or None when the printer does not say


def flow_of(nozzle_type: object) -> str | None:
    """The flow a reported nozzle type names, or None for a material or nothing."""
    code = str(nozzle_type or "").strip().upper()[:2]
    if code == "HH":
        return HIGH_FLOW
    if code == "HS":
        return STANDARD
    if code == "HB":
        return E3D_HIGH_FLOW
    return None


def fitted_nozzles(status: object, nozzle_count: int) -> list[FittedNozzle]:
    """The nozzles a printer has fitted, from its live status.

    ``status.nozzles`` is indexed by MQTT extruder id and always has two
    entries, so a single-nozzle printer's second one is ignored.
    """
    nozzles = getattr(status, "nozzles", None) or []
    out: list[FittedNozzle] = []
    for extruder_id, nozzle in enumerate(nozzles[: max(1, nozzle_count)]):
        diameter = str(getattr(nozzle, "nozzle_diameter", "") or "").strip() or None
        out.append(FittedNozzle(extruder_id, diameter, flow_of(getattr(nozzle, "nozzle_type", None))))
    return out


# The extruder a nozzle rack's carriage is (H2C): it mounts the nozzle each part
# needs from the dock, so no one nozzle on it is the job's.
RACK_EXTRUDER_ID = 0


def rack_nozzles(status: object) -> list[FittedNozzle]:
    """Every nozzle a rack carriage can print with: the one mounted on it, if
    any, and each one in the dock (#3814 follow-up for the H2C).

    All carry ``extruder_id`` ``RACK_EXTRUDER_ID``. Only meaningful on a
    nozzle rack model (callers check ``is_nozzle_rack_model``): elsewhere the
    carriage id is an ordinary hotend. An empty dock is not reported at all,
    and a carriage that parked its nozzle is left out (``_nozzle_is_mounted``),
    so a rack whose only nozzle is on the carriage is that one nozzle.
    """
    from backend.app.services.bambu_mqtt import _RACK_NOZZLE_IDS
    from backend.app.services.print_scheduler import _nozzle_is_mounted

    entries = [e for e in getattr(status, "nozzle_rack", None) or [] if isinstance(e, dict)]
    out: list[FittedNozzle] = []
    for entry in entries:
        try:
            nozzle_id = int(str(entry.get("id")))
        except ValueError:
            continue
        docked = nozzle_id in _RACK_NOZZLE_IDS
        if docked or (nozzle_id == RACK_EXTRUDER_ID and _nozzle_is_mounted(entry)):
            diameter = str(entry.get("diameter") or "").strip() or None
            out.append(FittedNozzle(RACK_EXTRUDER_ID, diameter, flow_of(entry.get("type"))))
    return out


def rack_flow(nozzles: Sequence[FittedNozzle], size: object) -> str | None:
    """The flow every rack nozzle of ``size`` has, or None.

    None when no nozzle of that size is in the rack, when one does not say
    its flow, or when Standard and High Flow nozzles of that size are mixed:
    the slicer then has no one flow for that extruder.
    """
    flows = {n.flow for n in nozzles if _same_size(n.diameter, size)}
    return flows.pop() if len(flows) == 1 and None not in flows else None


def flow_nozzles(status: object, nozzle_count: int, printer_json: str, model: str | None) -> list[FittedNozzle]:
    """The nozzles to read a slice's flows from.

    ``fitted_nozzles`` on most printers. On a nozzle rack (H2C) the carriage
    stands for its rack: it gets the profile's size and the flow every rack
    nozzle of that size shares, or no size when there is none, so
    ``plan_nozzle_volume_type`` answers only when the rack is one flow.
    """
    from backend.app.utils.printer_models import is_nozzle_rack_model

    fitted = fitted_nozzles(status, nozzle_count)
    if not is_nozzle_rack_model(model):
        return fitted
    rack = rack_nozzles(status)
    extruders = profile_extruders(printer_json, model) or []
    size = next((s for s, mqtt_id in extruders if mqtt_id == RACK_EXTRUDER_ID), None)
    flow = rack_flow(rack, size) if size is not None else None
    carriage = FittedNozzle(RACK_EXTRUDER_ID, str(size) if flow else None, flow)
    return [n for n in fitted if n.extruder_id != RACK_EXTRUDER_ID] + [carriage]


def _same_size(a: object, b: object) -> bool:
    try:
        return abs(float(str(a)) - float(str(b))) < 1e-6
    except (TypeError, ValueError):
        return False


_NOZZLE_IN_NAME = re.compile(r"(\d+(?:\.\d+)?)\s*nozzle", re.IGNORECASE)


def _size_in_name(profile: dict) -> str | None:
    """The nozzle size a stock preset's name states ("Bambu Lab H2D 0.4 nozzle")."""
    for key in ("printer_settings_id", "name", "inherits"):
        value = profile.get(key)
        match = _NOZZLE_IN_NAME.search(value) if isinstance(value, str) else None
        if match:
            return match.group(1)
    return None


def profile_extruders(printer_json: str, model: str | None = None) -> list[tuple[str, int]] | None:
    """``(nozzle size, MQTT extruder id)`` per slicer extruder, or None.

    A full profile states the sizes in ``nozzle_diameter``. A stock preset
    reaches the slice route as an ``inherits`` stub the sidecar expands later
    (``preset_resolver``), so only its name is here: the size is read from it,
    once per extruder of ``model``, the model the profile is for (#3814).
    None when neither says.
    """
    try:
        profile = json.loads(printer_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(profile, dict):
        return None
    sizes = profile.get("nozzle_diameter")
    if not isinstance(sizes, list) or not sizes:
        from backend.app.utils.printer_models import is_dual_nozzle_model

        size = _size_in_name(profile)
        if size is None:
            return None
        sizes = [size, size] if is_dual_nozzle_model(model) else [size]
    if len(sizes) == 1:
        physical: list[object] = ["0"]
    else:
        physical = profile.get("physical_extruder_map") or list(DEFAULT_PHYSICAL_EXTRUDER_MAP)
        if not isinstance(physical, list) or len(physical) != len(sizes):
            return None
    out: list[tuple[str, int]] = []
    for size, mqtt_id in zip(sizes, physical, strict=True):
        try:
            out.append((str(size), int(str(mqtt_id))))
        except ValueError:
            return None
    return out


def plan_nozzle_volume_type(
    printer_json: str,
    nozzles: Sequence[FittedNozzle],
    used_extruders: set[int] | None = None,
    model: str | None = None,
) -> list[str] | None:
    """One flow per slicer extruder for this profile, read from ``nozzles``.

    ``used_extruders`` are the 1-based slicer extruders the slice prints with,
    when the caller knows them; ``None`` means every one. ``None`` comes back
    when the profile cannot be read, or when an extruder the slice uses has a
    nozzle that does not report a flow or is not the size the profile is for:
    a 0.4 High Flow nozzle says nothing about a job sliced for 0.6. An
    extruder the slice does not use gets the flow its nozzle reports, whatever
    its size, or Standard: an H2D with 0.2 on the left and 0.4 on the right
    prints a 0.4 job on the right alone, and the left nozzle must not stop the
    right one's flow from being read (#3814).
    """
    extruders = profile_extruders(printer_json, model)
    if extruders is None:
        return None
    by_id = {n.extruder_id: n for n in nozzles}
    flows: list[str] = []
    for index, (size, mqtt_id) in enumerate(extruders, start=1):
        nozzle = by_id.get(mqtt_id)
        if used_extruders is not None and index not in used_extruders:
            flows.append(nozzle.flow if nozzle is not None and nozzle.flow else STANDARD)
            continue
        if nozzle is None or nozzle.flow is None or not _same_size(nozzle.diameter, size):
            return None
        flows.append(nozzle.flow)
    if used_extruders is not None and not any(i in used_extruders for i in range(1, len(extruders) + 1)):
        return None
    return flows


async def auto_nozzle_volume_type(
    db: AsyncSession,
    *,
    target_model: str | None,
    printer_json: str,
    allows: Callable[[int], bool],
    used_extruders: set[int] | None = None,
) -> list[str] | None:
    """The flows of the first connected printer of the model that states them.

    ``allows`` is the caller's printer scope, narrowed to the target printer
    when the caller names one (#1727). ``used_extruders`` as in
    ``plan_nozzle_volume_type``. Never raises: anything that stops this
    leaves the slice as it was, Standard.
    """
    from backend.app.utils.printer_models import (
        normalize_printer_model,
        normalize_printer_model_id,
        supports_nozzle_flow_type,
    )

    if target_model is None or not supports_nozzle_flow_type(target_model):
        return None
    # A rack machine (H2C) changes hotends during the print, so its carriage
    # is read as its whole rack (``flow_nozzles``).
    try:
        model = normalize_printer_model(target_model) or normalize_printer_model_id(target_model) or target_model
        query = (
            select(Printer)
            .where(func.lower(Printer.model) == model.lower())
            .where(Printer.is_active == True)  # noqa: E712
            .order_by(Printer.name)
        )
        for printer in (await db.execute(query)).scalars().all():
            if not allows(printer.id):
                continue
            status = printer_manager.get_status(printer.id)
            if status is None or not status.connected:
                continue
            flows = plan_nozzle_volume_type(
                printer_json,
                flow_nozzles(status, printer.nozzle_count, printer_json, target_model),
                used_extruders,
                target_model,
            )
            if flows:
                logger.info("Nozzle flow %s from printer %s", ",".join(flows), printer.id)
                return flows
    except Exception as exc:
        logger.warning("Nozzle flow not read from the printers, slicing as Standard: %s", exc)
    return None


# A rack hotend's type the way Bambu Studio reads it from the printer: the
# second letter of the reported code, ``HT01`` being the H3C's TPU 2.85mm
# hotend (DevCalib.cpp ``convert_to_nozzle_type``). Spelt as the CLI's
# ``extruder_nozzle_volume_type`` values.
_RACK_HOTEND_TYPES = {
    "S": STANDARD,
    "H": HIGH_FLOW,
    "E": HIGH_FLOW,
    "U": "TPU High Flow",
    "T": "TPU285",
    "B": "E3D High Flow",
}


@dataclass(frozen=True, slots=True)
class HotendRack:
    """The hotends of a printer with a hotend rack (H3C, P3C), in rack order (#3987).

    One extruder whose hotends each take their own filament: the slicer puts a
    filament on a hotend of the type it needs (TPU 2.85mm only on the TPU285
    one) when it is told the rack. Without it the slice is for one Standard
    hotend, and an H3C refuses a TPU 2.85mm file (HMS 0500-80D0).
    """

    volume_types: tuple[str, ...]
    diameters: tuple[str, ...]


def _rack_size(printer_json: str) -> int | None:
    """The hotends the printer profile's one extruder holds (``extruder_max_nozzle_count``)."""
    try:
        counts = json.loads(printer_json).get("extruder_max_nozzle_count")
    except (ValueError, TypeError, AttributeError):
        return None
    if not isinstance(counts, list) or len(counts) != 1:
        return None
    try:
        size = int(str(counts[0]))
    except ValueError:
        return None
    return size if size > 1 else None


def hotend_rack(status: object, size: int | None = None) -> HotendRack | None:
    """The rack's hotends from the printer's ``nozzle_rack``, or None.

    ``size`` is how many the printer profile says the rack holds; without it,
    every position up to the highest the printer reports. A hotend in its
    holder reports id 16 + its position; the one on the toolhead reports id 0
    and its home position as ``addr_id``. None when a position is not listed,
    or a hotend's type or diameter can't be read: a rack described wrongly
    would put a filament on the wrong hotend, so the slice then goes on as
    before.
    """
    from backend.app.services.slot_nozzle import MOUNTED_NOZZLE_ID, RACK_NOZZLE_ID_BASE

    by_position: dict[int, dict] = {}
    for entry in getattr(status, "nozzle_rack", None) or []:
        if not isinstance(entry, dict):
            continue
        nozzle_id = entry.get("id")
        addr_id = entry.get("addr_id")
        if nozzle_id == MOUNTED_NOZZLE_ID and isinstance(addr_id, int):
            by_position[addr_id] = entry
        elif isinstance(nozzle_id, int) and nozzle_id >= RACK_NOZZLE_ID_BASE:
            by_position.setdefault(nozzle_id - RACK_NOZZLE_ID_BASE, entry)
    if size is None:
        size = max(by_position, default=-1) + 1
    if size < 2:
        return None
    types: list[str] = []
    diameters: list[str] = []
    for position in range(size):
        entry = by_position.get(position)
        if entry is None:
            return None
        code = str(entry.get("type") or "").strip().upper()
        volume_type = _RACK_HOTEND_TYPES.get(code[1:2])
        diameter = str(entry.get("diameter") or "").strip()
        if volume_type is None or not re.fullmatch(r"\d+(\.\d+)?", diameter) or float(diameter) <= 0:
            return None
        types.append(volume_type)
        diameters.append(diameter)
    return HotendRack(tuple(types), tuple(diameters))


async def auto_hotend_rack(
    db: AsyncSession,
    *,
    target_model: str | None,
    printer_json: str,
    allows: Callable[[int], bool],
) -> HotendRack | None:
    """The hotend rack of the first connected printer of the model, by name, the caller may use.

    Only for a model with a hotend rack (H3C, P3C). Its size comes from the
    printer profile when that says (a Standard or cloud preset is a stub or a
    delta that usually doesn't), else from the printer. Never raises: anything
    that stops this leaves the slice as it was.
    """
    from backend.app.utils.printer_models import model_rack_ams, normalize_printer_model, normalize_printer_model_id

    if target_model is None or model_rack_ams(target_model) is None:
        return None
    size = _rack_size(printer_json)
    try:
        model = normalize_printer_model(target_model) or normalize_printer_model_id(target_model) or target_model
        query = (
            select(Printer)
            .where(func.lower(Printer.model) == model.lower())
            .where(Printer.is_active == True)  # noqa: E712
            .order_by(Printer.name)
        )
        for printer in (await db.execute(query)).scalars().all():
            if not allows(printer.id):
                continue
            status = printer_manager.get_status(printer.id)
            if status is None or not status.connected:
                continue
            rack = hotend_rack(status, size)
            if rack is not None:
                logger.info("Hotend rack %s from printer %s", ",".join(rack.volume_types), printer.id)
                return rack
    except Exception as exc:
        logger.warning("Hotend rack not read from the printers, slicing for one hotend: %s", exc)
    return None
