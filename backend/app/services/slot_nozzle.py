"""Which nozzle does this AMS slot feed, and how wide is it?

Every path that configures a slot needs the same two facts: the extruder the
slot feeds, and that nozzle's diameter. Both the filament preset and the K
profile are stored per nozzle diameter, so getting the diameter wrong silently
selects the wrong preset *and* the wrong K value -- and before this module the
answer was worked out independently in seven places, each with ``nozzles[0]``
hard-coded as the diameter for every slot on the machine.

``nozzles[0]`` is correct on a single-nozzle printer and correct on a
dual-nozzle printer with the same size fitted both sides, which is why it has
survived. It is wrong the moment someone fits a 0.4 and a 0.2, which is exactly
the machine this feature exists for.

## Which array index belongs to which extruder

``PrinterState.nozzles`` is filled by two different MQTT parsers that use
opposite conventions, and this module is where that is resolved once:

* The **H2/X2 path** (``bambu_mqtt`` ~5100) writes ``nozzles[nozzle["id"]]``
  straight from ``device.nozzle.info``, i.e. indexed by physical nozzle id.
* The **legacy path** (~5013) writes left -> ``nozzles[0]``, right ->
  ``nozzles[1]``, which is the reverse of the extruder ids (extruder 0 is the
  RIGHT hotend).

**MEASURED 2026-08-27 on an H2D with 0.4 high flow LEFT and 0.6 high flow
RIGHT: ``nozzles[0]`` read 0.6 -- the right hotend, which is extruder 0.** So
the array is indexed by extruder id, and the H2 convention (physical nozzle id N
sits on extruder N) is the one that holds.

The legacy branch cannot govern a real dual-nozzle machine anyway: every model
in ``DUAL_NOZZLE_MODELS`` is H2-series or X2D, all of which report
``device.nozzle.info``, and ``left_nozzle_diameter`` appears nowhere in any
captured log or wire trace. On a single-nozzle printer both conventions agree
that index 0 is the only nozzle.

The distinction is invisible on a machine with matching nozzles, since both
conventions then return the same string -- which is why it went unnoticed for so
long, and why this is the single place to change if a future model contradicts
it.

## Printers with a hotend rack

On an H3C or P3C a slot does not feed "the extruder": rack AMS slot ``k`` and
external input ``255 - k`` feed hotend ``k`` and no other
(``DevAmsTray::get_nozzle_addr_id`` in Bambu Studio), and the nine hotends can
differ in size and flow. ``nozzles[0]`` is only the one on the toolhead at the
moment, so a slot of a 0.6 hotend was given the 0.4 presets and K profiles
while a 0.4 was mounted. ``rack_hotend_for_slot`` finds the slot's own hotend.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from backend.app.utils.fts_routing import slot_extruder
from backend.app.utils.printer_models import is_dual_nozzle_model
from backend.app.utils.tray_ids import (
    EXTERNAL_AMS_ID,
    TrayLayout,
    external_hotend,
    external_tray_id,
    is_rack_ams,
)

logger = logging.getLogger(__name__)

# How far two nozzle sizes may differ and still be one size: "0.4" against
# "0.40" and float noise, well inside the 0.2 mm between real sizes.
NOZZLE_DIAMETER_TOLERANCE = 0.05

# What a printer that has told us nothing is assumed to have fitted. Matches
# the default every call site used before this module existed.
DEFAULT_NOZZLE_DIAMETER = "0.4"

# A rack hotend's id in the printer's nozzle list, and its ``nozzle_pos`` in a
# calibration entry: 16 + its rack position (Studio's ``0x10 | addr_id``).
RACK_NOZZLE_ID_BASE = 16
# The id the hotend on the toolhead reports instead; ``addr_id`` keeps its position.
MOUNTED_NOZZLE_ID = 0


@dataclass(frozen=True)
class SlotNozzle:
    """The nozzle an AMS slot feeds."""

    # None when the printer has not said which extruder this slot feeds. Callers
    # that must have a number use ``extruder_or_default``; callers that store a
    # row keep the None so "unknown" is not written as "the right-hand nozzle".
    extruder: int | None
    diameter: str
    # The flow as ``normalise_flow`` gives it ("HS", "HH", "HU", "HT", "HB"), or
    # None when the printer has not said.
    flow: str | None = None
    # On a printer with a hotend rack, the hotend this slot feeds, as a K
    # profile names it: 16 + its rack position. None on every other printer.
    nozzle_pos: int | None = None

    @property
    def extruder_or_default(self) -> int:
        """0 when unknown -- correct on a single-nozzle machine, a guess on a dual."""
        return 0 if self.extruder is None else self.extruder

    def flow_matches(self, stored_flow: str | None) -> bool:
        """Whether a stored K profile's flow type applies to this nozzle.

        Unknown on either side matches anything, and that is the load-bearing
        case rather than a nicety:

        * Every K profile stored before this existed has NULL here, so a strict
          comparison would stop applying all of them at once.
        * An X1C declares no flow on any calibration entry -- measured: all
          eight come back with ``nozzle_id: ''`` -- so profiles saved from one
          have nothing truthful to store. Treating "no answer" as "Standard"
          and then filtering on it would break the moment a high-flow nozzle is
          fitted to a machine whose table never mentioned flow.

        Once BOTH sides do declare one, they have to agree: a K value measured
        on a high-flow nozzle is not a fact about a standard one, the same way
        a 0.6 measurement says nothing about a 0.4.
        """
        if not stored_flow or not self.flow:
            return True
        return normalise_flow(stored_flow) == self.flow

    def hotend_matches(self, stored_nozzle_pos: int | None) -> bool:
        """Whether a stored K profile's rack nozzle is the one this slot feeds.

        Unknown on either side matches, as with the flow: every row stored
        before the nozzle was recorded has NULL, and so has every row of a
        printer without a rack. Once both sides name a hotend they have to
        agree -- two rack hotends of one size and flow each have their own
        calibration, and a spool moved from one slot to another must not take
        the first hotend's profile along (#3828).
        """
        if stored_nozzle_pos is None or self.nozzle_pos is None:
            return True
        return stored_nozzle_pos == self.nozzle_pos

    def applies(self, stored) -> bool:
        """Whether a stored K-profile row (flow in ``nozzle_type``, hotend in ``nozzle_pos``) is for this nozzle."""
        return self.flow_matches(getattr(stored, "nozzle_type", None)) and self.hotend_matches(
            getattr(stored, "nozzle_pos", None)
        )


# The second letter of a nozzle type and the flow it means, as Bambu Studio
# reads it (``_str2_nozzle_flow_type`` in DevNozzleSystem.cpp), each as the two
# letters a calibration entry files that flow under (``_generate_nozzle_id``):
# HS Standard, HH High Flow, HU TPU High Flow, HT TPU 2.85 mm, HB E3D High Flow.
#
# Studio also folds A and X into Standard and E into High Flow. They stay
# unknown here: unknown matches any stored profile, and no printer reporting
# them has been checked for what its calibration entries say.
_FLOW_BY_LETTER = {
    "S": "HS",
    "H": "HH",
    "U": "HU",
    "T": "HT",
    "B": "HB",
}
_FLOW_CODE = re.compile(r"^H([A-Z])(?:\d\d|$)")


def normalise_flow(raw: str | None) -> str | None:
    """The flow-type code in a nozzle id or type string, or None.

    Both spellings reduce to the same two letters, which is the whole point:
    a calibration entry files its nozzle as ``HH00-0.4`` / ``HS00-0.4`` while
    the fitted nozzle reports its type as ``HH01`` -- measured on an H2D, and
    the reason this compares two characters rather than four. The trailing
    digits are a hardware variant the calibration table normalises to ``00``.

    An H3C's TPU hotend reports ``HT01`` (#3828): a flow of its own, so a
    Standard nozzle's profile of the same size is not that hotend's. A nozzle
    material spelled out (``hardened_steel``) names no flow.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip().upper()
    # Standard and High Flow by their first two letters alone, as before the
    # other three were read, so nothing that was a flow stops being one.
    if text[:2] in ("HH", "HS"):
        return text[:2]
    match = _FLOW_CODE.match(text)
    return _FLOW_BY_LETTER.get(match.group(1)) if match else None


def reports_two_nozzles(state) -> bool:
    """Whether the live state shows a dual-nozzle printer.

    Decides which extruder an external spool feeds (254 = left = extruder 1,
    255 = right = extruder 0). ``ams_extruder_map`` alone is not enough: it is
    derived from AMS info bits, so a dual-nozzle printer with no AMS reports an
    empty map, and its external spools then matched no nozzle (#2771).

    ``nozzles`` is always a two-entry list (the state seeds two empty stubs), so
    its length proves nothing; only a populated diameter on the second entry
    means real hardware. The other two signals cover firmware revisions that
    surface one but not the other: a populated ``ams_extruder_map`` is
    dual-nozzle by construction, and so is more than one ``vt_tray`` entry,
    since single-nozzle printers expose exactly one external feed.
    """
    raw_data = getattr(state, "raw_data", None) or {}
    nozzles = getattr(state, "nozzles", None) or []
    vt_trays = raw_data.get("vt_tray") or []
    return bool(
        (len(nozzles) > 1 and getattr(nozzles[1], "nozzle_diameter", ""))
        or raw_data.get("ams_extruder_map")
        # isinstance, because a dict here would count its keys as trays. An
        # H3C's one input per hotend is not a second extruder.
        or (isinstance(vt_trays, list) and len(vt_trays) > 1 and not TrayLayout.from_units(None, vt_trays).rack)
    )


def nozzle_flow_for_extruder(state, extruder: int | None, model: str | None = None) -> str | None:
    """The flow type fitted to ``extruder``, or None when the printer is silent.

    Read from the same array as the diameter and indexed the same way. A
    printer that reports no nozzle type -- an X1C sends none at all -- yields
    None, which ``flow_matches`` treats as "applies to anything" rather than
    inventing Standard.
    """
    nozzles = getattr(state, "nozzles", None) or []
    if not nozzles:
        return None

    index = 0
    if extruder is not None and extruder > 0 and is_dual_nozzle_model(model):
        index = extruder

    for candidate in (index, 0):
        if candidate < len(nozzles):
            flow = normalise_flow(getattr(nozzles[candidate], "nozzle_type", ""))
            if flow:
                return flow
    return None


def nozzle_diameter_for_extruder(state, extruder: int | None, model: str | None = None) -> str:
    """The diameter fitted to ``extruder``, or the printer's only nozzle.

    Falls back to index 0, and then to 0.4, whenever the printer has not
    reported the entry -- an absent nozzle must not make this raise, since it is
    called on every assign.
    """
    nozzles = getattr(state, "nozzles", None) or []
    if not nozzles:
        return DEFAULT_NOZZLE_DIAMETER

    index = 0
    if extruder is not None and extruder > 0 and is_dual_nozzle_model(model):
        # Physical nozzle id N sits on extruder N -- see the module docstring
        # for why the legacy left/right convention cannot apply here.
        index = extruder

    for candidate in (index, 0):
        if candidate < len(nozzles):
            diameter = (getattr(nozzles[candidate], "nozzle_diameter", "") or "").strip()
            if diameter:
                return diameter
    return DEFAULT_NOZZLE_DIAMETER


def rack_position_for_slot(state, ams_id: int, tray_id: int) -> int | None:
    """The rack position (0-based) of the hotend a slot feeds on a printer with a hotend rack.

    None on every other printer and for a slot that is neither a rack AMS's
    nor an external input.
    """
    layout = TrayLayout.from_state(state)
    if ams_id == EXTERNAL_AMS_ID:
        return external_hotend(external_tray_id(tray_id)) if layout.rack else None
    if is_rack_ams(layout.ams_type(ams_id)):
        return tray_id
    return None


def rack_hotend_for_slot(state, ams_id: int, tray_id: int) -> dict | None:
    """The hotend a slot feeds on a printer with a hotend rack, as its ``nozzle_rack`` entry.

    None where ``rack_position_for_slot`` is, and while the printer has not
    listed that hotend.
    """
    position = rack_position_for_slot(state, ams_id, tray_id)
    if position is None:
        return None

    for entry in getattr(state, "nozzle_rack", None) or []:
        if not isinstance(entry, dict):
            continue
        nozzle_id = entry.get("id")
        if nozzle_id == RACK_NOZZLE_ID_BASE + position or (
            nozzle_id == MOUNTED_NOZZLE_ID and entry.get("addr_id") == position
        ):
            return entry
    return None


@dataclass(frozen=True)
class RackHotend:
    """The size and flow of the rack hotend a slot feeds, as the matcher compares them (#3883)."""

    diameter: float
    # As ``normalise_flow`` gives it, or None when the printer does not say.
    flow: str | None = None


def rack_hotend_nozzle(state, ams_id: int, tray_id: int) -> RackHotend | None:
    """The size and flow of the hotend a slot feeds on a printer with a hotend rack.

    None wherever ``rack_hotend_for_slot`` is, and while the printer lists that
    hotend without a size: unknown, which the matcher does not filter on.
    """
    hotend = rack_hotend_for_slot(state, ams_id, tray_id)
    if hotend is None:
        return None
    try:
        diameter = float(str(hotend.get("diameter") or hotend.get("nozzle_diameter") or "").strip())
    except ValueError:
        return None
    if diameter <= 0:
        return None
    return RackHotend(diameter=diameter, flow=normalise_flow(hotend.get("type") or hotend.get("nozzle_type")))


# A slice's ``volume_type`` and the flow code a hotend reports for it. Only the
# names the slicer is known to write; any other leaves the flow unknown. The
# H3C rack's TPU 2.85 mm and E3D High Flow hotends are written as ``TPU285``
# and ``E3D High Flow`` by the rack slicing (#3987) and report HT / HB.
_FLOW_BY_VOLUME_TYPE = {
    "standard": "HS",
    "high flow": "HH",
    "tpu high flow": "HU",
    "tpu285": "HT",
    "e3d high flow": "HB",
}


def volume_type_flow(volume_type: str | None) -> str | None:
    """The flow code (``normalise_flow``'s) a slice's ``volume_type`` names, or None."""
    if not isinstance(volume_type, str):
        return None
    return _FLOW_BY_VOLUME_TYPE.get(volume_type.strip().lower())


def rack_hotend_fits(hotend: RackHotend | None, diameter: object, volume_type: object = None) -> bool:
    """Whether a slot's rack hotend is the nozzle a filament was sliced for (#3883).

    Unknown on either side fits: a slot whose hotend the printer has not
    reported, a printer without a rack, and a file that names no nozzle all
    keep the matcher's behaviour from before. The flow counts only when both
    sides name one, as in ``SlotNozzle.flow_matches``.
    """
    if hotend is None:
        return True
    try:
        wanted = float(str(diameter).strip())
    except (TypeError, ValueError):
        return True
    if wanted <= 0:
        return True
    if abs(hotend.diameter - wanted) >= NOZZLE_DIAMETER_TOLERANCE:
        return False
    wanted_flow = volume_type_flow(volume_type if isinstance(volume_type, str) else None)
    return not wanted_flow or not hotend.flow or wanted_flow == hotend.flow


def rack_nozzle_pos_for_serial(state, serial: str | None) -> int | None:
    """Where the hotend with this serial sits now, as a K profile's ``nozzle_pos``; None when the printer lists none.

    A hotend keeps its serial when it is moved to another holder, so a profile
    read from a file or a backup is filed by where its hotend is today.
    """
    if not serial:
        return None
    rack = getattr(state, "nozzle_rack", None)
    for entry in rack if isinstance(rack, list) else []:
        if not isinstance(entry, dict) or entry.get("serial_number") != serial:
            continue
        nozzle_id = entry.get("id")
        if isinstance(nozzle_id, int) and nozzle_id >= RACK_NOZZLE_ID_BASE:
            return nozzle_id
        addr_id = entry.get("addr_id")
        if nozzle_id == MOUNTED_NOZZLE_ID and isinstance(addr_id, int) and addr_id >= 0:
            return RACK_NOZZLE_ID_BASE + addr_id
    return None


def resolve_slot_nozzle(state, ams_id: int, tray_id: int, model: str | None = None) -> SlotNozzle:
    """The extruder an AMS slot feeds and that nozzle's diameter.

    ``state`` is the live ``PrinterState`` (or None when the printer is not
    connected, which yields the defaults rather than an error).
    """
    if state is None:
        return SlotNozzle(extruder=None, diameter=DEFAULT_NOZZLE_DIAMETER)

    extruder = slot_extruder(
        ams_id,
        tray_id,
        getattr(state, "ams_extruder_map", None),
        getattr(state, "ams_switch_inlet", None),
    )
    rack_position = rack_position_for_slot(state, ams_id, tray_id)
    if rack_position is not None:
        nozzle_pos = RACK_NOZZLE_ID_BASE + rack_position
        hotend = rack_hotend_for_slot(state, ams_id, tray_id)
        hotend_diameter = str(hotend.get("diameter") or "").strip() if hotend else ""
        if hotend is not None and hotend_diameter:
            return SlotNozzle(
                extruder=extruder,
                diameter=hotend_diameter,
                flow=normalise_flow(hotend.get("type")),
                nozzle_pos=nozzle_pos,
            )
        # The slot's hotend is not listed (yet). The toolhead nozzle's size is
        # the best guess left; its flow says nothing about another hotend, so
        # it is left unknown, which matches any profile.
        return SlotNozzle(
            extruder=extruder,
            diameter=nozzle_diameter_for_extruder(state, extruder, model),
            nozzle_pos=nozzle_pos,
        )
    return SlotNozzle(
        extruder=extruder,
        diameter=nozzle_diameter_for_extruder(state, extruder, model),
        flow=nozzle_flow_for_extruder(state, extruder, model),
    )
