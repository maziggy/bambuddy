"""Keep a project's prime tower on the plate it is sliced for (#3925).

A project records its prime tower's corner per plate (``wipe_tower_x`` /
``wipe_tower_y`` in ``project_settings.config``) in the coordinates of the
printer it was set up for. The Bambu Studio CLI moves the objects and the tower
to a new printer's plate only on what it counts as a machine switch, and it does
not count one when the loaded process is made for the new printer, as
Bambuddy's always is (``src/BambuStudio.cpp`` ~3422, v02.09.02.62). A tower from
a bigger plate then lands past the edge of a smaller one and the slice fails
with "Found G-code outside of the printable area".

Studio's app pulls the tower back on every printer change
(``wipe_tower_legal_corner_range``, ``WipeTowerPlacement.cpp``, called from
``Plater.cpp``): its corner at least :data:`TOWER_MARGIN` inside each edge of the
area every nozzle reaches (``PartPlate::get_build_volume(true)``), counting the
tower's size. The margin is the brim's room: Studio does not add the brim. This
does the same for each plate of a project sliced for another plate. One sliced
for its own plate is left as it is.

The tower's depth is only known after slicing (Studio estimates it from the
purge volumes). It is taken as its width, which is the shape of Studio's
rib-wall towers.
"""

from __future__ import annotations

import json
import logging
import math
import zipfile
from dataclasses import dataclass
from io import BytesIO

from backend.app.services.slicer_3mf_pad import _UNREADABLE_ZIP, PROJECT_CONFIG_PATH

logger = logging.getLogger(__name__)

# WIPE_TOWER_MARGIN in Bambu Studio's libslic3r.h.
TOWER_MARGIN = 15.0


# Studio's prime_tower_width default (PrintConfig.cpp), for a width no profile gives.
DEFAULT_TOWER_WIDTH = 35.0


@dataclass(frozen=True)
class TowerSettings:
    """The project's own plate (None when the file does not say) and tower width (0 when unset)."""

    plate: list[str] | None
    width: float


def _read_config(model_bytes: bytes) -> dict | None:
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as archive:
            config = json.loads(archive.read(PROJECT_CONFIG_PATH))
    except (KeyError, ValueError, *_UNREADABLE_ZIP):
        return None
    return config if isinstance(config, dict) else None


def _first(value: object) -> object:
    return value[0] if isinstance(value, list) and value else value


def _number(value: object) -> float | None:
    try:
        number = float(str(_first(value)))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _bounds(points: object) -> tuple[float, float, float, float] | None:
    """``(min_x, min_y, max_x, max_y)`` of a corner list (``["0x0", "256x0", ...]``)."""
    xs: list[float] = []
    ys: list[float] = []
    for corner in points if isinstance(points, list) else []:
        parts = corner.split("x") if isinstance(corner, str) else []
        if len(parts) != 2:
            continue
        x, y = _number(parts[0]), _number(parts[1])
        if x is not None and y is not None:
            xs.append(x)
            ys.append(y)
    if not xs or max(xs) <= min(xs) or max(ys) <= min(ys):
        return None
    return min(xs), min(ys), max(xs), max(ys)


def _shared_bounds(plate: list[str], extruder_areas: list[str] | None) -> tuple[float, float, float, float] | None:
    """The plate's bounds, cut to the area every nozzle reaches when the printer
    lists one per nozzle (``extruder_printable_area``, each a comma-joined polygon)."""
    bounds = _bounds(plate)
    for area in extruder_areas or []:
        reach = _bounds(area.split(",")) if isinstance(area, str) else None
        if bounds is None or reach is None:
            continue
        cut = (max(bounds[0], reach[0]), max(bounds[1], reach[1]), min(bounds[2], reach[2]), min(bounds[3], reach[3]))
        if cut[2] > cut[0] and cut[3] > cut[1]:
            bounds = cut
    return bounds


def tower_settings(model_bytes: bytes) -> TowerSettings | None:
    """The project's plate and tower width, or None when it places no tower.

    A tower the file turns off still counts: the process sliced with may turn it
    on, and moving a tower that is not printed changes nothing.
    """
    config = _read_config(model_bytes)
    if config is None:
        return None
    xs = config.get("wipe_tower_x")
    if not isinstance(xs, list) or not xs:
        return None
    plate = config.get("printable_area")
    return TowerSettings(
        plate=[str(c) for c in plate] if isinstance(plate, list) else None,
        width=_number(config.get("prime_tower_width")) or 0.0,
    )


def tower_width(*widths: float) -> float:
    """The widest of the given widths, or Studio's default when none is set."""
    return max(widths, default=0.0) or DEFAULT_TOWER_WIDTH


def profile_tower_width(values: dict | None) -> float:
    """A resolved process profile's ``prime_tower_width``, or 0 when it has none."""
    return _number((values or {}).get("prime_tower_width")) or 0.0


def same_plate(a: list[str] | None, b: list[str]) -> bool:
    """Whether two ``printable_area`` lists are the same plate."""
    return a is not None and _bounds(a) is not None and _bounds(a) == _bounds(b)


def _fit(position: float, low: float, high: float, size: float) -> float:
    """``position`` clamped into Studio's legal range on ``low``..``high``."""
    lo, hi = low + TOWER_MARGIN, high - size - TOWER_MARGIN
    return min(max(position, lo), max(hi, lo))


def _format(value: float) -> str:
    return f"{round(value, 4):g}"


def fit_prime_tower(
    model_bytes: bytes, plate: list[str], tower_width: float, extruder_areas: list[str] | None = None
) -> bytes:
    """*model_bytes* with each plate's prime tower in Studio's legal range on
    ``plate`` (a target ``printable_area``, cut to ``extruder_areas``), or
    unchanged when every tower is already there, the project places none, or
    either is unreadable. Other archive entries keep their bytes.

    Raises what reading a damaged archive entry raises; the caller decides.
    """
    config = _read_config(model_bytes)
    bounds = _shared_bounds(plate, extruder_areas)
    if config is None or bounds is None:
        return model_bytes
    xs, ys = config.get("wipe_tower_x"), config.get("wipe_tower_y")
    if not isinstance(xs, list) or not isinstance(ys, list) or not xs:
        return model_bytes
    min_x, min_y, max_x, max_y = bounds
    changed = False
    new_xs, new_ys = list(xs), list(ys)
    for index, raw_x in enumerate(xs):
        x = _number(raw_x)
        y = _number(ys[index]) if index < len(ys) else None
        if x is None or y is None:
            continue
        fitted_x = _fit(x, min_x, max_x, tower_width)
        fitted_y = _fit(y, min_y, max_y, tower_width)
        if fitted_x != x:
            new_xs[index] = _format(fitted_x)
            changed = True
        if fitted_y != y:
            new_ys[index] = _format(fitted_y)
            changed = True
    if not changed:
        return model_bytes
    logger.info("Prime tower moved onto the target plate (#3925): x %s -> %s, y %s -> %s", xs, new_xs, ys, new_ys)
    config["wipe_tower_x"], config["wipe_tower_y"] = new_xs, new_ys
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(model_bytes)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == PROJECT_CONFIG_PATH:
                data = json.dumps(config, indent=4, ensure_ascii=False).encode()
            dst.writestr(info, data)
    return out.getvalue()
