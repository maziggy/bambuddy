"""Weight-split math for prints that traversed >1 AMS tray mid-print.

`state.tray_change_log` records `(global_tray_id, layer_num)` tuples every
time `tray_now` changes during a print (see `bambu_mqtt.py:1861`). At
completion, both the internal Spool inventory (`usage_tracker.py`) and the
Spoolman writer (`spoolman_tracking.py`) need to split a slot's total
weight across the segments those changes define — one call site per
inventory backend, one identical splitting algorithm.

The algorithm lives here so the two callers cannot drift: #1793 came from
`spoolman_tracking` never carrying the split at all, while `usage_tracker`
had shipped it since #957 and refined it in #1771. Sharing the helper is
the structural fix; each caller wraps its own "resolve segment tray →
charge N grams" side effect.
"""

from __future__ import annotations

# Qualified-name access (``threemf_tools.mm_to_grams(...)`` rather than
# ``from … import mm_to_grams``) so ``unittest.mock.patch`` on the
# threemf_tools module lands in the helper too — the pre-refactor
# ``usage_tracker`` call site imported at call-time inside a try block,
# which had the same testability property.
from backend.app.utils import threemf_tools
from backend.app.utils.tray_ids import TrayLayout


def compute_tray_split_grams(
    tray_changes: list[tuple[int, int]],
    total_weight: float,
    slot_id: int,
    layer_usage: dict[int, dict[int, float]] | None,
    density: float,
    diameter: float,
    total_layers: int,
    last_layer_num: int,
) -> list[tuple[int, int, float]]:
    """Divide the slicer's weight using G-code extrusion or elapsed layers.

    The caller supplies the layer where this run ended. Cumulative extrusion
    yields relative weights for the observed segments. Scaling them back to
    the slicer's total keeps both inventory backends from charging extra
    when raw extrusion and the slicer estimate differ.
    """
    if not tray_changes:
        return []

    end_layer = total_layers or last_layer_num
    if not end_layer and layer_usage:
        end_layer = max(layer_usage)
    starts = [start for _, start in tray_changes]
    ends = [*starts[1:], end_layer]
    intervals = [(min(start, end_layer), min(stop, end_layer)) for start, stop in zip(starts, ends, strict=True)]

    weights: list[float] = []
    if layer_usage:
        filament_id = slot_id - 1
        for start, stop in intervals:
            before = threemf_tools.get_cumulative_usage_at_layer(layer_usage, start).get(filament_id, 0)
            after = threemf_tools.get_cumulative_usage_at_layer(layer_usage, stop).get(filament_id, 0)
            weights.append(threemf_tools.mm_to_grams(max(0.0, after - before), diameter, density))

    if not any(weights):
        weights = [max(0, stop - start) for start, stop in intervals]
        active = [index for index, (start, _) in enumerate(intervals) if start < end_layer]
        if active:
            # Preserve the layer-ratio estimate when logging started after layer zero.
            weights[active[-1]] += max(0, end_layer - sum(weights))
    if not any(weights):
        weights = [1.0] * len(tray_changes)

    total = sum(weights)
    last_used = max(index for index, weight in enumerate(weights) if weight > 0)
    total_weight = max(total_weight, 0.0)
    remaining = total_weight
    results = []
    for index, ((tray_id, _), weight) in enumerate(zip(tray_changes, weights, strict=True)):
        segment_grams = remaining if index == last_used else min(remaining, total_weight * (weight / total))
        results.append((index, tray_id, segment_grams))
        remaining -= segment_grams
    return results


def compute_file_tray_split(file_path, plate_id, tray_changes, total_weight, slot_id, total_layers, last_layer_num):
    """Read a slot's layer/material metadata and apply the shared split math."""
    layer_usage = None
    properties = {}
    try:
        layer_usage = threemf_tools.extract_layer_filament_usage_from_3mf(file_path, plate_id)
        properties = threemf_tools.extract_filament_properties_from_3mf(file_path).get(slot_id, {})
    except Exception:
        pass  # Preserve linear splitting when the optional layer metadata is unavailable.
    return compute_tray_split_grams(
        tray_changes=tray_changes,
        total_weight=total_weight,
        slot_id=slot_id,
        layer_usage=layer_usage,
        density=properties.get("density", 1.24),
        diameter=properties.get("diameter", 1.75),
        total_layers=total_layers,
        last_layer_num=last_layer_num,
    )


def _tray_filaments(raw_data: object, layout: TrayLayout) -> dict[int, tuple[str, str]]:
    if not isinstance(raw_data, dict):
        return {}

    def material_color(tray: dict) -> tuple[str, str]:
        material = str(tray.get("tray_type") or "").strip().upper()
        color = str(tray.get("tray_color") or "").strip().lstrip("#").upper()
        return material, color[:6] if len(color) in (6, 8) else ""

    filaments: dict[int, tuple[str, str]] = {}
    units = raw_data.get("ams")
    if isinstance(units, dict):
        units = units.get("ams")
    for unit in units if isinstance(units, list) else []:
        trays = unit.get("tray") if isinstance(unit, dict) else None
        for tray in trays if isinstance(trays, list) else []:
            if not isinstance(tray, dict):
                continue
            try:
                tray_id = layout.global_tray_id(int(unit["id"]), int(tray["id"]))
            except (TypeError, ValueError, KeyError):
                continue
            filaments[tray_id] = material_color(tray)
    holders = raw_data.get("vt_tray")
    if isinstance(holders, dict):
        holders = [holders]
    for tray in holders if isinstance(holders, list) else []:
        if not isinstance(tray, dict) or not isinstance(tray.get("tray_type"), str):
            continue
        try:
            tray_id = int(tray.get("id", 254))
        except (TypeError, ValueError):
            continue
        if layout.is_external(tray_id):
            filaments[tray_id] = material_color(tray)
    return filaments


def _filament_conflicts(first: tuple[str, str], second: tuple[str, str]) -> bool:
    return any(a and b and a != b for a, b in zip(first, second, strict=True))


def mapped_tray_for_slot(mapping: list | None, slot: int) -> int | None:
    tray = mapping[slot - 1] if mapping and 0 < slot <= len(mapping) else None
    return tray if type(tray) is int and tray >= 0 else None


def tray_changes_by_slot(
    log: list[tuple[int, int]],
    mapping: list | None,
    used_slots: set[int],
    raw_data: object,
    layout: TrayLayout,
) -> dict[int, list[tuple[int, int]]]:
    """Separate automatic backup switches from ordinary changes of filament slot."""
    if not log or not used_slots:
        return {}
    mapped = {slot: mapped_tray_for_slot(mapping, slot) for slot in used_slots}
    filaments = _tray_filaments(raw_data, layout)
    if not any(layout.is_external(tray) for tray in mapped.values()):
        log = [
            entry
            for index, entry in enumerate(log)
            if not (
                index < len(log) - 1
                and layout.is_external(entry[0])
                and entry[0] in filaments
                and not filaments[entry[0]][0]
            )
        ]
    first_tray, first_layer = log[0]
    logged_trays = {tray for tray, _ in log}

    if len(used_slots) == 1:
        slot = next(iter(used_slots))
        origin = mapped[slot]
        if (
            origin is not None
            and origin not in logged_trays
            and not (layout.is_external(origin) or layout.is_external(first_tray))
            and not _filament_conflicts(filaments.get(origin, ("", "")), filaments.get(first_tray, ("", "")))
        ):
            # The entry says "tray X is active from layer N on". At any layer that
            # is a split: the mapped tray fed before N, X fed the rest. Returning
            # nothing here left the whole estimate on the mapped tray and let the
            # remain% fallback book the backup tray on top (#627, upstream #3840).
            if first_layer > 1:
                return {slot: [(origin, 0), *log]}
            if first_layer == 1:
                return {slot: [(origin, 0), (first_tray, 0), *log[1:]]}
        return {slot: log} if len(log) > 1 else {}

    owner: dict[int, int] = {}
    feeds: dict[int, list[tuple[int, int]]] = {}
    for slot, tray in mapped.items():
        if tray is None or tray in owner:
            return {}
        owner[tray] = slot
        feeds[slot] = [(tray, 0)]

    if first_tray not in owner and not layout.is_external(first_tray) and first_layer == 1:
        candidates = [
            slot
            for slot, feeds_for_slot in feeds.items()
            if (origin := feeds_for_slot[0][0]) not in logged_trays
            and not layout.is_external(origin)
            and not _filament_conflicts(filaments.get(first_tray, ("", "")), filaments.get(origin, ("", "")))
        ]
        if len(candidates) == 1:
            slot = candidates[0]
            owner[first_tray] = slot
            feeds[slot].append((first_tray, 0))

    previous = None
    leading = None
    returned_slots: set[int] = set()
    for tray, layer in log:
        slot = owner.get(tray)
        if slot is None:
            if previous is None:
                leading = layer
                continue
            if layout.is_external(tray):
                return {}
            original_info = filaments.get(feeds[previous][0][0], ("", ""))
            backup_info = filaments.get(tray, ("", ""))
            if _filament_conflicts(original_info, backup_info):
                return {}
            owner[tray] = slot = previous
        if previous is None and leading is not None and leading != layer:
            return {}
        if feeds[slot][-1][0] != tray:
            if any(old == tray for old, _ in feeds[slot]):
                if slot in returned_slots:
                    return {}
                returned_slots.add(slot)
            feeds[slot].append((tray, layer))
        previous = slot
    return {slot: changes for slot, changes in feeds.items() if len(changes) > 1}
