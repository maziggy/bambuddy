"""The colours a forced filament slot accepts (#3721).

A queue job's ``force_color_match`` override can list further approved colours
in ``alt_colors``: ``{"color", "color_name", "tray_info_idx"}`` each. Everything
that reads a forced colour asks here, so the check that lets a job start and the
one that maps its spools cannot disagree on the list.
"""

import re
from collections.abc import Mapping

_HEX_COLOR = re.compile(r"#?(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})")


def is_hex_color(value: object) -> bool:
    """True for "#RRGGBB" and "#RRGGBBAA", with or without the hash."""
    return isinstance(value, str) and _HEX_COLOR.fullmatch(value.strip()) is not None


def accepted_colors(entry: Mapping) -> list[dict]:
    """The colours ``entry`` (an override or a requirement) accepts, the preferred one first.

    Each has ``color``, ``color_name`` and its own ``tray_info_idx``. Without
    ``force_color_match`` or ``alt_colors`` that is the entry's own colour only.
    Never raises: the list comes from stored JSON, and a malformed colour is
    left out instead of stopping the job.
    """
    accepted = [_color(entry)]
    alternatives = entry.get("alt_colors") if entry.get("force_color_match") else None
    if not isinstance(alternatives, list):
        return accepted
    seen = {_key(accepted[0])}
    for alternative in alternatives:
        if not isinstance(alternative, Mapping) or not is_hex_color(alternative.get("color")):
            continue
        color = _color(alternative)
        if _key(color) not in seen:
            seen.add(_key(color))
            accepted.append(color)
    return accepted


def accepted_label(entry: Mapping, *, names: bool = True) -> str:
    """The accepted colours for a message: "Black", or "Black or White".

    Joined with " or ": the queue row's texts already separate filaments with
    commas and printers with semicolons. ``names=False`` gives the hex codes.
    """
    labels = ((c["color_name"] if names else "") or c["color"] for c in accepted_colors(entry))
    return " or ".join(dict.fromkeys(label for label in labels if label))


def _color(entry: Mapping) -> dict:
    return {key: str(entry.get(key) or "").strip() for key in ("color", "color_name", "tray_info_idx")}


def _key(color: Mapping) -> tuple[str, str]:
    return color["color"].lstrip("#").lower()[:6], color["tray_info_idx"]
