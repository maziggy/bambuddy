"""Model-specific file choices and library file claims for queue dispatch."""

import asyncio
import json
import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import and_, func, or_, select

from backend.app.core.config import settings
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.services.filament_requirements import extract_filament_requirements
from backend.app.services.queue_external_feed import consumed_mapping_entries
from backend.app.services.queue_model_compat import source_sliced_for_model
from backend.app.services.queue_source_metadata import effective_dispatch_plate_id
from backend.app.utils.calibration_values import diameter
from backend.app.utils.printer_models import has_ams3h, is_dual_nozzle_model, normalize_printer_model
from backend.app.utils.safe_path import PathTraversalError, assert_under, safe_join_under
from backend.app.utils.tray_ids import AMS3H_UNIT_ID, RACK_EXTERNAL_IDS, RACK_SLOT_COUNT, TrayLayout, external_hotend

logger = logging.getLogger(__name__)


def queue_models_match(models: Iterable[str]):
    names = tuple(model.lower() for model in models)
    active_alternative = PrintQueueItem.variants.any(
        and_(
            func.lower(PrintQueueVariant.target_model).in_(names),
            PrintQueueVariant.library_file.has(LibraryFile.deleted_at.is_(None)),
        )
    )
    return or_(
        active_alternative, and_(~PrintQueueItem.variants.any(), func.lower(PrintQueueItem.target_model).in_(names))
    )


def scoped_model_printer_query(model: str, location: str | None, allowed_ids: set[int] | None):
    """Use the same model, activation, location and scope filters for selection previews."""
    query = select(Printer).where(func.lower(Printer.model) == model.lower(), Printer.is_active.is_(True))
    if location:
        query = query.where(Printer.location == location)
    if allowed_ids is not None:
        query = query.where(Printer.id.in_(allowed_ids))
    return query


@dataclass(slots=True)
class _ModelCandidate:
    """One (file, printer model) pair the model-based matcher may try.

    Model-based assignment used to have exactly one of these per item, held
    directly in the item's own columns. Cross-model queue items (#671) have
    several, held in ``print_queue_variants``. Both shapes are normalised into
    this so the matching, the cross-model gate and the waiting-reason handling
    are written once and an item without variants provably takes the same path
    it took before variants existed.

    ``variant`` is None for the item's own columns and set for a real variant
    row, which is what :meth:`PrintScheduler._resolve_variant` writes onto the
    item once that candidate wins.
    """

    target_model: str | None
    sliced_for: str | None
    required_filament_types: str | None
    filament_overrides: str | None
    variant: "PrintQueueVariant | None" = None
    nozzle_diameter: float | None = None


def _diameter(value: object) -> float | None:
    normalized = diameter(value)
    return float(normalized) if normalized is not None else None


def _sliced_nozzle(archive, library_file) -> float | None:
    if archive is not None:
        return _diameter(getattr(archive, "nozzle_diameter", None))
    if library_file is not None and library_file.file_metadata:
        return _diameter(library_file.file_metadata.get("nozzle_diameter"))
    return None


def known_nozzle_mismatch(required: float | None, status, model: str | None) -> bool:
    """Only exclude a printer when its reported nozzles prove a mismatch."""
    if required is None or status is None:
        return False

    mounted = [_diameter(getattr(nozzle, "nozzle_diameter", None)) for nozzle in getattr(status, "nozzles", []) or []]
    if is_dual_nozzle_model(model) and (len(mounted) < 2 or None in mounted[:2]):
        return False

    rack = [entry for entry in getattr(status, "nozzle_rack", None) or [] if isinstance(entry, dict)]
    normalized = normalize_printer_model(model)
    if normalized in {"H2C", "H3C"}:
        # The array also contains mounted nozzles. Those entries alone do
        # not establish what is available in the rack after a reconnect.
        first_rack_id = 16 if normalized == "H2C" else 1
        if not any(
            isinstance(entry.get("id"), int)
            and entry["id"] >= first_rack_id
            and _diameter(entry.get("diameter")) is not None
            for entry in rack
        ):
            return False

    diameters = mounted + [_diameter(entry.get("diameter")) for entry in rack]
    reported = {value for value in diameters if value is not None}
    return bool(reported) and not any(math.isclose(value, required, abs_tol=0.0001) for value in reported)


def dispatch_mapping(item: PrintQueueItem):
    if item.ams_mapping:
        try:
            return json.loads(item.ams_mapping)
        except json.JSONDecodeError:
            logger.warning("Queue item %s: Invalid AMS mapping JSON, ignoring", item.id)
    return None


async def h3c_preflight_nozzle_error(db, item: PrintQueueItem, printer_manager) -> str | None:
    if not item.ams_mapping or item.printer_id is None:
        return None
    status = printer_manager.get_status(item.printer_id)
    if not getattr(status, "nozzle_rack", None):
        return None
    model = await db.scalar(select(Printer.model).where(Printer.id == item.printer_id))
    if not has_ams3h(model):
        return None

    archive = await db.get(PrintArchive, item.archive_id) if item.archive_id else None
    library_file = None
    if not item.archive_id and item.library_file_id:
        library_file = await db.scalar(LibraryFile.active().where(LibraryFile.id == item.library_file_id))
    source = archive if archive is not None else library_file
    if source is None or not source.file_path:
        return None

    raw_path = Path(source.file_path)
    try:
        if not raw_path.is_absolute():
            path = safe_join_under(settings.base_dir, source.file_path, http=False)
        elif library_file is not None and library_file.is_external:
            path = raw_path
        else:
            path = assert_under(settings.base_dir, raw_path, http=False)
    except PathTraversalError:
        return None
    plate_id = await asyncio.to_thread(effective_dispatch_plate_id, item.plate_id, path)
    required = _sliced_nozzle(archive, library_file)
    if library_file is not None and (library_file.is_external or required is None):
        from backend.app.services.archive import ThreeMFParser

        metadata = await asyncio.to_thread(ThreeMFParser(path, plate_number=plate_id).parse)
        required = _diameter(metadata.get("nozzle_diameter"))
    return await h3c_mapping_nozzle_error(model, status, required, dispatch_mapping(item), path, plate_id)


async def h3c_mapping_nozzle_error(
    model: str | None, status, required_diameter: object, mapping: object, file_path: Path, plate_id: int
) -> str | None:
    """A mapped H3C feed uses its own PrintTool, regardless of other nozzle sizes."""
    required = _diameter(required_diameter)
    if not has_ams3h(model) or status is None or required is None or not isinstance(mapping, list):
        return None
    filaments = await asyncio.to_thread(extract_filament_requirements, file_path, plate_id)
    consumed = consumed_mapping_entries(mapping, filaments, require_complete=False)
    if consumed is None:
        return None

    sizes: dict[int, set[float]] = {}
    for entry in getattr(status, "nozzle_rack", None) or []:
        if not isinstance(entry, dict):
            continue
        address = entry.get("addr_id")
        installed = _diameter(entry.get("diameter"))
        if type(address) is int and 0 <= address < RACK_SLOT_COUNT and installed is not None:
            sizes.setdefault(address, set()).add(installed)

    layout = TrayLayout.from_state(status, ams3h_model=True)
    ams_absent = getattr(status, "raw_data", {}).get("ams") == []
    for tray in consumed:
        if type(tray) is not int or tray < 0:
            continue
        if tray in RACK_EXTERNAL_IDS:
            tool = external_hotend(tray)
        else:
            # MQTT uses resolved trays even with a stored use_ams=False, but
            # switches to external feed when the printer explicitly reports no AMS.
            if ams_absent:
                continue
            unit, tool = layout.slot_key(tray)
            if unit != AMS3H_UNIT_ID:
                continue
        reported = sizes.get(tool)
        if reported and len(reported) == 1:
            (installed,) = reported
            if not math.isclose(installed, required, abs_tol=0.0001):
                return f"H3C PrintTool {tool + 1} has a {installed:g} mm nozzle; this job requires {required:g} mm."
    return None


def _candidates_for(item: PrintQueueItem) -> list[_ModelCandidate]:
    """Candidate files for ``item``, best first.

    An item with no variant rows yields exactly one candidate built from its own
    columns — the pre-#671 behaviour, unchanged.

    Variants come back least-attempted first, ties broken by the user's
    ``position``. On the first pass every count is zero, so this is purely the
    user's priority order. After a start-watchdog bounce the printer that failed
    drops behind, so the next lap tries the other machine rather than spending the
    item's whole retry budget on the one that is wedged. Once every candidate has
    been tried equally often they cycle again, which keeps the item-level
    ``DISPATCH_MAX_ATTEMPTS`` bound from #2555 intact — a job with alternatives
    still gives up, it just does not give up without trying them.
    """
    if not item.variants:
        if not item.archive_id and not item.library_file_id:
            # Nothing to print at all. Dispatching would fail deep in the upload
            # on "No archive_id or library_file_id"; the caller holds the item
            # with an explanation instead.
            return []
        return [
            _ModelCandidate(
                target_model=item.target_model,
                sliced_for=source_sliced_for_model(item.archive, item.library_file),
                required_filament_types=item.required_filament_types,
                filament_overrides=item.filament_overrides,
                nozzle_diameter=_sliced_nozzle(item.archive, item.library_file),
            )
        ]

    # Drop candidates whose file is gone or in the trash. Both are reachable and
    # neither is covered by the schema: library deletes are soft (the row lives
    # on with ``deleted_at`` set, which no foreign key can express), and SQLite
    # ships with ``PRAGMA foreign_keys`` off, so the ON DELETE CASCADE never
    # fires there and a hard delete leaves the variant row pointing at nothing.
    usable = [v for v in item.variants if v.library_file is not None and v.library_file.deleted_at is None]

    ordered = sorted(usable, key=lambda v: (v.attempt_count or 0, v.position, v.id))
    return [
        _ModelCandidate(
            target_model=v.target_model,
            sliced_for=source_sliced_for_model(None, v.library_file),
            required_filament_types=v.required_filament_types,
            filament_overrides=v.filament_overrides,
            variant=v,
            nozzle_diameter=_sliced_nozzle(None, v.library_file),
        )
        for v in ordered
    ]


class LibraryRowClaims:
    """Track files consumed or shared by dispatches during one queue pass."""

    def __init__(self):
        self.dispatch_libs: set[int] = set()
        self.consumed_libs: set[int] = set()

    def conflicts(self, candidate: PrintQueueItem) -> bool:
        lib_id = candidate.library_file_id
        if lib_id is None:
            return False
        if candidate.cleanup_library_after_dispatch:
            return lib_id in self.dispatch_libs
        return lib_id in self.consumed_libs

    def claim(self, candidate: PrintQueueItem) -> None:
        lib_id = candidate.library_file_id
        if lib_id is None:
            return
        self.dispatch_libs.add(lib_id)
        if candidate.cleanup_library_after_dispatch:
            self.consumed_libs.add(lib_id)
