"""The colours an AMS slot is given with a spool (#3767).

Printers that advertise manual multi-colour editing (bit 23 of ``fun2``, the
H3C among them) take a configured slot's colour from ``cols`` and ``ctype`` in
``ams_filament_setting``, not from ``tray_color``. Bambu Studio sends them
always on such a printer: the picked colours in ``cols``, and in ``ctype``
0 for a gradient, 1 for a multi-colour filament and 2 for a single colour
(``DevFilaColorType``; ``AMSMaterialsSetting.cpp``).

A spool keeps its extra colours as stops (``extra_colors``), the same stops
its swatch is drawn from: with two or more the slot gets the stops. With
fewer it gets ``rgba``, the colour ``tray_color`` carries and the one the
auto-unlink compares the slot with.
"""

import re

CTYPE_GRADIENT = 0
CTYPE_MULTI = 1
CTYPE_SINGLE = 2

_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")

# Filaments whose colours sit side by side in the strand, not one after the
# other along it: what the swatch draws as segments (filamentSwatchHelpers).
_MULTI_WORDS = ("multicolor", "multi-color", "multi color", "dual-color", "dual color", "tri-color", "tri color")


def _rgba(token: str) -> str | None:
    token = token.strip().lstrip("#")
    if not _HEX_RE.match(token):
        return None
    return (token if len(token) == 8 else token + "FF").upper()


def slot_colors(
    rgba: str | None,
    extra_colors: str | None = None,
    *,
    subtype: str | None = None,
    effect_type: str | None = None,
    multi_color_direction: str | None = None,
) -> tuple[list[str], int]:
    """``cols`` and ``ctype`` for a spool.

    One colour (no stops, or one) is single. Several are multi-colour when
    Spoolman says the strands are side by side (``coaxial``), or the subtype or
    effect names a dual / tri / multi-colour filament; otherwise a gradient,
    as Spoolman's ``longitudinal`` and a Gradient subtype say.
    """
    stops = [c for c in (_rgba(t) for t in (extra_colors or "").split(",")) if c]
    if len(stops) < 2:
        return [_rgba(rgba or "") or "FFFFFFFF"], CTYPE_SINGLE
    direction = (multi_color_direction or "").strip().lower()
    if direction == "coaxial":
        return stops, CTYPE_MULTI
    if direction == "longitudinal":
        return stops, CTYPE_GRADIENT
    words = f"{subtype or ''} {effect_type or ''}".lower()
    if any(word in words for word in _MULTI_WORDS):
        return stops, CTYPE_MULTI
    return stops, CTYPE_GRADIENT


_NO_TAG = {"", "0" * 16, "0" * 32}


def tag_tray_colors(tray: dict | None, tray_uuid: str | None, tag_uid: str | None) -> tuple[list[str], int] | None:
    """The slot's own ``cols``/``ctype`` when it holds the spool's RFID tag.

    The tag set the slot's colours, all of them for a multi-colour Bambu
    spool; a spool row made from the tag may know only one. Sending that one
    back (a preset re-applied over the tag's, #3514) would flatten the slot.
    None when the slot is not that tag or reports no colours.
    """
    if not isinstance(tray, dict):
        return None
    slot_uuid = str(tray.get("tray_uuid") or "").upper()
    slot_uid = str(tray.get("tag_uid") or "").upper()
    same_tag = (slot_uuid not in _NO_TAG and slot_uuid == (tray_uuid or "").upper()) or (
        slot_uid not in _NO_TAG and slot_uid == (tag_uid or "").upper()
    )
    raw_cols = tray.get("cols")
    if not same_tag or not isinstance(raw_cols, list):
        return None
    cols = [c for c in (_rgba(str(t)) for t in raw_cols) if c]
    if not cols:
        return None
    ctype = tray.get("ctype")
    if len(cols) < 2 or not isinstance(ctype, int) or ctype not in (CTYPE_GRADIENT, CTYPE_MULTI):
        ctype = CTYPE_SINGLE
    return cols, ctype


def live_tag_colors(
    state, ams_id: int, tray_id: int, tray_uuid: str | None, tag_uid: str | None
) -> tuple[list[str], int] | None:
    """``tag_tray_colors`` for an AMS slot as the printer last reported it."""
    raw = getattr(state, "raw_data", None) if state is not None else None
    if not isinstance(raw, dict):
        return None
    units = raw.get("ams", [])
    if isinstance(units, dict):
        units = units.get("ams", [])
    for unit in units if isinstance(units, list) else []:
        if not isinstance(unit, dict) or str(unit.get("id")) != str(ams_id):
            continue
        for tray in unit.get("tray") or []:
            if isinstance(tray, dict) and str(tray.get("id")) == str(tray_id):
                return tag_tray_colors(tray, tray_uuid, tag_uid)
    return None
