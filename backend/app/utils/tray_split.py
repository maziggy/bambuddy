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
from backend.app.utils.tray_ids import RACK_EXTERNAL_IDS


def whole_print_gcode_grams(
    layer_usage: dict[int, dict[int, float]] | None, slot_id: int, density: float, diameter: float
) -> float:
    """The G-code's grams of one slot over the whole print, 0 without per-layer data.

    The split prices every segment but the last in the G-code's grams and
    gives the last the rest, so a finished print is split on this total and
    scaled to the slicer's grams after, as a stopped one is split on the
    G-code's total up to its stop layer (#3317). Split on the slicer's grams,
    an early segment the G-code prices higher leaves the spool loaded last
    short, or with nothing (#3322).
    """
    if not layer_usage:
        return 0.0
    mm = threemf_tools.get_cumulative_usage_at_layer(layer_usage, max(layer_usage)).get(slot_id - 1, 0)
    return threemf_tools.mm_to_grams(mm, diameter, density)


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
    """Split ``total_weight`` for a single slice slot across tray segments.

    ``tray_changes`` is the ordered list ``[(global_tray_id, seg_start_layer), ...]``
    exactly as it appears in ``state.tray_change_log``. The last segment
    runs to the end of the print; every other segment ends at the next
    entry's ``seg_start_layer``.

    Preference order for per-segment grams — matches ``usage_tracker`` so
    both inventory backends split identically:

    1. **G-code cumulative extrusion** (``layer_usage``, indexed by 0-based
       filament id). Precise: uses the mm actually consumed between
       ``seg_start_layer`` and the next segment's start, then converts via
       Spoolman-authoritative ``density`` / ``diameter``.
    2. **Linear layer-ratio** — ``total_weight * segment_layers / denom``,
       with ``denom = total_layers or last_layer_num``. Firmware on P1S
       (observed) resets ``total_layer_num`` to 0 at print end, so the
       captured ``last_layer_num`` is the durable denominator (see
       ``usage_tracker.py:1132``). #1771 addressed the pre-fix behaviour
       of dumping everything onto the last segment.
    3. **Equal-split** — when neither denominator is available (server
       restart mid-print, missing state). Wrong but bounded — the last
       segment absorbs any rounding drift via the ``is_last`` branch.

    Returns ``[(seg_idx, global_tray_id, segment_grams)]``. Empty when
    ``tray_changes`` is empty; the caller decides whether to fall through
    to single-tray attribution (``len(tray_changes) <= 1``).
    """
    if not tray_changes:
        return []

    filament_id = slot_id - 1
    n_segments = len(tray_changes)
    denom = total_layers or last_layer_num
    results: list[tuple[int, int, float]] = []
    sum_previous = 0.0

    for seg_idx, (tray_global, seg_start_layer) in enumerate(tray_changes):
        is_last = seg_idx + 1 >= n_segments

        if is_last:
            # Never below 0: an earlier segment priced above the total would
            # otherwise give the spool loaded last negative grams (#3322).
            segment_grams = max(0.0, total_weight - sum_previous)
        elif layer_usage:
            seg_end_layer = tray_changes[seg_idx + 1][1]
            mm_at_start = threemf_tools.get_cumulative_usage_at_layer(layer_usage, seg_start_layer).get(filament_id, 0)
            mm_at_end = threemf_tools.get_cumulative_usage_at_layer(layer_usage, seg_end_layer).get(filament_id, 0)
            segment_grams = threemf_tools.mm_to_grams(mm_at_end - mm_at_start, diameter, density)
        else:
            seg_end_layer = tray_changes[seg_idx + 1][1]
            if denom > 0:
                segment_grams = total_weight * (seg_end_layer - seg_start_layer) / denom
            else:
                segment_grams = total_weight / n_segments

        sum_previous += segment_grams
        results.append((seg_idx, tray_global, segment_grams))

    return results


def _norm_colour(raw: object) -> str:
    """``RRGGBB`` upper-case: no ``#``, no alpha. Anything else reads as unknown."""
    if not isinstance(raw, str):
        return ""
    colour = raw.strip().lstrip("#").upper()
    return colour[:6] if len(colour) == 8 else colour


def tray_filaments_from_raw(raw_data: object, layout) -> dict[int, tuple[str, str]]:
    """``{global_tray_id: (TRAY_TYPE, RRGGBB)}`` from a printer's MQTT state.

    Feeds the material and colour check of :func:`slot_tray_changes`. An empty
    tray, or one the payload names badly, reads as ``("", "")`` or is left out:
    unknown, which never blocks a split. Free-form MQTT data, so a malformed
    unit or tray costs only that entry.
    """
    if not isinstance(raw_data, dict):
        return {}
    filaments: dict[int, tuple[str, str]] = {}

    def _add(global_tray_id: int, tray: dict) -> None:
        tray_type = tray.get("tray_type")
        tray_type = tray_type.strip().upper() if isinstance(tray_type, str) else ""
        filaments[global_tray_id] = (tray_type, _norm_colour(tray.get("tray_color")))

    units = raw_data.get("ams") or []
    if isinstance(units, dict):  # also stored as the push's {"ams": [...]}
        units = units.get("ams") or []
    for unit in units if isinstance(units, list) else []:
        if not isinstance(unit, dict):
            continue
        for tray in unit.get("tray") or []:
            if not isinstance(tray, dict):
                continue
            try:
                ams_id, tray_id = int(unit.get("id", "")), int(tray.get("id", ""))
            except (TypeError, ValueError):
                continue
            _add(layout.tray_from_slot_key(ams_id, tray_id), tray)
    vt_trays = raw_data.get("vt_tray") or []
    for tray in [vt_trays] if isinstance(vt_trays, dict) else vt_trays if isinstance(vt_trays, list) else []:
        if not isinstance(tray, dict):
            continue
        try:
            _add(int(tray.get("id", 254)), tray)
        except (TypeError, ValueError):
            continue
    return filaments


_SHARED = -1  # owner of a tray two used slots are mapped to


def drop_empty_external_entries(
    tray_changes: list,
    mapped_trays: list,
    tray_filaments: dict[int, tuple[str, str]],
) -> list:
    """The log without external-holder entries that fed nothing (#3860).

    An X2D whose AMS tray runs out reports ``tray_now`` 254 for the few
    layers until the backup is loaded: the run-out tray's filament still in
    the tube, not a spool on the external holder. Split as it stands, that
    entry took those layers to a holder with no spool, and when it opened
    the log it also kept the run-out tray out of the split. Dropped, its
    layers stay with the tray before it. Only while the print maps no
    external spool, the printer reports the holder with no filament, and
    another tray is loaded after it (the backup): a fed external spool, an
    H2S or A2L logging its idle AMS slot while the external one feeds, or a
    spool of no set type fed from a sensorless holder (A1, P1, X1) after a
    runout without backup, which is the last entry, keep the log as it is.
    """
    if not tray_changes or any(
        isinstance(tray, int) and not isinstance(tray, bool) and tray in RACK_EXTERNAL_IDS
        for tray in mapped_trays or []
    ):
        return tray_changes
    kept = []
    last = len(tray_changes) - 1
    for index, entry in enumerate(tray_changes):
        try:
            tray = int(entry[0])
        except (TypeError, ValueError, IndexError):
            kept.append(entry)
            continue
        # Empty by the printer's own report: a holder the state does not show
        # is unknown, and unknown never decides here.
        if index < last and tray in RACK_EXTERNAL_IDS and tray in tray_filaments and not tray_filaments[tray][0]:
            continue
        kept.append(entry)
    return kept


def slot_filaments_from_usage(filament_usage: list | None) -> dict[int, tuple[str, str]]:
    """``{slot_id: (TYPE, RRGGBB)}`` from the slicer's per-slot usage (``type``, ``color``)."""
    filaments: dict[int, tuple[str, str]] = {}
    for usage in filament_usage or []:
        if not isinstance(usage, dict) or not isinstance(usage.get("slot_id"), int):
            continue
        material = usage.get("type")
        material = material.strip().upper() if isinstance(material, str) else ""
        filaments[usage["slot_id"]] = (material, _norm_colour(usage.get("color")))
    return filaments


def _filaments_differ(a: tuple[str, str], b: tuple[str, str]) -> bool:
    """Both known and not the same filament; unknown values (an emptied tray may report nothing) do not count."""
    return all(a) and all(b) and a != b


def _slot_filament(
    slot_id: int,
    mapped_tray: int,
    tray_filaments: dict[int, tuple[str, str]],
    slot_filaments: dict[int, tuple[str, str]],
) -> tuple[str, str]:
    """A slot's filament: its mapped tray's, else the slicer's (a run-out tray may report nothing)."""
    filament = tray_filaments.get(mapped_tray, ("", ""))
    return filament if all(filament) else slot_filaments.get(slot_id, ("", ""))


def _backup_from_the_start(
    tray: int,
    mapped: dict[int, int],
    owner: dict[int, int],
    logged: set[int],
    tray_filaments: dict[int, tuple[str, str]],
    slot_filaments: dict[int, tuple[str, str]],
) -> int | None:
    """The slot ``tray`` fed from the start as its backup, else None (#3840).

    The slot that ran out before the print began is the one whose mapped tray
    the log never names. When that is one slot, it is the one, unless the
    filaments are known and differ; when several, only the one with
    ``tray``'s filament (known, and a single match) is.
    """
    # A tray two slots share ran out for both: which one the backup fed,
    # nothing says. An external spool is never an AMS backup's slot, and on an
    # H2S or A2L a mixed print logs the idle AMS slot while it feeds, not 254.
    candidates = [
        slot_id
        for slot_id, mapped_tray in mapped.items()
        if mapped_tray not in logged and owner.get(mapped_tray) != _SHARED and mapped_tray not in RACK_EXTERNAL_IDS
    ]
    filament = tray_filaments.get(tray, ("", ""))
    if len(candidates) == 1:
        slot_id = candidates[0]
        own = _slot_filament(slot_id, mapped[slot_id], tray_filaments, slot_filaments)
        return None if _filaments_differ(filament, own) else slot_id
    if not all(filament):
        return None
    matches = [
        slot_id
        for slot_id in candidates
        if _slot_filament(slot_id, mapped[slot_id], tray_filaments, slot_filaments) == filament
    ]
    return matches[0] if len(matches) == 1 else None


def single_slot_backup_start(
    tray_changes: list,
    slot_id: int,
    slot_to_tray: list | None,
    tray_filaments: dict[int, tuple[str, str]],
    slot_filaments: dict[int, tuple[str, str]] | None = None,
) -> list:
    """The log of a single-filament print, its mapped tray put first if it ran out before the start (#3840).

    The printer finds the mapped tray empty, loads the AMS backup instead at
    the first layer, and the log opens with that tray; the mapped tray it
    never names. Split as it stands, one entry long, the whole print went to
    the mapped tray's spool by the mapping. Starting it at ``(mapped, 0)``
    lets the split give the backup the print. Unchanged when the log names
    the mapped tray, opens at layer 0 (a tray left loaded from the previous
    print), with an external spool on either side (an H2S or A2L logs its idle
    AMS slot while the external spool feeds a mixed print), or with a tray of
    another filament. An empty external holder's entry is dropped first
    (:func:`drop_empty_external_entries`, #3860), so a tray that ran out
    mid-print with the X2D's passing 254 before its backup still comes first.
    """
    mapped = slot_to_tray[slot_id - 1] if slot_to_tray and 0 < slot_id <= len(slot_to_tray) else None
    if not isinstance(mapped, int) or isinstance(mapped, bool) or mapped < 0 or mapped in RACK_EXTERNAL_IDS:
        return tray_changes
    tray_changes = drop_empty_external_entries(tray_changes, [mapped], tray_filaments)
    if not tray_changes:
        return tray_changes
    try:
        trays = [int(entry[0]) for entry in tray_changes]
        first, layer = int(tray_changes[0][0]), int(tray_changes[0][1])
    except (TypeError, ValueError, IndexError):
        return tray_changes
    if mapped in trays or layer <= 0 or first in RACK_EXTERNAL_IDS:
        return tray_changes
    own = _slot_filament(slot_id, mapped, tray_filaments, slot_filaments or {})
    if _filaments_differ(tray_filaments.get(first, ("", "")), own):
        return tray_changes
    return [(mapped, 0), *tray_changes]


def slot_tray_changes(
    tray_changes: list,
    slot_to_tray: list | None,
    used_slot_ids: list[int],
    tray_filaments: dict[int, tuple[str, str]],
    slot_filaments: dict[int, tuple[str, str]] | None = None,
) -> tuple[dict[int, list[tuple[int, int]]], str | None]:
    """Each slot's own tray changes in a multi-filament print (#3650).

    Root: in a print with several filaments ``tray_now`` moves on every colour
    change, so ``tray_change_log`` cannot be split per slot the way the
    single-filament path splits it (#957, #1793) — every slot would be charged
    for the other slots' segments. An AMS backup switch still shows up in that
    log, though, as the one kind of entry that loads a tray **outside** the
    print's mapping: the backup tray was never assigned a slot.

    Logic: a mapped tray belongs to its slot. An unmapped tray, the first time
    it is loaded, continues the slot of the entry right before it — the slot
    whose spool ran out — and stays with that slot for the rest of the print,
    because every later colour change back to that slot loads it directly (so
    "the entry before it" is only meaningful on its first load). A second
    runout onto a third tray chains the same way. As a cheap check, the backup
    tray must not report a different material or colour than the slot's mapped
    tray: AMS backup only switches between identical filaments. Unknown values
    (an emptied tray may report nothing) do not block.

    Entries before the first mapped tray are what was still loaded from the
    previous print; at the layer the print's own first tray was loaded they
    consumed nothing and are skipped. Except the backup of a slot whose mapped
    tray ran out before the print began (#3840): the printer finds the tray
    empty, loads the backup instead during the first layer, and the log opens
    with it and never names the empty tray. That names the slot: the one
    whose mapped tray the log lacks, unless the filaments are known and
    differ (``slot_filaments``, the slicer's, stand in for a mapped tray that
    reports nothing). Several such slots: the one with the backup's filament,
    if only one has it. Otherwise it stays a leftover.

    Returns ``(per_slot, reason)``. ``per_slot`` holds only the slots that
    changed trays, each list starting with ``(mapped_tray, 0)`` and shaped
    like ``tray_change_log`` so :func:`compute_tray_split_grams` takes it
    as is. ``reason`` is set when the log does not fit this pattern (a used
    slot the mapping names no tray for, an unmapped tray with no slot before
    it, a tray shared by two slots, a filament mismatch, a leftover tray that
    ran past layer 0, a slot alternating between two trays); the caller then
    attributes by mapping alone, as before #3650, and ``per_slot`` is empty.

    Rejected: matching the backup to a slot by material and colour alone. Two
    slots of a print may hold the same filament, and the order of the log is
    the evidence of which one ran out. A backup the log opens with has none
    before it; the mapped tray the log never names is the evidence then.
    """
    if not slot_to_tray or len(used_slot_ids) < 2:
        return {}, None

    owner: dict[int, int] = {}
    mapped: dict[int, int] = {}
    for slot_id in used_slot_ids:
        tray = slot_to_tray[slot_id - 1] if 0 < slot_id <= len(slot_to_tray) else None
        if not isinstance(tray, int) or isinstance(tray, bool) or tray < 0:
            # The slot fed from somewhere the mapping does not name (an
            # external spool as -1, #3166): that tray would read as a backup.
            return {}, f"slot {slot_id} has no tray in the mapping {slot_to_tray}"
        mapped[slot_id] = tray
        owner[tray] = _SHARED if tray in owner else slot_id

    current = dict(mapped)
    per_slot: dict[int, list[tuple[int, int]]] = {slot_id: [(tray, 0)] for slot_id, tray in mapped.items()}
    # Times a slot went back to a tray it had left. Once is a refilled tray
    # loaded again; a slot alternating between two trays is a misread colour
    # change (a runout caught while loading, the backup credited to the slot
    # printing before it), not a backup chain.
    returns: dict[int, int] = {}
    prev_slot: int | None = None
    leading_layer: int | None = None
    started = False

    entries: list[tuple[int, int]] = []
    for entry in drop_empty_external_entries(tray_changes or [], list(mapped.values()), tray_filaments):
        try:
            entries.append((int(entry[0]), int(entry[1])))
        except (TypeError, ValueError, IndexError):
            return {}, f"unreadable tray_change_log entry {entry!r}"

    # The log opens with trays outside the mapping. The last of them is the
    # backup of a slot that ran out before the print began (#3840) when the
    # printer was seen loading it during the print, past layer 0. A tray at
    # layer 0 is the one left loaded from the previous print, and with a load
    # missed (a dropped connection) it would be all the log has: a leftover,
    # as before.
    lead = next((i for i, (tray, _layer) in enumerate(entries) if tray in owner), len(entries))
    if lead:
        tray, layer = entries[lead - 1]
        # Earlier ones at another layer than it fed before it: the loop
        # below turns that down, as it always did.
        if layer > 0 and tray not in RACK_EXTERNAL_IDS:
            logged = {logged_tray for logged_tray, _layer in entries}
            backup_of = _backup_from_the_start(tray, mapped, owner, logged, tray_filaments, slot_filaments or {})
            if backup_of is not None:
                owner[tray] = backup_of

    for tray, layer in entries:
        slot = owner.get(tray)
        if slot is None:
            if not started:
                leading_layer = layer
                continue
            if prev_slot is None or prev_slot == _SHARED:
                return {}, f"tray {tray} is in no slot and follows no single slot"
            new_fil = tray_filaments.get(tray, ("", ""))
            old_fil = tray_filaments.get(mapped[prev_slot], ("", ""))
            for new, old, what in ((new_fil[0], old_fil[0], "material"), (new_fil[1], old_fil[1], "colour")):
                if new and old and new != old:
                    return (
                        {},
                        f"tray {tray} {what} {new} differs from slot {prev_slot}'s tray {mapped[prev_slot]} ({old})",
                    )
            owner[tray] = prev_slot
            slot = prev_slot
        if not started:
            if leading_layer is not None and leading_layer != layer:
                return {}, f"a tray outside the mapping fed until layer {layer} before the print's first tray"
            started = True
        if slot == _SHARED:
            prev_slot = _SHARED
            continue
        if tray != current[slot]:
            if any(earlier == tray for earlier, _ in per_slot[slot]):
                returns[slot] = returns.get(slot, 0) + 1
                if returns[slot] > 1:
                    return {}, f"slot {slot} keeps alternating between trays {sorted({t for t, _ in per_slot[slot]})}"
            per_slot[slot].append((tray, layer))
            current[slot] = tray
        prev_slot = slot

    return {slot_id: changes for slot_id, changes in per_slot.items() if len(changes) > 1}, None
