"""Whether a file can print from external spools only (#4128).

A file or job marked "External spool only" never feeds from an AMS. The
scheduler matches it against the external spools alone; this says up front,
when it is queued, that a printer could never print it that way.
"""

from collections.abc import Iterable, Mapping
from pathlib import Path

from backend.app.utils.printer_models import is_dual_nozzle_model, model_rack_ams
from backend.app.utils.tray_ids import TrayLayout

# Appended to each filament a wait names, so the row says where to load it.
ON_EXTERNAL_SPOOL = " on the external spool"


def matchable_trays(raw_data: dict, external_only: bool) -> dict:
    """``raw_data`` as a job may be matched against it: without the AMS for "External spool only" (#4128).

    A rack printer (H3C, P3C) has nothing to offer such a job: its external
    inputs are not supported for this yet, so its spools do not count either.
    """
    if not external_only:
        return raw_data
    vt_trays = raw_data.get("vt_tray") or []
    rack = TrayLayout.from_units(raw_data.get("ams") or [], vt_trays).rack
    return {**raw_data, "ams": [], "vt_tray": [] if rack else vt_trays}


def external_spool_refusal(model: str | None, required: Iterable[Mapping] | None) -> str | None:
    """Why ``model`` cannot print ``required`` from its external spools, or None when it can.

    A single-nozzle printer has one external spool. A two-nozzle printer has
    one per nozzle, and each feeds only its own: two filaments on the same
    nozzle are one too many there. A rack printer (H3C, P3C) is refused, as its
    external inputs are not supported for this yet. An unknown model is judged
    as a single-nozzle printer, unless the file itself names two nozzles.
    """
    if model_rack_ams(model) is not None:
        return f'"External spool only" is not available on the {model} yet'
    reqs = [r for r in required or [] if r.get("slot_id")]
    if not reqs:
        # Nothing read from the file: the scheduler holds the job if it cannot map it.
        return None
    nozzles = [r.get("nozzle_id") for r in reqs]
    dual = is_dual_nozzle_model(model) or (not model and len({n for n in nozzles if n is not None}) > 1)
    spools = 2 if dual else 1
    if len(reqs) > spools:
        has = "2 external spools" if dual else "1 external spool"
        return (
            f'"External spool only": the file needs {len(reqs)} filaments, '
            f"but {f'the {model}' if model else 'the printer'} has {has}"
        )
    if dual:
        for nozzle, name in ((0, "right"), (1, "left")):
            if nozzles.count(nozzle) > 1:
                return (
                    f'"External spool only": the file needs {nozzles.count(nozzle)} filaments on the {name} nozzle, '
                    "which has 1 external spool"
                )
    return None


def external_spool_file_refusal(
    models: Iterable[str | None], file_path: Path | None, plate_id: int | None
) -> str | None:
    """``external_spool_refusal`` for the first of ``models`` that cannot print the file's plate.

    Reads the 3MF, so call it off the event loop.
    """
    from backend.app.services.filament_requirements import extract_filament_requirements

    required: list[dict] = []
    if file_path is not None and file_path.exists():
        required = extract_filament_requirements(file_path, plate_id=plate_id) or []
        if not required:
            return '"External spool only": the file does not say which filaments it needs'
    for model in models:
        if refusal := external_spool_refusal(model, required):
            return refusal
    return None
