"""Absolute build-plate bounds for pre-slice manual-placement validation."""

from __future__ import annotations

import json
import math
import re
import zipfile
import zlib
from collections.abc import Iterator
from io import BytesIO

_BED_POINT = re.compile(r"^\s*(\S+)x(\S+)\s*$")


def _point_strings(value: object) -> Iterator[str]:
    """Accept both Bambu's list and Orca's comma-separated bed_shape."""
    if isinstance(value, str):
        yield from value.split(",")
    elif isinstance(value, list | tuple):
        for entry in value:
            yield from _point_strings(entry)


def bed_bounds_from_profile(profile: object) -> tuple[float, float, float, float] | None:
    """Return finite absolute ``minX,minY,maxX,maxY`` in millimetres.

    No build-volume default is invented here: a missing or malformed profile
    must not approve placement against a bed other than the selected printer's.
    """
    if isinstance(profile, str):
        try:
            profile = json.loads(profile)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(profile, dict):
        return None
    for key in ("printable_area", "bed_shape"):
        points: list[tuple[float, float]] = []
        for point in _point_strings(profile.get(key)):
            match = _BED_POINT.fullmatch(point)
            if not match:
                return None
            try:
                x, y = (float(value) for value in match.groups())
            except ValueError:
                return None
            if not math.isfinite(x) or not math.isfinite(y):
                return None
            points.append((x, y))
        if len(points) >= 3:
            min_x = min(point[0] for point in points)
            max_x = max(point[0] for point in points)
            min_y = min(point[1] for point in points)
            max_y = max(point[1] for point in points)
            if max_x > min_x and max_y > min_y:
                return min_x, min_y, max_x, max_y
    return None


def bed_bounds_from_3mf(model_bytes: bytes) -> tuple[float, float, float, float] | None:
    """Read the bed selected by a 3MF's embedded slicing settings."""
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as archive:
            settings = json.loads(archive.read("Metadata/project_settings.config"))
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError, UnicodeDecodeError, zlib.error, OSError, RuntimeError):
        return None
    return bed_bounds_from_profile(settings)
