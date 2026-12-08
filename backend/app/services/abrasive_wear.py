"""Which share of a run's filament wears the printer like an abrasive does (#3911).

A printer can have a second wear rate for abrasive filaments, next to its
normal one. A run pays the abrasive rate for the share of its grams that are
abrasive and the normal rate for the rest, so a big PLA print with a small
carbon fibre part only pays extra for that part.

A filament is abrasive when Bambu Studio's profile for its filament_id asks for
a hardened nozzle (``ABRASIVE_FILAMENT_IDS``, generated from
``required_nozzle_HRC``), or when its type names a carbon or glass fibre fill
("PETG-CF", "PA6-GF", "ASA-CF"): Studio does not mark ABS-GF or ASA-CF, and a
third-party filament has no Studio profile.
"""

import logging
import zipfile
from pathlib import Path

import defusedxml.ElementTree as ET

from backend.app.utils.filament_abrasive import ABRASIVE_FILAMENT_IDS

logger = logging.getLogger(__name__)

FIBRE_SUFFIXES = ("-CF", "-GF")


def is_abrasive_filament(filament_id: str | None, filament_type: str | None) -> bool:
    """Whether a filament wears the nozzle like a fibre-filled one: by its Studio profile, else by its type."""
    if filament_id and filament_id.strip().upper() in ABRASIVE_FILAMENT_IDS:
        return True
    return bool(filament_type) and filament_type.strip().upper().endswith(FIBRE_SUFFIXES)


def _plate_filaments(file_path: Path | None, plate_id: int | None) -> list[tuple[str | None, str | None, float]]:
    """(filament_id, type, grams) of each filament the plate uses, from the 3MF's slice_info.config.

    ``plate_id`` None: the first plate, as a single-plate file has it; a plate
    the file does not list: all of them. Empty when the file or its filaments
    cannot be read.
    """
    if file_path is None or not file_path.is_file():
        return []
    # The 3MF is a user upload, read at the end of a print: any way it fails to
    # read (a missing or corrupt member, zlib.error, an encrypted member's
    # RuntimeError, XML defusedxml refuses such as an entity declaration's
    # EntitiesForbidden) means "no grams", and the share falls back to the types.
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            root = ET.fromstring(zf.read("Metadata/slice_info.config"))
    except Exception as e:  # noqa: BLE001
        logger.debug("No slice info for abrasive wear in %s: %s", file_path, e)
        return []

    plates = root.findall(".//plate")
    plate = next(
        (
            candidate
            for candidate in plates
            if plate_id is None
            or next((m.get("value") for m in candidate.findall("metadata") if m.get("key") == "index"), None)
            == str(plate_id)
        ),
        None,
    )
    # A plate the file does not list: every plate's filaments, as the run's
    # estimate takes the whole file's grams then (plate_scoped_run_estimate).
    entries = plate.findall("filament") if plate is not None else [f for p in plates for f in p.findall("filament")]

    filaments = []
    for filament in entries:
        try:
            grams = float(filament.get("used_g", "0"))
        except ValueError:
            continue
        if grams > 0:
            filaments.append((filament.get("tray_info_idx"), filament.get("type"), grams))
    return filaments


def abrasive_share(file_path: Path | None, plate_id: int | None, filament_types: str | None = None) -> float:
    """The share (0 to 1) of a plate's grams that are abrasive.

    From the sliced file's grams per filament. Without them, ``filament_types``
    (the archive's comma-separated types) decides only when every type is
    abrasive or none is; a mix of unknown weights is charged at the normal
    rate, as before the abrasive rate existed.
    """
    filaments = _plate_filaments(file_path, plate_id)
    total = sum(grams for _, _, grams in filaments)
    if total > 0:
        abrasive = sum(grams for filament_id, kind, grams in filaments if is_abrasive_filament(filament_id, kind))
        return abrasive / total
    types = [kind.strip() for kind in (filament_types or "").split(",") if kind.strip()]
    if types and all(is_abrasive_filament(None, kind) for kind in types):
        return 1.0
    return 0.0
