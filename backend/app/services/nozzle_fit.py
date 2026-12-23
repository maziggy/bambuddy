"""Print each filament from a nozzle of the size the slice is for (#3814).

A dual-nozzle printer can carry two nozzle sizes, an H2D with 0.2 mm on the
left and 0.4 mm on the right. Without a filament map the slicer picks the
sides itself (Bambu Studio's CLI puts every filament on extruder 1,
OrcaSlicer spreads them over both, #4054), so a slice with "Bambu Lab H2D 0.4
nozzle" came out as G-code for a 0.4 nozzle run through the 0.2 one, with no
warning. The spool plan (``filament_map``) never looked at sizes either.

Here the map is fitted to the nozzles of the printer the slice is for: a
filament on a side whose nozzle is not the profile's size moves to the other
side when that one is. A side Bambuddy has no size for is never judged, a
filament the caller placed by hand is never moved, and when neither side fits
nothing moves: the start guard then names the mismatch (``print_scheduler``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.printer import Printer
from backend.app.services.filament_map import AUX_EXTRUDER, HOME_EXTRUDER
from backend.app.services.nozzle_volume_type import FittedNozzle, _same_size, fitted_nozzles, profile_extruders
from backend.app.services.printer_manager import printer_manager

logger = logging.getLogger(__name__)

# What a filament_map entry of 0 asks for: Bambuddy picks the side (#3814).
AUTO_EXTRUDER = 0


def side_fits(printer_json: str, fitted: Sequence[FittedNozzle], model: str | None) -> dict[int, bool | None] | None:
    """Per 1-based slicer extruder: True when its nozzle is the profile's size,
    False when it is another size, None when the printer does not say.

    None for a profile without two extruders, or one this cannot read.
    """
    extruders = profile_extruders(printer_json, model)
    if extruders is None or len(extruders) != 2:
        return None
    by_id = {n.extruder_id: n for n in fitted}
    fits: dict[int, bool | None] = {}
    for index, (size, mqtt_id) in enumerate(extruders, start=1):
        nozzle = by_id.get(mqtt_id)
        fits[index] = None if nozzle is None or nozzle.diameter is None else _same_size(nozzle.diameter, size)
    return fits


def fit_filament_map(
    printer_json: str,
    filament_map: list[int] | None,
    filament_count: int,
    fitted: Sequence[FittedNozzle],
    *,
    model: str | None = None,
    used_slots: set[int] | None = None,
    locked: set[int] | frozenset[int] = frozenset(),
) -> list[int] | None:
    """``filament_map`` with every filament on a side of the profile's nozzle size.

    ``filament_map`` is the map so far, ``None`` when the slicer is left to
    pick the sides; it is then fitted as all on extruder 1. ``used_slots``
    are the 1-based slots the plate prints with, ``None`` for all; a stand-in
    for an unused slot stays where it is. ``locked`` are the 0-based
    filaments the caller placed by hand.

    Returns ``filament_map`` itself when nothing moves and the sizes leave
    the sides open, so a slice on a printer whose nozzles both fit is sent
    exactly as before. Without a map, when the sizes decide the side (one
    fits, the other does not), the fitted map is returned even when nothing
    moved: the slicer left to itself may put a filament on the other side
    (OrcaSlicer does, #4054).
    """
    fits = side_fits(printer_json, fitted, model)
    if fits is None or filament_count < 1:
        return filament_map
    base = list(filament_map) if filament_map else [HOME_EXTRUDER] * filament_count
    if len(base) != filament_count:
        return filament_map
    moved = list(base)
    for i, side in enumerate(base):
        if i in locked or (used_slots is not None and (i + 1) not in used_slots):
            continue
        other = AUX_EXTRUDER if side == HOME_EXTRUDER else HOME_EXTRUDER
        if fits.get(side) is False and fits.get(other) is True:
            moved[i] = other
    if moved != base or (filament_map is None and _sizes_decide(fits)):
        return moved
    return filament_map


def _sizes_decide(fits: dict[int, bool | None]) -> bool:
    """Whether one side has the profile's nozzle size and the other another size."""
    return sorted(v for v in fits.values() if v is not None) == [False, True]


def _constrains(printer_json: str, nozzles: Sequence[FittedNozzle], model: str | None) -> bool:
    """Whether a printer's nozzles rule out a side: one has another size than the profile's."""
    fits = side_fits(printer_json, nozzles, model)
    return fits is not None and any(v is False for v in fits.values())


def used_extruders(filament_map: list[int] | None, filament_count: int, used_slots: set[int] | None) -> set[int]:
    """The 1-based slicer extruders a slice with ``filament_map`` prints from."""
    sides = filament_map or [HOME_EXTRUDER] * filament_count
    return {side for i, side in enumerate(sides) if used_slots is None or (i + 1) in used_slots} or {HOME_EXTRUDER}


async def fitted_nozzles_for(
    db: AsyncSession,
    *,
    target_model: str | None,
    allows: Callable[[int], bool],
) -> list[tuple[str, list[FittedNozzle]]]:
    """The fitted nozzles of each printer a dual-nozzle slice may print on, with its name.

    Every connected printer of the model, by name, that reports a size for
    each nozzle, among those ``allows`` lets through: the caller's printer
    scope, narrowed to the target printer when there is one (#1727). Empty
    for any other model, a nozzle rack (H2C, which fetches the size a part
    needs), when no such printer is connected, or on any error.
    """
    from backend.app.utils.printer_models import (
        is_dual_nozzle_model,
        is_nozzle_rack_model,
        normalize_printer_model,
        normalize_printer_model_id,
    )

    if not is_dual_nozzle_model(target_model) or is_nozzle_rack_model(target_model):
        return []
    found: list[tuple[str, list[FittedNozzle]]] = []
    try:
        model = normalize_printer_model(target_model) or normalize_printer_model_id(target_model) or target_model
        query = (
            select(Printer)
            .where(func.lower(Printer.model) == str(model).lower())
            .where(Printer.is_active == True)  # noqa: E712
            .order_by(Printer.name)
        )
        for printer in (await db.execute(query)).scalars().all():
            if not allows(printer.id):
                continue
            status = printer_manager.get_status(printer.id)
            if status is None or not status.connected:
                continue
            nozzles = fitted_nozzles(status, 2)
            if len(nozzles) == 2 and all(n.diameter for n in nozzles):
                found.append((printer.name, nozzles))
    except Exception as exc:
        logger.warning("Fitted nozzle sizes not read, slicing with the map as it is: %s", exc)
        return []
    return found


def fit_for_printers(
    printer_json: str,
    filament_map: list[int] | None,
    filament_count: int,
    printers: Sequence[tuple[str, Sequence[FittedNozzle]]],
    **kwargs,
) -> list[int] | None:
    """``fit_filament_map`` for every printer the slice may print on, when they agree.

    A slice without a target printer (the Slice dialog, a pipeline for a
    printer class) may print on any of them. When their nozzles call for
    different sides, no one map suits them all, so the map stays as it is
    and the queue sends the file to a printer whose nozzles fit it. A printer
    whose nozzles both fit, or whose sizes are unknown, suits any map and has
    no say (#4054).
    """
    model = kwargs.get("model")
    deciding = [(name, nozzles) for name, nozzles in printers if _constrains(printer_json, nozzles, model)]
    fitted = [
        fit_filament_map(printer_json, filament_map, filament_count, nozzles, **kwargs) for _, nozzles in deciding
    ]
    if not fitted or any(f != fitted[0] for f in fitted[1:]):
        return filament_map
    return fitted[0]


def side_open(
    printer_json: str,
    printers: Sequence[tuple[str, Sequence[FittedNozzle]]],
    side: int,
    model: str | None = None,
) -> bool:
    """Whether no printer the slice may print on has another size than the profile's on ``side``.

    The loaded-spool placement of a single filament (#3814) decides only what
    the sizes leave open: it never puts the filament on a nozzle of the
    wrong size.
    """
    for _, nozzles in printers:
        fits = side_fits(printer_json, nozzles, model)
        if fits is not None and fits.get(side) is False:
            return False
    return True
