"""API routes for print queue management."""

import asyncio
import json
import logging
import re
import zipfile
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import defusedxml.ElementTree as ET
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError
from sqlalchemy import ColumnElement, UnaryExpression, and_, case, func, inspect, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from backend.app.api.routes.library_variants import normalize_model_name, resolve_variant_model
from backend.app.core.auth import (
    ApiKeyActor,
    QueueReviewRequired,
    RequestActor,
    RequestPrinterScope,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
    may_start_queue_item,
    require_clear_plate_permission,
    require_library_cleanup_permission,
    require_ownership_permission,
)
from backend.app.core.config import settings
from backend.app.core.database import get_db
from backend.app.core.filament_scope import (
    ensure_requirements_allowed,
    judged_requirements,
    resolve_user_id_filament_scope,
)
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope, ensure_model_target_allowed
from backend.app.core.websocket import ws_manager
from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_batch import PrintBatch, PrintBatchPlate
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.printer import Printer
from backend.app.models.project import Project
from backend.app.models.user import User
from backend.app.schemas.print_queue import (
    ColorSubstitution,
    PrintBatchCreate,
    PrintBatchDispatchRequest,
    PrintBatchPlateProgress,
    PrintBatchPlateTarget,
    PrintBatchResponse,
    PrintBatchUngroupResponse,
    PrintBatchUpdate,
    PrintQueueBulkUpdate,
    PrintQueueBulkUpdateResponse,
    PrintQueueDuplicateRequest,
    PrintQueueDuplicateResponse,
    PrintQueueHistoryClearResponse,
    PrintQueueHistoryResponse,
    PrintQueueItemCreate,
    PrintQueueItemResponse,
    PrintQueueItemUpdate,
    PrintQueueReorder,
    QueueTodoResponse,
    QueueVariantCreate,
    QueueVariantSummary,
)
from backend.app.services import plate_clear, slicer_ams_pick
from backend.app.services.archive_cost_estimate import SpoolmanOnce
from backend.app.services.filament_deficit import compute_deficit_for_queue_item
from backend.app.services.filament_requirements import overrides_for_plate
from backend.app.services.finance_budget import (
    is_billing_enabled,
    release_budget_reservation,
    validate_print_budget,
)
from backend.app.services.ha_sensor_manager import ha_sensor_manager
from backend.app.services.print_batch import (
    BatchDispatchError,
    add_queue_item_clone,
    dispatch_remaining,
    load_progress,
    refresh_batch_status,
    refresh_batch_status_for_item,
    refresh_batches_after,
)
from backend.app.services.print_cost_estimate import estimate_queue_source_cost
from backend.app.services.printer_manager import printer_manager
from backend.app.services.queue_announcements import announce_queue_jobs_added
from backend.app.services.queue_item_printer import PRINTER_RESOLVED_DEFAULTS, drop_printer_resolved
from backend.app.services.queue_position import lock_queue_positions, max_queue_position, next_queue_position
from backend.app.services.queue_todo import PlateSwap, TodoJob, build_todo
from backend.app.utils.bed_types import (
    PLATE_TYPE_ANY,
    PLATE_TYPE_FROM_FILE,
    InstalledPlate,
    bed_type_label,
    normalize_bed_type,
    plate_label,
    plate_mismatch,
)
from backend.app.utils.printer_models import (
    gcode_mismatch_message,
    is_gcode_compatible,
    normalize_printer_model,
)
from backend.app.utils.threemf_tools import (
    extract_plate_metadata_from_3mf,
    extract_print_time_from_3mf,
    is_unsliced_3mf,
    slice_filament_is_used,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/queue", tags=["queue"])

# Answer to a caller who may not start a job that waits for review (#1620)
_AWAITING_REVIEW = "This job waits for review: someone who can manage all queue jobs has to start it"


def _json_list(raw: str | None) -> list | None:
    """A JSON list column, or None when empty or unreadable."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, list) else None


def queued_for_model(model: str):
    """The clause for an "Any <model>" job that ``model`` may print (#3815).

    A job with alternatives names only its first candidate's model on the row;
    the others are in ``print_queue_variants``, and the scheduler offers the job
    to each of them whose file is still in the library, not in the trash
    (``_candidates_for``), so a printer of any of those models lists it too.
    """
    model = model.lower()
    # A model the job may also run on (#2590): stored as a JSON list, so the
    # quoted name is matched; LIKE's own wildcards in it are escaped.
    quoted = '%"' + model.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + '"%'
    return or_(
        and_(~PrintQueueItem.variants.any(), func.lower(PrintQueueItem.target_model) == model),
        and_(
            ~PrintQueueItem.variants.any(),
            func.lower(PrintQueueItem.extra_target_models).like(quoted, escape="\\"),
        ),
        PrintQueueItem.variants.any(
            and_(
                func.lower(PrintQueueVariant.target_model) == model,
                PrintQueueVariant.library_file.has(LibraryFile.deleted_at.is_(None)),
            )
        ),
    )


def offered_to_model(item: PrintQueueItem, model: str) -> bool:
    """``queued_for_model`` for a loaded item: the models the scheduler offers it to."""
    model = model.lower()
    if not item.variants:
        return bool(item.target_model) and (
            item.target_model.lower() == model or model in (m.lower() for m in item.extra_models)
        )
    return any(
        variant.target_model.lower() == model
        and variant.library_file is not None
        and variant.library_file.deleted_at is None
        for variant in item.variants
    )


def _plate_type_from_3mf(file_path: Path | None, plate_id: int | None) -> str | None:
    """The plate type to store for a 3MF's plate (#1306).

    A base-type key when the file names a plate we recognise, PLATE_TYPE_ANY
    when it does not (Default Plate, an unknown slicer string), and None only
    when the file could not be read — the scheduler then derives it later.
    """
    if file_path is None or not file_path.exists():
        return None
    try:
        return normalize_bed_type(extract_plate_metadata_from_3mf(file_path, plate_id).bed_type) or PLATE_TYPE_ANY
    except Exception as e:  # a plate hint must never break queueing
        logger.debug("Could not read bed type from %s: %s", file_path, e)
        return None


def _requested_plate_type(value: str | None) -> str:
    """Validate an explicit ``required_plate_type``; "any"/null mean no constraint."""
    if value is None or value.strip().lower() == PLATE_TYPE_ANY:
        return PLATE_TYPE_ANY
    normalized = normalize_bed_type(value)
    if normalized is None:
        raise HTTPException(400, f"Unknown build plate type: {value}")
    return normalized


def _variant_plate_types(item: PrintQueueItem, requested: str | None) -> dict[int, str | None]:
    """Plate type per printer alternative of *item* (#671), by variant id.

    Each alternative is its own slice, so a job can only follow every file's
    plate or ignore plates altogether; one type or pattern cannot fit them all.
    """
    if requested is not None and requested.strip().lower() == PLATE_TYPE_FROM_FILE:
        return {v.id: _plate_type_from_3mf(_library_path(v.library_file), v.plate_id) for v in item.variants}
    if _requested_plate_type(requested) != PLATE_TYPE_ANY:
        raise HTTPException(400, "One plate type cannot be set for a job with printer alternatives")
    return {v.id: PLATE_TYPE_ANY for v in item.variants}


def _apply_variant_plate_types(item: PrintQueueItem, types: dict[int, str | None]) -> None:
    for variant in item.variants:
        if variant.id in types:
            variant.required_plate_type = types[variant.id]


def _library_path(library_file: LibraryFile | None) -> Path | None:
    if library_file is None:
        return None
    path = Path(library_file.file_path)
    return path if path.is_absolute() else settings.base_dir / library_file.file_path


async def _validate_plate_pattern(db: AsyncSession, pattern: str | None, plate_type: str | None) -> str | None:
    """The stored spelling of a requested plate pattern, or None for no pattern (#1306).

    A pattern narrows the plate type the file was sliced for, so it must be one
    set up under that type. Checked at queue time so a job can never ask for a
    plate it could not print on, which would hold it for a swap that never helps.
    """
    pattern = " ".join((pattern or "").split()) or None
    if pattern is None:
        return None
    if not plate_type or plate_type == PLATE_TYPE_ANY:
        raise HTTPException(400, "A plate pattern needs the plate type the file was sliced for")
    from backend.app.services.build_plate_config import load_plate_config

    found = (await load_plate_config(db)).find_pattern(plate_type, pattern)
    if found is None:
        raise HTTPException(
            400, f"No {pattern} plate is set up for {bed_type_label(plate_type)}, the plate this job was sliced for"
        )
    return found.name


def _variant_summaries(item: PrintQueueItem) -> list[QueueVariantSummary]:
    """Cross-model candidates for display (#671), or [] if they weren't loaded.

    Every route that builds a queue response eager-loads ``variants``. Reading
    the attribute unguarded would still be a landmine for the next one that
    doesn't: a lazy load on an async session raises rather than degrading, so a
    forgotten ``selectinload`` would turn a card render into a 500.
    """
    if "variants" in inspect(item).unloaded:
        return []
    return [
        QueueVariantSummary(
            library_file_id=v.library_file_id,
            filename=v.library_file.filename if v.library_file else "",
            target_model=v.target_model,
            position=v.position,
            clears_plate=bool(v.clears_plate),
            required_filament_types=_json_list(v.required_filament_types),
            filament_overrides=_json_list(v.filament_overrides),
            plate_id=v.plate_id,
            required_plate_type=v.required_plate_type,
            print_time_seconds=v.print_time_seconds,
            file_available=v.library_file is not None and v.library_file.deleted_at is None,
        )
        for v in item.variants
    ]


def _extract_filament_types_from_3mf(file_path: Path, plate_id: int | None = None) -> list[str]:
    """Extract unique filament types from a 3MF file.

    Args:
        file_path: Path to the 3MF file
        plate_id: Optional plate index to filter for (for multi-plate files)

    Returns:
        List of unique filament types (e.g., ["PLA", "PETG"])
    """
    types: set[str] = set()

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            if "Metadata/slice_info.config" not in zf.namelist():
                return []

            content = zf.read("Metadata/slice_info.config").decode()
            root = ET.fromstring(content)

            if plate_id is not None:
                # Find the plate element with matching index
                for plate_elem in root.findall(".//plate"):
                    plate_index = None
                    for meta in plate_elem.findall("metadata"):
                        if meta.get("key") == "index":
                            try:
                                plate_index = int(meta.get("value", "0"))
                            except ValueError:
                                pass  # Skip plate with unparseable index
                            break

                    if plate_index == plate_id:
                        for filament_elem in plate_elem.findall("filament"):
                            filament_type = filament_elem.get("type", "")
                            used_g = filament_elem.get("used_g", "0")
                            try:
                                used_grams = float(used_g)
                            except (ValueError, TypeError):
                                used_grams = 0
                            if slice_filament_is_used(filament_elem, used_grams) and filament_type:
                                types.add(filament_type)
                        break
            else:
                # No plate_id specified - extract all used filaments
                for filament_elem in root.findall(".//filament"):
                    filament_type = filament_elem.get("type", "")
                    used_g = filament_elem.get("used_g", "0")
                    try:
                        used_grams = float(used_g)
                    except (ValueError, TypeError):
                        used_grams = 0
                    if slice_filament_is_used(filament_elem, used_grams) and filament_type:
                        types.add(filament_type)

    except Exception as e:
        logger.warning("Failed to extract filament types from %s: %s", file_path, e)

    return sorted(types)


# Local alias kept so existing call sites stay compact; the implementation lives
# in utils/threemf_tools.py so the notification path (main.py) can reuse it
# without importing from a routes module (#1785).
_extract_print_time_from_3mf = extract_print_time_from_3mf


async def _assert_can_queue_archive(
    archive: PrintArchive, current_user: User | ApiKeyActor | None, printer_scope: PrinterScope
) -> None:
    """Gate turning *archive* into a print. Raises rather than returning a verdict.

    Shared by every route that creates queue items from an archive, so a new
    one can't quietly become a weaker door to the same action than
    ``POST /queue/`` is.

    Three checks:

    * The archive must not be deleted, and one the caller sees: on a printer
      they may use, or printed on one (archive redesign); otherwise it reads
      as missing, as the archive routes answer.
    * IDOR fix (maziggy/bambuddy-security #2): without this, a caller with
      QUEUE_CREATE could queue any user's archive even without ARCHIVES_READ on
      it — Landon's PoC enumerated this on admin's archives as operator1. Gate
      on ARCHIVES_READ_ALL OR ownership. 404 (not 403) so we don't leak "this
      id exists but you can't queue it" for enumeration.
    * Reprint perm gate (#1625): the legacy ``/archives/{id}/reprint`` endpoint
      required ARCHIVES_REPRINT_OWN/ALL, and every route that replaces it must
      keep that gate or an operator with QUEUE_CREATE could reprint via a
      direct API call even when explicitly denied reprint perm. Mirrors the
      frontend ``canModify('archives', 'reprint', ...)`` helper: REPRINT_ALL
      allows any archive, REPRINT_OWN allows own only, ownerless archives
      require REPRINT_ALL (fail-closed).
    """
    # A deleted archive, or one from a printer the caller can't use, reads as
    # missing, like the archive routes answer for it.
    if archive.deleted_at is not None:
        raise HTTPException(404, "Archive not found")
    if not printer_scope.allows(archive.printer_id):
        from backend.app.core import database
        from backend.app.services.archive_scope import printed_in_scope

        async with database.async_session() as db:
            if not await printed_in_scope(db, archive, printer_scope):
                raise HTTPException(404, "Archive not found")
    # None is auth off (for an API key too).
    if current_user is None:
        return
    owns_archive = archive.created_by_id is not None and archive.created_by_id == current_user.id
    # An ownerless archive is no one's own, also not a caller without an id.
    if not current_user.has_permission(Permission.ARCHIVES_READ_ALL.value) and not owns_archive:
        raise HTTPException(404, "Archive not found")
    has_reprint = current_user.has_permission(Permission.ARCHIVES_REPRINT_ALL.value) or (
        owns_archive and current_user.has_permission(Permission.ARCHIVES_REPRINT_OWN.value)
    )
    if not has_reprint:
        raise HTTPException(
            status_code=403,
            detail="Permission archives:reprint_own or archives:reprint_all required",
        )


def _assert_can_queue_library_file(library_file: LibraryFile, current_user: User | ApiKeyActor | None) -> None:
    """Gate turning *library_file* into a print — LIBRARY_READ_ALL or ownership."""
    # None is auth off. An API key arrives as its RequestActor, never None.
    if current_user is None:
        return
    # An ownerless file is no one's own, also not a caller without an id.
    owns_file = library_file.created_by_id is not None and library_file.created_by_id == current_user.id
    if not current_user.has_permission(Permission.LIBRARY_READ_ALL.value) and not owns_file:
        raise HTTPException(404, "Library file not found")


async def _is_orders_last_source(db: AsyncSession, item: PrintQueueItem) -> bool:
    """True when deleting *item* would leave an order owing runs it can't queue.

    Dispatch produces the runs an order still owes by cloning an existing
    queue item for the same plate — that row is the only record of the printer
    target, AMS mapping and print options the user chose. Delete the last one
    while the plate still has a target and the order is stranded: it goes on
    reporting work outstanding with no way left to produce it (#2960).
    """
    if item.batch_id is None:
        return False

    # A cancelled order can never dispatch again, so nothing about it can be
    # stranded and its leftover rows must stay deletable — tidying up after a
    # cancel is the most likely reason anyone deletes them.
    status = (await db.execute(select(PrintBatch.status).where(PrintBatch.id == item.batch_id))).scalar_one_or_none()
    if status == "cancelled":
        return False

    plate_scope = (
        PrintBatchPlate.plate_id == item.plate_id if item.plate_id is not None else PrintBatchPlate.plate_id.is_(None)
    )
    # first(), not scalar_one_or_none(): a UNIQUE(batch_id, plate_id) does not
    # constrain NULL plate_ids on either dialect, and a duplicate whole-file
    # row must not turn a delete into a 500.
    target = (
        (
            await db.execute(
                select(PrintBatchPlate.quantity_target)
                .where(PrintBatchPlate.batch_id == item.batch_id)
                .where(plate_scope)
                .order_by(PrintBatchPlate.quantity_target.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    # No target row: a grouping, or a plate assigned into the order by hand.
    # A target of 0 is legal and means the plate is not wanted. Neither owes
    # anything, so neither can be stranded.
    if not target:
        return False

    item_scope = (
        PrintQueueItem.plate_id == item.plate_id if item.plate_id is not None else PrintQueueItem.plate_id.is_(None)
    )
    survivor = (
        await db.execute(
            select(PrintQueueItem.id)
            .where(PrintQueueItem.batch_id == item.batch_id)
            .where(item_scope)
            .where(PrintQueueItem.id != item.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    return survivor is None


async def _assert_can_dispatch_batch_sources(
    db: AsyncSession, batch_id: int, current_user: User | ApiKeyActor | None, printer_scope: PrinterScope
) -> None:
    """Apply the ``POST /queue/`` source-file gates to everything a dispatch would print.

    Dispatching clones existing queue items, so without this it would be a
    weaker door to the same outcome: a caller holding QUEUE_CREATE and
    QUEUE_UPDATE_ALL but explicitly denied ``archives:reprint_*`` could start
    prints through an order that ``POST /queue/`` would have refused them.

    Every distinct source among the batch's items is checked, including the
    library files behind cross-model variants — those get cloned too, and any
    one of them may be the file that actually runs.
    """
    archive_ids = set(
        (
            await db.execute(
                select(PrintQueueItem.archive_id)
                .where(PrintQueueItem.batch_id == batch_id)
                .where(PrintQueueItem.archive_id.is_not(None))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    library_file_ids = set(
        (
            await db.execute(
                select(PrintQueueItem.library_file_id)
                .where(PrintQueueItem.batch_id == batch_id)
                .where(PrintQueueItem.library_file_id.is_not(None))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    library_file_ids |= set(
        (
            await db.execute(
                select(PrintQueueVariant.library_file_id)
                .join(PrintQueueItem, PrintQueueVariant.queue_item_id == PrintQueueItem.id)
                .where(PrintQueueItem.batch_id == batch_id)
                .distinct()
            )
        )
        .scalars()
        .all()
    )

    for archive_id in archive_ids:
        archive = (await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))).scalar_one_or_none()
        # A deleted source can't be printed; dispatch will fail on it anyway.
        if archive is not None:
            await _assert_can_queue_archive(archive, current_user, printer_scope)

    for library_file_id in library_file_ids:
        library_file = (
            await db.execute(LibraryFile.active().where(LibraryFile.id == library_file_id))
        ).scalar_one_or_none()
        if library_file is not None:
            _assert_can_queue_library_file(library_file, current_user)


async def _resolve_source_path(db: AsyncSession, item: PrintQueueItem) -> Path | None:
    """Resolve an existing queue item's source 3MF on disk, or None."""
    if item.archive_id:
        result = await db.execute(select(PrintArchive).where(PrintArchive.id == item.archive_id))
        archive = result.scalar_one_or_none()
        if archive:
            return settings.base_dir / archive.file_path
    elif item.library_file_id:
        result = await db.execute(LibraryFile.active().where(LibraryFile.id == item.library_file_id))
        library_file = result.scalar_one_or_none()
        if library_file:
            lib_path = Path(library_file.file_path)
            return lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path
    return None


async def _trusted_item_estimated_cost(
    db: AsyncSession,
    item: PrintQueueItem,
    *,
    printer_id: int | None,
    plate_id: int | None,
    ams_mapping: list[int] | str | None,
    spoolman_once: SpoolmanOnce | None = None,
) -> float | None:
    """Recompute an existing queue item's cost from its persisted source.

    None with billing off: the estimate is what the budget check reads and
    the dispatch reserves, and pricing it can mean asking Spoolman (#3580).
    A caller pricing more than one item passes them one ``spoolman_once``.
    """

    if not await is_billing_enabled(db):
        return None
    spoolman_once = spoolman_once or SpoolmanOnce()
    if item.archive_id:
        archive = await db.scalar(select(PrintArchive).where(PrintArchive.id == item.archive_id))
        return await estimate_queue_source_cost(
            db,
            archive=archive,
            plate_id=plate_id,
            ams_mapping=ams_mapping,
            printer_id=printer_id,
            spoolman_once=spoolman_once,
        )
    if item.library_file_id:
        library_file = await db.scalar(LibraryFile.active().where(LibraryFile.id == item.library_file_id))
        return await estimate_queue_source_cost(
            db,
            library_file=library_file,
            plate_id=plate_id,
            ams_mapping=ams_mapping,
            printer_id=printer_id,
            spoolman_once=spoolman_once,
        )

    result = await db.execute(
        select(PrintQueueVariant, LibraryFile)
        .join(LibraryFile, LibraryFile.id == PrintQueueVariant.library_file_id)
        .where(PrintQueueVariant.queue_item_id == item.id)
    )
    estimates = [
        await estimate_queue_source_cost(
            db,
            library_file=library_file,
            plate_id=variant.plate_id,
            ams_mapping=variant.ams_mapping,
            printer_id=printer_id,
            spoolman_once=spoolman_once,
        )
        for variant, library_file in result.all()
    ]
    if not estimates or any(cost is None for cost in estimates):
        return None
    return max(cost for cost in estimates if cost is not None)


def _archive_display_name(archive: PrintArchive) -> str:
    """What the queue row calls an archive's job: its print name, else its file."""
    return archive.print_name or archive.filename


def _library_display_name(library_file: LibraryFile) -> str:
    """What the queue row calls a library file's job: its print name, else its file."""
    metadata = library_file.file_metadata
    return (metadata.get("print_name") if metadata else None) or library_file.filename


def _queue_item_display_name(item: PrintQueueItem) -> str:
    """The job's name as the queue row shows it, for the "To do" list (#3615).

    The row is named in the frontend (``queueItemDisplayName``) from the fields
    ``_enrich_response`` fills; this reads the same values in the same order:
    the archive's name unless it is deleted, the library file's, the first
    cross-model candidate's filename with "+N more" (#671), then "File #<id>"
    of the archive or library file. A job with nothing left to point at, which
    the row calls "File #null", is "#<item id>" here.
    """
    if item.archive is not None and item.archive.deleted_at is None and (name := _archive_display_name(item.archive)):
        return name
    if item.library_file is not None and (name := _library_display_name(item.library_file)):
        return name
    if variants := _variant_summaries(item):
        others = len(variants) - 1
        return f"{variants[0].filename} +{others} more" if others > 0 else variants[0].filename
    file_id = item.archive_id if item.archive_id is not None else item.library_file_id
    return f"File #{file_id}" if file_id is not None else f"#{item.id}"


def _moves_cost_center(item: PrintQueueItem, update_data: dict) -> bool:
    """Whether an edit bills the job to another cost center (#4026)."""
    return "cost_center_id" in update_data and update_data["cost_center_id"] != item.cost_center_id


async def _ensure_creator_may_bill(
    db: AsyncSession,
    item: PrintQueueItem,
    *,
    cost_center_id: int | None,
    estimated_cost: float | None,
) -> None:
    """Refuse moving a job to a center its creator may not print on (#4026).

    Dispatch checks the creator's right (``_start_print``), so such a move
    would save and the job fail later. Refused now, so whoever edits it hears
    about it when they make the change. The editor's own right is checked
    before this, so an editor who created the job gets their own 403. A job
    with no creator is dispatched with no user, so without this check.
    """
    creator = await db.get(User, item.created_by_id) if item.created_by_id is not None else None
    if creator is None:
        return
    try:
        await validate_print_budget(
            db,
            cost_center_id=cost_center_id,
            estimated_cost=estimated_cost,
            current_user=creator,
            exclude_queue_item_id=item.id,
        )
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        raise HTTPException(
            status_code=403,
            detail=f"{creator.username} created this job and can't print on that cost center",
        ) from exc


def _cost_center_name(item: PrintQueueItem) -> str | None:
    """The job's cost center by name (#4026), or None if it wasn't loaded.

    Shown on the queue row, and in the edit dialog of someone who may not read
    the center. Guarded like ``_variant_summaries``: a lazy load on an async
    session raises.
    """
    if "cost_center" in inspect(item).unloaded or item.cost_center is None:
        return None
    return item.cost_center.name


def _effective_clears_plate(item: PrintQueueItem) -> bool:
    """What a pending job's plate clearing reads as (#3576).

    A job with printer alternatives carries the flag per alternative; the item
    column only holds whatever the last resolve (even a merely tried candidate)
    folded onto the row, so it is not a reliable value until the job runs. A
    pending job therefore reports "all alternatives clear" -- the strict reading
    the create path stores. Printing / finished jobs keep the column, which holds
    the winner's value.
    """
    if item.status == "pending" and "variants" not in inspect(item).unloaded and item.variants:
        return all(bool(v.clears_plate) for v in item.variants)
    return bool(item.clears_plate)


def _switches_clears_plate_on(item: PrintQueueItem, update_data: dict) -> bool:
    """Whether an edit turns a job's plate clearing on (#3576).

    Only that needs printers:clear_plate. The value the job already has, sent
    again by an edit that changes something else, grants nothing new; a job
    with alternatives has it when every alternative does, as
    ``_apply_clears_plate_update`` reads it.
    """
    if update_data.get("clears_plate") is not True:
        return False
    if item.variants:
        return not all(bool(v.clears_plate) for v in item.variants)
    return not item.clears_plate


def _apply_clears_plate_update(item: PrintQueueItem, update_data: dict) -> None:
    """Take ``clears_plate`` out of ``update_data``; set every alternative unless all already match.

    A value every alternative already has is a no-op, so nothing is rewritten.
    Any other explicit value (including "off" on a mixed job) is applied to the
    item column and to every alternative. Without alternatives the field stays
    in ``update_data`` and is written as usual.
    """
    if not item.variants or "clears_plate" not in update_data:
        return
    sent = update_data.pop("clears_plate")
    if sent is None or all(bool(v.clears_plate) == bool(sent) for v in item.variants):
        return
    item.clears_plate = bool(sent)
    for variant in item.variants:
        variant.clears_plate = bool(sent)


def _preheat_note(raw: str | None) -> dict | None:
    """The stored preheat note (#3839); a row it can't be read from has none."""
    if not raw:
        return None
    try:
        note = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return note if isinstance(note, dict) else None


def _gate_failed_models(item: PrintQueueItem) -> list[str]:
    """The models the scheduler's last pass found holding this waiting model job (#3965).

    Kept by the scheduler rather than read from the waiting text: a job with
    alternatives names the model of the version it checked last on the row,
    not the one whose printer failed.
    """
    if item.status != "pending" or item.printer_id is not None:
        return []
    from backend.app.services.print_scheduler import scheduler as _scheduler

    return list(_scheduler._gate_models.get(item.id, ()))


def _enrich_response(item: PrintQueueItem) -> PrintQueueItemResponse:
    """Add nested archive/printer/library_file info to response."""
    # Parse ams_mapping from JSON string BEFORE model_validate
    ams_mapping_parsed = None
    if item.ams_mapping:
        try:
            ams_mapping_parsed = json.loads(item.ams_mapping)
        except json.JSONDecodeError:
            ams_mapping_parsed = None

    # Parse required_filament_types from JSON string
    required_filament_types_parsed = None
    if item.required_filament_types:
        try:
            required_filament_types_parsed = json.loads(item.required_filament_types)
        except json.JSONDecodeError:
            required_filament_types_parsed = None

    # Parse filament_overrides from JSON string
    filament_overrides_parsed = None
    if item.filament_overrides:
        try:
            filament_overrides_parsed = json.loads(item.filament_overrides)
        except json.JSONDecodeError:
            filament_overrides_parsed = None

    # Parse nozzle_mapping from JSON string (#1780 — H2C rack slicer-pick
    # preservation). Nullable opaque JSON blob stored verbatim from
    # BambuStudio's project_file; surface it parsed for the response model
    # and any future "edit print → nozzle" UI.
    nozzle_mapping_parsed = None
    if item.nozzle_mapping:
        try:
            nozzle_mapping_parsed = json.loads(item.nozzle_mapping)
        except json.JSONDecodeError:
            nozzle_mapping_parsed = None

    # The operator's rack-position pick (#1784), keyed by filament group. Sent
    # parsed so the print dialog can show which hotend each group will use.
    nozzle_rack_choice_parsed = None
    if item.nozzle_rack_choice:
        try:
            nozzle_rack_choice_parsed = json.loads(item.nozzle_rack_choice)
        except json.JSONDecodeError:
            nozzle_rack_choice_parsed = None

    # Slots sent with a spool of another colour (#3279), for the queue row.
    color_substitutions_parsed = None
    if item.color_substitutions:
        try:
            parsed = json.loads(item.color_substitutions)
            # Validated here, not by the response model: one bad row must not
            # fail the whole queue list.
            color_substitutions_parsed = [ColorSubstitution.model_validate(entry).model_dump() for entry in parsed]
        except (json.JSONDecodeError, TypeError, ValidationError):
            color_substitutions_parsed = None

    nozzles_info_parsed = None
    if item.nozzles_info:
        try:
            nozzles_info_parsed = json.loads(item.nozzles_info)
        except json.JSONDecodeError:
            nozzles_info_parsed = None

    # Create response with parsed ams_mapping
    item_dict = {
        "id": item.id,
        "printer_id": item.printer_id,
        "target_model": item.target_model,
        "extra_target_models": item.extra_models,
        "target_location": item.target_location,
        "required_filament_types": required_filament_types_parsed,
        "filament_overrides": filament_overrides_parsed,
        "waiting_reason": item.waiting_reason,
        "required_plate_type": item.required_plate_type,
        "required_plate_pattern": item.required_plate_pattern,
        "archive_id": item.archive_id,
        "library_file_id": item.library_file_id,
        "cost_center_id": item.cost_center_id,
        "cost_center_name": _cost_center_name(item),
        "estimated_cost": item.estimated_cost,
        "position": item.position,
        "scheduled_time": item.scheduled_time,
        "require_previous_success": item.require_previous_success,
        "auto_off_after": item.auto_off_after,
        "manual_start": item.manual_start,
        "filament_short": bool(item.filament_short),
        "skip_filament_check": bool(item.skip_filament_check),
        "ams_mapping": ams_mapping_parsed,
        "plate_id": item.plate_id,
        "bed_levelling": item.bed_levelling,
        "flow_cali": item.flow_cali,
        "vibration_cali": item.vibration_cali,
        "layer_inspect": item.layer_inspect,
        "timelapse": item.timelapse,
        "use_ams": item.use_ams,
        "nozzle_offset_cali": item.nozzle_offset_cali,
        "confirm_outcome": item.confirm_outcome,
        "clears_plate": _effective_clears_plate(item),
        "preheat_override": item.preheat_override,
        "preheat_chamber_target_override": item.preheat_chamber_target_override,
        "preheat_note": _preheat_note(item.preheat_note),
        "label": item.label,
        "status": item.status,
        "started_at": item.started_at,
        "completed_at": item.completed_at,
        "error_message": item.error_message,
        "created_at": item.created_at,
        # User tracking (Issue #206)
        "created_by_id": item.created_by_id,
        "created_by_username": item.created_by.username if item.created_by else None,
        # Batch grouping
        "batch_id": item.batch_id,
        "batch_name": item.batch.name if item.batch else None,
        # SJF scheduling
        "been_jumped": item.been_jumped,
        # Auto-print G-code injection
        "gcode_injection": item.gcode_injection,
        # H2C rack-swap nozzle pick (#1780)
        "nozzle_mapping": nozzle_mapping_parsed,
        "nozzle_rack_choice": nozzle_rack_choice_parsed,
        "nozzles_info": nozzles_info_parsed,
        "color_substitutions": color_substitutions_parsed,
        "cleanup_library_after_dispatch": item.cleanup_library_after_dispatch,
        # Cross-model alternatives (#671). Guarded rather than read directly:
        # every route that reaches here eager-loads the relationship, but a
        # caller that forgets would trigger a lazy load, and a lazy load on an
        # async session raises rather than degrading. An empty list is the
        # correct answer for the ordinary item this would most likely be.
        "variants": _variant_summaries(item),
        "gate_failed_models": _gate_failed_models(item),
    }
    response = PrintQueueItemResponse(**item_dict)
    if item.archive:
        # Soft-deleted archive: files are gone from disk but the row stays
        # (its filament/cost contribution still flows into stats per #1343).
        # Suppress the archive-derived UI surface so the queue page doesn't
        # 404-storm the thumbnail / plates / plate-thumbnail endpoints — the
        # frontend's existing truthy gate on archive_thumbnail covers it
        # (#1348 follow-up). The archive_deleted flag lets the UI render a
        # "source deleted" badge on these rows.
        if item.archive.deleted_at is not None:
            response.archive_deleted = True
        else:
            response.archive_name = _archive_display_name(item.archive)
            response.archive_thumbnail = item.archive.thumbnail_path
            response.print_time_seconds = item.archive.print_time_seconds
            response.filament_used_grams = item.archive.filament_used_grams
            response.filament_type = item.archive.filament_type
            response.filament_color = item.archive.filament_color
            response.layer_height = item.archive.layer_height
            response.nozzle_diameter = item.archive.nozzle_diameter
            response.sliced_for_model = item.archive.sliced_for_model
            response.bed_type = item.archive.bed_type
            # Marks history/reprint rows whose archive carries the slicer's own
            # live-resolved AMS-slot pick (extra_data.slicer_ams_mapping) — see
            # `_extract_slicer_ams_mapping_json` in virtual_printer/manager.py.
            #
            # Only when the saved mapping was resolved against *this* row's
            # printer: a global tray ID means nothing on another printer, so
            # that's the exact condition under which the mapping is reused. A
            # badge on a row where nothing gets reused would be a lie (#2700
            # review). Model-based rows (printer_id None) never match, which is
            # correct — the mapping is not reused there either.
            extra = item.archive.extra_data if isinstance(item.archive.extra_data, dict) else {}
            saved_mapping = extra.get("slicer_ams_mapping")
            response.archive_has_slicer_ams_mapping = (
                isinstance(saved_mapping, dict)
                and isinstance(saved_mapping.get("mapping"), list)
                and item.printer_id is not None
                and saved_mapping.get("printer_id") == item.printer_id
            )
            if item.plate_id:
                archive_path = settings.base_dir / item.archive.file_path
                if archive_path.exists():
                    # One cached parse for all three per-plate overrides (#2573).
                    plate_meta = extract_plate_metadata_from_3mf(archive_path, item.plate_id)
                    if plate_meta.print_time_seconds is not None:
                        response.print_time_seconds = plate_meta.print_time_seconds
                    if plate_meta.filament_used_grams > 0:
                        response.filament_used_grams = plate_meta.filament_used_grams
                    if plate_meta.bed_type:
                        response.bed_type = plate_meta.bed_type
    # No archive yet (a virtual printer's upload is a File Manager file until
    # it prints), but the job keeps the slicer's pick for it; shown, like the
    # archive's above, only while the job is on the printer it was made on.
    pick = slicer_ams_pick.unpack(item.slicer_ams_mapping)
    if pick is not None and item.printer_id is not None and pick[1] == item.printer_id:
        response.slicer_ams_mapping = pick[0]
        response.archive_has_slicer_ams_mapping = True
    if item.library_file:
        response.library_file_name = _library_display_name(item.library_file)
        response.library_file_thumbnail = item.library_file.thumbnail_path
        # Get metadata from library file if no archive
        if not item.archive and item.library_file.file_metadata:
            response.print_time_seconds = item.library_file.file_metadata.get("print_time_seconds")
            response.filament_used_grams = item.library_file.file_metadata.get("filament_used_grams")
            response.filament_type = item.library_file.file_metadata.get("filament_type")
            response.filament_color = item.library_file.file_metadata.get("filament_color")
            response.layer_height = item.library_file.file_metadata.get("layer_height")
            response.nozzle_diameter = item.library_file.file_metadata.get("nozzle_diameter")
            response.sliced_for_model = item.library_file.file_metadata.get("sliced_for_model")
            response.bed_type = item.library_file.file_metadata.get("bed_type")
        if item.plate_id:
            lib_path = Path(item.library_file.file_path)
            library_file_path = lib_path if lib_path.is_absolute() else settings.base_dir / item.library_file.file_path
            if library_file_path.exists():
                # One cached parse for all three per-plate overrides (#2573).
                plate_meta = extract_plate_metadata_from_3mf(library_file_path, item.plate_id)
                if plate_meta.print_time_seconds is not None:
                    response.print_time_seconds = plate_meta.print_time_seconds
                if plate_meta.filament_used_grams > 0:
                    response.filament_used_grams = plate_meta.filament_used_grams
                if plate_meta.bed_type:
                    response.bed_type = plate_meta.bed_type
    # A job with alternatives runs whichever version a printer takes (#3823).
    # Until one does, it shows the longest time of the versions that can
    # print (a time of 0 or less is unknown), the worst case: the scheduler
    # writes each version it checks against a printer onto the row, so the
    # file read above may be one that never runs. Once a printer has taken
    # one, as on the queue page, its file's time above stands.
    if response.variants and item.printer_id is None:
        estimates = [
            v.print_time_seconds
            for v in response.variants
            if v.file_available and v.print_time_seconds is not None and v.print_time_seconds > 0
        ]
        response.print_time_seconds = max(estimates) if estimates else None
    if item.printer:
        response.printer_name = item.printer.name
    return response


def saved_slicer_ams_mapping(archive: PrintArchive | None, printer_id: int | None) -> str | None:
    """The AMS slots the slicer picked when *archive* printed, as JSON, for a
    reprint on that same printer; None otherwise.

    Slot numbers mean something only on the printer they were picked on, so a
    model-based job (no printer) or one for another printer gets none.
    """
    if archive is None or not archive.extra_data or printer_id is None:
        return None
    saved = archive.extra_data.get("slicer_ams_mapping")
    if (
        isinstance(saved, dict)
        and saved.get("printer_id") == printer_id
        and isinstance(saved.get("mapping"), list)
        and saved["mapping"]
    ):
        return json.dumps(saved["mapping"])
    return None


def unsliced_file_message(filename: str) -> str:
    return f"{filename} isn't sliced yet. Slice it first, then print the sliced file."


def ensure_sliced(file_path: Path | None, filename: str) -> None:
    """Refuse a 3MF that holds no G-code, whatever its name says (#3435).

    A project saved from Studio as ``Foo.gcode.3mf`` without slicing was taken
    for a printable file. With a cost centre it was refused for the missing
    estimate -- "Estimated cost is required for cost center prints", which
    says nothing about the cause -- and without one it went to the printer.
    """
    if file_path is not None and file_path.name.lower().endswith(".3mf") and is_unsliced_3mf(file_path):
        raise HTTPException(400, unsliced_file_message(filename))


def library_file_disk_path(library_file: LibraryFile) -> Path:
    """Where a library file is on disk: rows store it relative to base_dir,
    older ones absolute."""
    lib_path = Path(library_file.file_path)
    return lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path


def printed_plate_of_multi_plate_file(file_path: Path | None) -> int | None:
    """The plate a dispatch of *file_path* prints when no plate is named, for
    a file with more than one sliced plate; None otherwise.

    Stored on a queue job that names none, it makes every later step (the
    filament a printer must have, the AMS mapping, the unmatched-filament
    check, charging) read the plate that prints rather than all of them.
    What prints does not change: the dispatch resolves the same plate.
    """
    if file_path is None or not file_path.name.lower().endswith(".3mf") or not file_path.exists():
        return None
    try:
        with zipfile.ZipFile(file_path) as zf:
            plates = [n for n in zf.namelist() if re.fullmatch(r"Metadata/plate_\d+\.gcode", n)]
    except (OSError, zipfile.BadZipFile):
        return None
    if len(plates) < 2:
        return None
    from backend.app.services.print_scheduler import _effective_plate_id

    return _effective_plate_id(None, file_path)


async def _queue_item_sliced_for(db: AsyncSession, item: PrintQueueItem) -> str | None:
    """The model a queue item's file was sliced for, None when it does not say."""
    if item.archive_id:
        result = await db.execute(select(PrintArchive.sliced_for_model).where(PrintArchive.id == item.archive_id))
        return result.scalar_one_or_none()
    if item.library_file_id:
        result = await db.execute(select(LibraryFile).where(LibraryFile.id == item.library_file_id))
        lib = result.scalar_one_or_none()
        return (lib.file_metadata or {}).get("sliced_for_model") if lib else None
    return None


async def _extra_models_json(
    db: AsyncSession, extra_models: list[str] | None, target_model: str | None, sliced_for: str | None
) -> str | None:
    """The more models a job may run on, validated and stored as JSON (#2590).

    Only models whose G-code is interchangeable with both the job's target model
    and the model its file was sliced for: the operator's pick narrows the
    family, never widens it. Unlike the target model's own check, unknown slice
    metadata does not let anything through, since the target model then stands
    in for it. Each needs an active printer, stored in the printers' spelling.
    None when nothing is left.
    """
    if not extra_models:
        return None
    if not target_model:
        raise HTTPException(400, "More models need a target model: they are for a job that waits for any printer")
    chosen: list[str] = []
    for raw in extra_models:
        model = normalize_model_name(raw)
        if not model or model.lower() == target_model.lower() or model.lower() in (m.lower() for m in chosen):
            continue
        if not is_gcode_compatible(target_model, model) or not is_gcode_compatible(sliced_for, model):
            raise HTTPException(
                400,
                f"A job for {target_model} printers cannot also go to {model} printers: their G-code is not interchangeable",
            )
        active = await _active_printer_model(db, model)
        if active is None:
            raise HTTPException(400, f"No active printers for model: {model}")
        chosen.append(active)
    return json.dumps(chosen) if chosen else None


async def _active_printer_model(db: AsyncSession, model: str) -> str | None:
    """The model as an active printer spells it, matched without regard to case
    as the scheduler matches it ("x1c" finds the X1Cs); None when no active
    printer is of that model. Stored in that spelling, a job compares equal
    wherever its model is compared exactly."""
    return (
        await db.execute(
            select(Printer.model)
            .where(func.lower(Printer.model) == model.lower())
            .where(Printer.is_active == True)  # noqa: E712
            .order_by(Printer.id)
            .limit(1)
        )
    ).scalar_one_or_none()


# What _enrich_response reads, loaded up front for a list of items.
_QUEUE_ITEM_LOADS = (
    selectinload(PrintQueueItem.archive),
    selectinload(PrintQueueItem.printer),
    selectinload(PrintQueueItem.library_file),
    selectinload(PrintQueueItem.created_by),
    selectinload(PrintQueueItem.batch),
    selectinload(PrintQueueItem.cost_center),
    # Cross-model candidates (#671) and their files, for the card label.
    selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
)


@router.get("/", response_model=list[PrintQueueItemResponse])
async def list_queue(
    printer_id: int | None = Query(None, description="Filter by printer (-1 for unassigned)"),
    status: str | None = Query(None, description="Filter by status; several may be given comma-separated"),
    target_model: str | None = Query(
        None, description="Filter by target model (also includes model-based items when combined with printer_id)"
    ),
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """List all queue items, optionally filtered by printer or status."""
    user, can_read_all = auth_result
    query = (
        select(PrintQueueItem)
        .options(*_QUEUE_ITEM_LOADS)
        # The order the scheduler dispatches in (#3200), so the first pending
        # item for a printer is the one it will start next -- which is what the
        # printer card's "Next in queue" shows. Sorting by printer first put
        # every "Any <model>" job (no printer_id) ahead of a job pinned to that
        # printer, whatever their positions.
        .order_by(PrintQueueItem.position, PrintQueueItem.id)
    )
    if user is not None and not can_read_all:
        query = query.where(PrintQueueItem.created_by_id == user.id)
    # Items bound to printers the caller can't see stay out (#1727)
    if (clause := printer_scope.where(PrintQueueItem.printer_id)) is not None:
        query = query.where(clause)

    if printer_id is not None:
        if printer_id == -1:
            # Special value: filter for unassigned items
            query = query.where(PrintQueueItem.printer_id.is_(None))
        else:
            # Resolve effective model: prefer explicit param, fall back to printer's DB model.
            # This ensures model-based "Any X" items are returned even when the frontend
            # doesn't send target_model (e.g. printer.model is NULL on the client side).
            effective_model = target_model
            if not effective_model:
                printer_row = (
                    await db.execute(select(Printer.model).where(Printer.id == printer_id))
                ).scalar_one_or_none()
                effective_model = printer_row

            if effective_model:
                # Include both printer-specific items AND model-based (unassigned) items
                query = query.where(
                    or_(
                        PrintQueueItem.printer_id == printer_id,
                        and_(
                            PrintQueueItem.printer_id.is_(None),
                            queued_for_model(effective_model),
                        ),
                    )
                )
            else:
                query = query.where(PrintQueueItem.printer_id == printer_id)
    elif target_model:
        query = query.where(queued_for_model(target_model))
    if status:
        # Several statuses, comma-separated (?status=pending,printing).
        statuses = [part.strip() for part in status.split(",") if part.strip()]
        query = query.where(PrintQueueItem.status.in_(statuses))

    result = await db.execute(query)
    items = result.scalars().all()
    return [_enrich_response(item) for item in items]


def _may_start_item(
    actor: User | ApiKeyActor | None, item: PrintQueueItem, can_update_all: bool, printer_scope: PrinterScope
) -> bool:
    """Whether the start endpoint would let ``actor`` start ``item`` (#3615).

    The same rules as ``start_queue_item``: ownership for those without
    queue:update_all, the awaiting-review rule, and the model-target limit.
    """
    if actor is not None and not can_update_all:
        # A key without an owner owns nothing, so it needs update_all.
        if getattr(actor, "id", None) is None or not actor.has_permission(Permission.QUEUE_UPDATE_OWN.value):
            return False
    if not can_update_all and actor is not None:
        if item.created_by_id is not None and item.created_by_id != actor.id:
            return False
    if not may_start_queue_item(actor, can_update_all, item.created_by_id):
        return False
    if item.printer_id is None and item.target_model:
        try:
            ensure_model_target_allowed(actor, printer_scope)
        except HTTPException:
            return False
    return True


def _todo_plates(
    item: PrintQueueItem,
    printer_ids: Iterable[int],
    fitted: Mapping[int, InstalledPlate | None],
    models: Mapping[int, str | None],
    printing: Collection[int],
) -> tuple[frozenset[int], dict[int, PlateSwap]]:
    """Which of *printer_ids* have a plate for *item*, and what the others need (#1306).

    The scheduler's own test (``plate_mismatch``), so the list and the hold agree.
    A printer whose plate is not recorded, a job that takes any plate and one
    whose plate is not known yet ask for nothing.
    """
    fits: set[int] = set()
    swaps: dict[int, PlateSwap] = {}
    for pid in printer_ids:
        if item.printer_id is None and item.variants:
            model = (models.get(pid) or "").lower()
            types = [
                v.required_plate_type
                for v in item.variants
                if v.target_model.lower() == model and v.library_file is not None and v.library_file.deleted_at is None
            ]
        else:
            types = [item.required_plate_type]
        if not types or any(not t or t == PLATE_TYPE_ANY for t in types):
            return frozenset(), {}
        # A pattern was chosen for the item's own file, as in the scheduler.
        needs = [(t, item.required_plate_pattern if t == item.required_plate_type else None) for t in types if t]
        plate = fitted.get(pid)
        if plate is None or any(plate_mismatch(plate, t, pattern) is None for t, pattern in needs):
            fits.add(pid)
        elif pid not in printing:
            base_type, pattern = needs[0]
            swaps[pid] = PlateSwap(
                base_type, pattern, plate_label(base_type, pattern), plate_label(plate.base_type, plate.pattern)
            )
    return frozenset(fits), swaps


@router.get("/todo", response_model=QueueTodoResponse)
async def queue_todo(
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """What the waiting queue needs a person for, grouped by printer (#3615)."""
    from backend.app.api.routes.settings import get_setting, setting_is_true
    from backend.app.services.print_scheduler import (
        _could_take_printer,
        _print_running,
        _scheduled_later,
        _trashed_library_files,
        plate_changer_reads_empty,
        scheduler as _scheduler,
    )

    user, can_read_all = auth_result
    query = (
        select(PrintQueueItem)
        .options(
            selectinload(PrintQueueItem.archive).load_only(
                PrintArchive.id, PrintArchive.deleted_at, PrintArchive.print_name, PrintArchive.filename
            ),
            selectinload(PrintQueueItem.library_file).load_only(
                LibraryFile.id, LibraryFile.filename, LibraryFile.file_metadata, LibraryFile.deleted_at
            ),
            selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
        )
        .where(PrintQueueItem.status == "pending")
        .order_by(PrintQueueItem.position, PrintQueueItem.id)
    )
    if user is not None and not can_read_all:
        query = query.where(PrintQueueItem.created_by_id == user.id)
    if (clause := printer_scope.where(PrintQueueItem.printer_id)) is not None:
        query = query.where(clause)
    # A job scheduled for later waits for the clock, not for a person: the
    # scheduler does not look at it before then (#3968).
    now = datetime.now(timezone.utc)
    items = [item for item in (await db.execute(query)).scalars().all() if not _scheduled_later(item, now)]

    # Printers the caller may see, read once.
    printer_query = select(
        Printer.id,
        Printer.name,
        Printer.model,
        Printer.location,
        Printer.is_active,
        Printer.plate_capacity,
        Printer.plates_remaining,
        Printer.installed_plate_type,
        Printer.installed_plate_pattern,
    )
    if (clause := printer_scope.where_strict(Printer.id)) is not None:
        printer_query = printer_query.where(clause)
    printer_rows = (await db.execute(printer_query)).all()
    printer_names = {row.id: row.name or "" for row in printer_rows}

    # Whether the caller may start staged jobs at all, as the start endpoint reads it.
    can_update_all = actor is None or actor.has_permission(Permission.QUEUE_UPDATE_ALL.value)

    def model_key(model: str | None) -> str | None:
        return (normalize_printer_model(model) or model or "").lower() or None

    # The scheduler sends a model job only to the printers its creator may use
    # (#1727), so its printer entries are limited to those; read once per creator.
    creator_scopes: dict[int | None, PrinterScope] = {}

    # Build plates (#1306), read only while they are tracked.
    fitted_plates: dict[int, InstalledPlate | None] | None = None
    printing: set[int] = set()
    if setting_is_true(await get_setting(db, "build_plate_tracking_enabled")):
        fitted_plates = {
            row.id: InstalledPlate(row.installed_plate_type, row.installed_plate_pattern)
            if row.installed_plate_type
            else None
            for row in printer_rows
        }
        on_printer = await db.execute(
            select(PrintQueueItem.printer_id).where(
                PrintQueueItem.printer_id.is_not(None),
                or_(PrintQueueItem.status == "printing", PrintQueueItem.dispatching_at.is_not(None)),
            )
        )
        claimed = {pid for pid in on_printer.scalars() if pid is not None}
        printing = {pid for pid in printer_names if _print_running(pid, claimed)}
    printer_model_names = {row.id: row.model for row in printer_rows}

    jobs: list[TodoJob] = []
    for item in items:
        if item.printer_id is not None:
            if item.printer_id not in printer_names:
                continue
            ids = frozenset({item.printer_id})
            key = label = None
        else:
            if item.created_by_id not in creator_scopes:
                creator_scopes[item.created_by_id] = await _scheduler._creator_printer_scope(db, item.created_by_id)
            creator_scope = creator_scopes[item.created_by_id]
            ids = frozenset(
                row.id
                for row in printer_rows
                if row.is_active
                and creator_scope.allows(row.id)
                and _could_take_printer(item, row.id, row.model)
                and (not item.target_location or row.location == item.target_location)
            )
            key = model_key(item.target_model)
            label = item.target_model
        can_start = bool(item.manual_start) and _may_start_item(actor, item, can_update_all, printer_scope)
        # Held by "Only if the previous print succeeded" (#4021): the models the
        # scheduler last found it held on, with the printers still failed now,
        # so a Resume elsewhere drops the entry at once.
        gate_failed: dict[str, tuple[int, ...]] = {}
        if item.printer_id is None and item.require_previous_success:
            for gate_model in _scheduler._gate_models.get(item.id, ()):
                failed = await _scheduler._failed_printers_for_model(
                    db, item, gate_model, item.target_location, creator_scopes[item.created_by_id]
                )
                gate_failed[gate_model] = tuple(sorted(failed))
        # A staged job waits for its start, not for a plate yet.
        plate_fits, plate_swaps = (
            _todo_plates(item, ids, fitted_plates, printer_model_names, printing)
            if fitted_plates is not None and not item.manual_start and item.dispatching_at is None
            else (frozenset(), {})
        )
        jobs.append(
            TodoJob(
                item.id,
                _queue_item_display_name(item),
                ids,
                item.printer_id,
                key,
                label,
                bool(item.manual_start),
                can_start,
                _trashed_library_files(item),
                gate_failed,
                plate_fits,
                plate_swaps,
            )
        )

    require_plate_clear = setting_is_true(await get_setting(db, "require_plate_clear"))
    # A switched-off printer keeps the flag, so it is read for those too.
    plate_ids = [
        pid
        for pid in printer_names
        if plate_clear.applies(pid, require_plate_clear) and printer_manager.is_awaiting_plate_clear(pid)
    ]
    # Plate changers with no plate left (#3575), by capacity: a refill resets the count to it.
    plate_changer_empty = {
        row.id: row.plate_capacity
        for row in printer_rows
        if row.plate_capacity is not None and plate_changer_reads_empty(row.id, row.plates_remaining)
    }
    try:
        interlock = {
            pid: reason
            for pid, reason in (await ha_sensor_manager.blocked_printers(db)).items()
            if pid in printer_names
        }
    except Exception:
        # An interlock lookup that fails shows no interlock, as for the scheduler.
        interlock = {}
    power_failed = [pid for pid in _scheduler.power_on_failed_printers() if pid in printer_names]
    # Printers that say their card slot is empty (#3993), as the scheduler reads them.
    from backend.app.services.print_storage import reports_no_card

    no_sd_card = [
        row.id
        for row in printer_rows
        if row.id in printer_names
        and printer_manager.is_connected(row.id)
        and reports_no_card(printer_manager.get_status(row.id), row.model)
    ]

    return build_todo(
        jobs,
        printer_names,
        _scheduler.filament_holds_snapshot(),
        plate_ids,
        interlock,
        power_failed,
        plate_changer_empty,
        {row.id: row.model for row in printer_rows},
        no_sd_card,
    )


HISTORY_STATUSES = ("completed", "failed", "skipped", "cancelled")


def _history_conditions(
    user: User | ApiKeyActor | None,
    can_read_all: bool,
    printer_scope: PrinterScope,
    printer_id: int | None,
    status: str | None,
    location: str | None,
    label: str | None = None,
) -> list:
    """WHERE clauses for the history the caller sees under the page's filters.

    Mirrors what the Queue page used to filter in the browser: the printer and
    status selectors, and the location selector, which matches a model-based
    run by its target location and any other run by its printer's location.
    """
    statuses = [status] if status in HISTORY_STATUSES else list(HISTORY_STATUSES) if not status else []
    conditions: list[ColumnElement[bool]] = [PrintQueueItem.status.in_(statuses)]
    if user is not None and not can_read_all:
        conditions.append(PrintQueueItem.created_by_id == user.id)
    # Items bound to printers the caller can't see stay out (#1727)
    if (clause := printer_scope.where(PrintQueueItem.printer_id)) is not None:
        conditions.append(clause)
    if printer_id is not None:
        if printer_id == -1:
            conditions.append(PrintQueueItem.printer_id.is_(None))
        else:
            conditions.append(PrintQueueItem.printer_id == printer_id)
    if location:
        # Aliased so it can't correlate with a Printer joined by the caller
        located = aliased(Printer)
        no_target_location = or_(PrintQueueItem.target_location.is_(None), PrintQueueItem.target_location == "")
        conditions.append(
            or_(
                PrintQueueItem.target_location == location,
                and_(
                    no_target_location,
                    PrintQueueItem.printer_id.in_(select(located.id).where(located.location == location)),
                ),
            )
        )
    if label and label.strip():
        # Part of the job's own label, such as an order number (#3847).
        conditions.append(PrintQueueItem.label.icontains(label.strip(), autoescape=True))
    return conditions


@router.get("/history", response_model=PrintQueueHistoryResponse)
async def list_queue_history(
    printer_id: int | None = Query(None, description="Filter by printer (-1 for unassigned)"),
    status: str | None = Query(None, description="One of completed, failed, skipped, cancelled"),
    location: str | None = Query(None, description="Filter by location"),
    label: str | None = Query(None, description="Filter by part of the job's label (#3847)"),
    sort_by: Literal["date", "name", "printer"] = Query("date"),
    reverse: bool = Query(False, description="Flip the default order (newest first, A to Z)"),
    # No practical cap: "Show more" can grow the page to the whole history,
    # as the page always could.
    limit: int = Query(50, ge=1, le=1_000_000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Finished, failed, skipped and cancelled runs, one page at a time.

    The Queue page used to load the whole queue, history included, every five
    seconds and page through it in the browser. On a farm that is thousands of
    rows, each enriched from its 3MF, and the request held up every other one
    for over a minute.
    """
    user, can_read_all = auth_result
    conditions = _history_conditions(user, can_read_all, printer_scope, printer_id, status, location, label)

    total = (await db.execute(select(func.count(PrintQueueItem.id)).where(*conditions))).scalar_one()

    order: list[UnaryExpression[Any]]
    if sort_by == "name":
        # The name the row shows: a live archive's print name or file name,
        # else the library file's (its metadata print name is not sortable in
        # SQL, so the file name stands in for it).
        archive_name = case(
            (
                PrintArchive.deleted_at.is_(None),
                func.coalesce(func.nullif(PrintArchive.print_name, ""), PrintArchive.filename),
            ),
            else_=None,
        )
        name = func.lower(func.coalesce(func.nullif(archive_name, ""), LibraryFile.filename, ""))
        order = [name.desc() if reverse else name.asc()]
    elif sort_by == "printer":
        name = func.lower(func.coalesce(Printer.name, ""))
        order = [name.desc() if reverse else name.asc()]
    else:
        when = func.coalesce(PrintQueueItem.completed_at, PrintQueueItem.created_at)
        order = [when.asc() if reverse else when.desc()]
    order.append(PrintQueueItem.id.asc() if reverse else PrintQueueItem.id.desc())

    page_ids = list(
        (
            await db.execute(
                select(PrintQueueItem.id)
                .outerjoin(PrintArchive, PrintArchive.id == PrintQueueItem.archive_id)
                .outerjoin(LibraryFile, LibraryFile.id == PrintQueueItem.library_file_id)
                .outerjoin(Printer, Printer.id == PrintQueueItem.printer_id)
                .where(*conditions)
                .order_by(*order)
                .limit(limit)
                .offset(offset)
            )
        ).scalars()
    )

    # The other runs of the batches on this page, so a batch row counts them all
    batch_ids = (
        (
            await db.execute(
                select(PrintQueueItem.batch_id)
                .where(PrintQueueItem.id.in_(page_ids), PrintQueueItem.batch_id.isnot(None))
                .distinct()
            )
        )
        .scalars()
        .all()
        if page_ids
        else []
    )
    sibling_ids: list[int] = []
    if batch_ids:
        sibling_ids = list(
            (
                await db.execute(
                    select(PrintQueueItem.id)
                    .where(*conditions, PrintQueueItem.batch_id.in_(batch_ids), PrintQueueItem.id.notin_(page_ids))
                    .order_by(PrintQueueItem.id)
                )
            ).scalars()
        )

    ids = page_ids + sibling_ids
    rows = {}
    if ids:
        result = await db.execute(select(PrintQueueItem).options(*_QUEUE_ITEM_LOADS).where(PrintQueueItem.id.in_(ids)))
        rows = {item.id: item for item in result.scalars().all()}

    locations = (
        (
            await db.execute(
                select(PrintQueueItem.target_location)
                .where(
                    *_history_conditions(user, can_read_all, printer_scope, None, None, None),
                    PrintQueueItem.target_location.isnot(None),
                    PrintQueueItem.target_location != "",
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )

    return {
        "items": [_enrich_response(rows[i]) for i in ids if i in rows],
        "total": total,
        "locations": sorted(location for location in locations if location),
    }


@router.post("/history/clear", response_model=PrintQueueHistoryClearResponse)
async def clear_queue_history(
    printer_id: int | None = Query(None, description="Filter by printer (-1 for unassigned)"),
    status: str | None = Query(None, description="One of completed, failed, skipped, cancelled"),
    location: str | None = Query(None, description="Filter by location"),
    label: str | None = Query(None, description="Filter by part of the job's label (#3847)"),
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_DELETE_ALL,
            Permission.QUEUE_DELETE_OWN,
        )
    ),
    read_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Remove the history the Queue page shows under its current filters.

    The page used to send one DELETE per history row. Each row goes through
    the same rule as that DELETE: an order's last run for a plate is kept as
    cancelled rather than deleted (#2960). Rows are handled one at a time, in
    one transaction, so each check sees the rows removed before it.

    Reaches only rows the caller could both see and delete, as the page's
    one-by-one DELETEs did: someone who may delete every run but read only
    their own clears only their own.
    """
    user, can_modify_all = auth_result
    read_user, can_read_all = read_result
    # An API key's owner comes from the check that limits it: a key whose
    # owner may delete every run but read only their own gets no actor from
    # the delete check, and would otherwise clear everyone's history.
    user = user if user is not None else read_user
    conditions = _history_conditions(
        user, can_modify_all and can_read_all, printer_scope, printer_id, status, location, label
    )
    # The order the page listed them in when it deleted them one by one, which
    # decides which of an order's runs is the last one left to keep.
    items = (
        (
            await db.execute(
                select(PrintQueueItem).where(*conditions).order_by(PrintQueueItem.position, PrintQueueItem.id)
            )
        )
        .scalars()
        .all()
    )

    cleared = kept = 0
    item_ids = [item.id for item in items]
    deleted_batch_ids: list[int | None] = []
    for item in items:
        batch_id = item.batch_id
        if await _remove_queue_item(db, item):
            cleared += 1
            deleted_batch_ids.append(batch_id)
        else:
            kept += 1
        await db.flush()
    await db.commit()
    await _refresh_batches_after_delete(db, deleted_batch_ids)
    _notify_dispatch_cancelled(item_ids)

    logger.info("Cleared queue history: %s deleted, %s kept as cancelled for their order", cleared, kept)
    return {"cleared": cleared, "kept": kept}


async def _resolve_queue_variants(
    db: AsyncSession,
    specs: list[QueueVariantCreate],
    current_user: User | ApiKeyActor | None,
) -> list[tuple[QueueVariantCreate, LibraryFile, str]]:
    """Validate a cross-model candidate set and pair each file with its model (#671).

    Validated as a set, not file by file, because the failure modes are about the
    set: two candidates for the same printer give the resolver no basis to choose,
    and a set where nothing can ever run is a job that waits forever.

    At least one candidate must have an active printer — the rest may not, which
    is deliberate. Grouping the H2C slice before the H2C arrives is a reasonable
    thing to do, and refusing the whole queue action over it would be worse than
    letting that candidate simply never match.
    """
    file_ids = [s.library_file_id for s in specs]
    if len(set(file_ids)) != len(file_ids):
        raise HTTPException(400, "The same file cannot be listed twice as a variant")

    rows = (await db.execute(LibraryFile.active().where(LibraryFile.id.in_(file_ids)))).scalars().all()
    by_id = {f.id: f for f in rows}

    resolved: list[tuple[QueueVariantCreate, LibraryFile, str]] = []
    seen_models: dict[str, str] = {}
    any_active_printer = False

    for spec in specs:
        library_file = by_id.get(spec.library_file_id)
        # Same IDOR posture as the single-file path: a file the caller cannot read
        # is reported as missing rather than forbidden.
        if not library_file or (
            current_user
            and not current_user.has_permission(Permission.LIBRARY_READ_ALL.value)
            and (library_file.created_by_id is None or library_file.created_by_id != current_user.id)
        ):
            raise HTTPException(404, f"Library file not found: {spec.library_file_id}")

        from backend.app.utils.filename import InvalidFilenameError, validate_print_filename

        try:
            validate_print_filename(library_file.filename)
        except InvalidFilenameError as e:
            raise HTTPException(400, str(e)) from e

        ensure_sliced(library_file_disk_path(library_file), library_file.filename)

        model = resolve_variant_model(library_file, spec.target_model)
        if not model:
            raise HTTPException(
                400,
                f"{library_file.filename} does not say which printer it was sliced for — "
                "set its target model explicitly",
            )

        # Cross-model safety gate (#2578), per candidate. A set is only as safe as
        # its worst member, and model-based dispatch has no human in the loop.
        sliced_for = (library_file.file_metadata or {}).get("sliced_for_model")
        if not is_gcode_compatible(sliced_for, model):
            raise HTTPException(
                400,
                f"{library_file.filename} was sliced for {sliced_for} and cannot be dispatched to {model} printers",
            )

        # The printers' own spelling, matched without regard to case
        has_printer = await _active_printer_model(db, model)
        model = has_printer or model
        if model.lower() in seen_models:
            raise HTTPException(
                400,
                f"{library_file.filename} and {seen_models[model.lower()]} are both for {model} — "
                "variants must target different printers",
            )
        seen_models[model.lower()] = library_file.filename
        any_active_printer = any_active_printer or has_printer is not None

        resolved.append((spec, library_file, model))

    if not any_active_printer:
        raise HTTPException(400, f"No active printers for any of: {', '.join(seen_models)}")

    return resolved


def _variant_values(
    spec: QueueVariantCreate,
    library_file: LibraryFile,
    model: str,
    position: int,
) -> dict:
    """Column values for one candidate, extracted from its own 3MF.

    Each candidate is a different slice, so its filament requirements and print
    time come from its own file rather than being inherited from the item.

    Returns values rather than a row so a quantity>1 batch can build one row per
    copy without re-opening the 3MF for each.
    """
    lib_path = Path(library_file.file_path)
    file_path = lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path

    required_types = None
    filament_overrides_json = None
    print_time = (library_file.file_metadata or {}).get("print_time_seconds")

    if file_path.exists():
        types = _extract_filament_types_from_3mf(file_path, spec.plate_id)
        if types:
            required_types = json.dumps(types)
        if spec.plate_id:
            plate_time = _extract_print_time_from_3mf(file_path, spec.plate_id)
            if plate_time is not None:
                print_time = plate_time
        if spec.filament_overrides:
            plate_overrides = overrides_for_plate(spec.filament_overrides, file_path, spec.plate_id)
            if plate_overrides:
                filament_overrides_json = json.dumps(plate_overrides)
                override_types = sorted({o["type"] for o in plate_overrides if "type" in o})
                if override_types:
                    existing = set(json.loads(required_types)) if required_types else set()
                    required_types = json.dumps(sorted(existing | set(override_types)))

    # Whether this printer's slice clears its own plate (#3576): an explicit
    # per-candidate value wins, else the candidate file's flag. A push-off that
    # one model has and another lacks makes it differ between alternatives.
    clears_plate = spec.clears_plate if spec.clears_plate is not None else bool(library_file.clears_plate)

    return {
        "position": position,
        "clears_plate": clears_plate,
        "library_file_id": library_file.id,
        "target_model": model,
        "plate_id": spec.plate_id,
        "ams_mapping": json.dumps(spec.ams_mapping) if spec.ams_mapping else None,
        "nozzle_mapping": json.dumps(spec.nozzle_mapping) if spec.nozzle_mapping else None,
        "nozzle_rack_choice": json.dumps(spec.nozzle_rack_choice) if spec.nozzle_rack_choice else None,
        "filament_overrides": filament_overrides_json,
        "required_filament_types": required_types,
        "required_plate_type": _plate_type_from_3mf(file_path, spec.plate_id),
        "print_time_seconds": print_time,
    }


@router.post("/", response_model=PrintQueueItemResponse)
async def add_to_queue(
    data: PrintQueueItemCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    review_required: bool = QueueReviewRequired,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Add an item to the print queue."""
    # 0 is no file, as on the checks below; stored, it would point at nothing.
    data.archive_id = data.archive_id or None
    data.library_file_id = data.library_file_id or None
    # Normalize target_model (e.g., "Bambu Lab X1E" / "C13" -> "X1E").
    # normalize_model_name resolves internal codes first: the previous
    # `normalize_printer_model(x) or normalize_printer_model_id(x)` chain never
    # reached the code map, because the first call returns unknown input
    # unchanged — so a "C13" target stayed "C13", matched no printer row and
    # left the item waiting forever. Identical result for every other spelling.
    target_model_norm = normalize_model_name(data.target_model)

    # Cross-model alternatives (#671): several sliced files, whichever printer
    # frees up first. The whole candidate set is validated before anything is
    # written — a half-valid set would produce a job that can only reach some of
    # the printers the user asked for, with nothing to say which.
    variant_specs: list[tuple[QueueVariantCreate, LibraryFile, str]] = []
    if data.variants:
        if data.printer_id:
            raise HTTPException(
                400, "Cannot specify both printer_id and variants — pick a printer or offer alternatives"
            )
        if data.archive_id or data.library_file_id:
            raise HTTPException(
                400, "Cannot combine variants with archive_id or library_file_id — the variants are the files"
            )
        variant_specs = await _resolve_queue_variants(db, data.variants, actor)
        # Mirror the first candidate onto the item so the queue listing, the SJF
        # grouping and the "Any H2S" label have something before a printer is
        # picked. Resolution overwrites it with whichever candidate actually runs.
        target_model_norm = variant_specs[0][2]

    # Validate that either archive_id or library_file_id is provided.
    # A cross-model item deliberately holds neither: its files live on the
    # variant rows. Pointing library_file_id at one of them would be worse than
    # useless — that FK is ON DELETE CASCADE, so deleting a single alternative
    # would take the whole queue item with it.
    if not data.archive_id and not data.library_file_id and not data.variants:
        raise HTTPException(400, "Either archive_id or library_file_id must be provided")

    # Cannot specify both printer_id and target_model
    if data.printer_id and target_model_norm:
        raise HTTPException(400, "Cannot specify both printer_id and target_model")
    if target_model_norm:
        # The key itself, not its actor: the scheduler holds an any-printer job
        # to its creator's printers, and a key may be limited to fewer of them.
        ensure_model_target_allowed(current_user, printer_scope)

    # Validate printer exists (if assigned)
    target_printer: Printer | None = None
    if data.printer_id is not None:
        printer_scope.ensure(data.printer_id)
        result = await db.execute(select(Printer).where(Printer.id == data.printer_id))
        target_printer = result.scalar_one_or_none()
        if not target_printer:
            raise HTTPException(400, "Printer not found")

    # Validate target_model has active printers. Skipped for cross-model items:
    # target_model there is just the first candidate, and _resolve_queue_variants
    # has already required that *some* candidate has a printer.
    if target_model_norm and not data.variants:
        active_model = await _active_printer_model(db, target_model_norm)
        if active_model is None:
            raise HTTPException(400, f"No active printers for model: {target_model_norm}")
        target_model_norm = active_model

    # Validate archive exists (if provided) and get it for filament extraction
    archive = None
    if data.archive_id:
        result = await db.execute(select(PrintArchive).where(PrintArchive.id == data.archive_id))
        archive = result.scalar_one_or_none()
        # Missing answers like hidden (404 from the gate below).
        if not archive:
            raise HTTPException(404, "Archive not found")
        await _assert_can_queue_archive(archive, actor, printer_scope)

    # Validate library file exists (if provided) and get it for filament extraction
    library_file = None
    if data.library_file_id:
        result = await db.execute(LibraryFile.active().where(LibraryFile.id == data.library_file_id))
        library_file = result.scalar_one_or_none()
        # Missing answers like hidden (404 from the gate below).
        if not library_file:
            raise HTTPException(404, "Library file not found")
        _assert_can_queue_library_file(library_file, actor)
        # Bambu SD card is FAT32/exFAT — illegal filename chars would 553 at
        # FTP upload time (#1540). Reject at queue time so the user gets the
        # actionable error before waiting in queue.
        from backend.app.utils.filename import InvalidFilenameError, validate_print_filename

        try:
            validate_print_filename(library_file.filename)
        except InvalidFilenameError as e:
            raise HTTPException(400, str(e)) from e

    # Switching plate clearing on takes printers:clear_plate (#3576). A value
    # the job would inherit anyway (its file's, its archive's) does not: the
    # print dialog sends each alternative's own flag back as it is.
    if variant_specs:
        switches_clears_plate_on = any(
            (data.clears_plate if data.clears_plate is not None else spec.clears_plate)
            and not variant_file.clears_plate
            for spec, variant_file, _model in variant_specs
        )
    elif library_file:
        switches_clears_plate_on = bool(data.clears_plate) and not library_file.clears_plate
    else:
        switches_clears_plate_on = bool(data.clears_plate) and not (archive is not None and archive.clears_plate)
    if switches_clears_plate_on:
        require_clear_plate_permission(actor)

    # Removing the library file once it prints (#3880) deletes it, so it takes the library's
    # delete permission for every file the job may consume: the job's own file, or each
    # alternative, since the one that prints becomes the job's file. External files are
    # never removed by the scheduler, and a job with an archive prints from the archive and
    # leaves the library file alone, so neither counts.
    if data.cleanup_library_after_dispatch:
        if variant_specs:
            consumed = [spec_file for _spec, spec_file, _model in variant_specs]
        else:
            consumed = [] if archive is not None else [library_file]
        require_library_cleanup_permission(
            actor, [f.created_by_id for f in consumed if f is not None and not f.is_external]
        )

    # Cross-model safety gate (#2578): a G-code 3MF sliced for one model must
    # not be queued for dispatch to an incompatible model, whether the job
    # waits for any printer of a model or names one printer (#3843): the
    # printer runs whatever it is sent.
    gate_model = target_model_norm or (target_printer.model if target_printer else None)
    if gate_model:
        sliced_for = None
        if archive:
            sliced_for = archive.sliced_for_model
        elif library_file and library_file.file_metadata:
            sliced_for = library_file.file_metadata.get("sliced_for_model")
        if mismatch := gcode_mismatch_message(sliced_for, gate_model):
            raise HTTPException(400, mismatch)

    # More models the job may also run on (#2590). Not with alternatives: each
    # of those names its own model already.
    extra_target_models_json = None
    if data.extra_target_models:
        if data.variants:
            raise HTTPException(400, "Cannot combine more models with variants — each variant names its model")
        sliced_for_extra = (
            archive.sliced_for_model
            if archive
            else (library_file.file_metadata or {}).get("sliced_for_model")
            if library_file
            else None
        )
        extra_target_models_json = await _extra_models_json(
            db, data.extra_target_models, target_model_norm, sliced_for_extra
        )

    # Extract filament types for model-based assignment (used by scheduler for validation)
    required_filament_types = None
    file_path = None
    # Get file path from archive or library file
    if archive:
        file_path = settings.base_dir / archive.file_path
    elif library_file:
        file_path = library_file_disk_path(library_file)
    if library_file is not None:
        ensure_sliced(file_path, library_file.filename)
    elif archive is not None:
        ensure_sliced(file_path, archive.filename)
    plate_id = data.plate_id or printed_plate_of_multi_plate_file(file_path)

    # Filament permissions (#3522): refuse now, naming the filament, rather than
    # queue a job the scheduler would only hold. Read before any lock or write,
    # and for each file of a cross-model job, with the overrides that job keeps
    # applied as the scheduler applies them (`judged_requirements`), so both
    # answer alike. The scheduler checks again at dispatch, which also covers
    # every other way a job is created; a file that is missing or unreadable
    # here is left to it too.
    filament_scope = await resolve_user_id_filament_scope(db, actor.id if actor else None)
    if not filament_scope.is_unrestricted:
        from backend.app.services.filament_requirements import extract_filament_requirements

        kept_overrides = data.filament_overrides if target_model_norm or data.printer_id is not None else None
        sources = [(file_path, plate_id, kept_overrides)] if file_path is not None else []
        sources += [
            (library_file_disk_path(variant_file), spec.plate_id, spec.filament_overrides)
            for spec, variant_file, _ in variant_specs
        ]
        for source_path, source_plate, overrides in sources:
            if source_path.exists():
                requirements = await asyncio.to_thread(extract_filament_requirements, source_path, source_plate)
                ensure_requirements_allowed(filament_scope, judged_requirements(requirements, overrides))

    if target_model_norm:
        if file_path and file_path.exists():
            filament_types = _extract_filament_types_from_3mf(file_path, plate_id)
            if filament_types:
                required_filament_types = json.dumps(filament_types)
                logger.info("Extracted filament types for model-based queue: %s", filament_types)

    # If filament overrides are provided, update required_filament_types to match override types.
    # A specific-printer job keeps its overrides too (#3133): an override chosen for
    # "Any P2S" survives the switch to one P2S in the print dialog, and when the
    # dialog could not resolve every tray the scheduler recomputes the mapping at
    # dispatch — against the 3MF's filament, unless the row still says otherwise.
    # The type list below stays model-only; it gates which printer of a model is
    # eligible, which a printer-targeted job has already settled.
    filament_overrides_json = None
    if data.filament_overrides and (target_model_norm or data.printer_id is not None):
        plate_overrides = overrides_for_plate(data.filament_overrides, file_path, data.plate_id)
        if plate_overrides:
            filament_overrides_json = json.dumps(plate_overrides)
            # Update required_filament_types from overrides so scheduler validates against overridden types
            override_types = sorted({o["type"] for o in plate_overrides if "type" in o})
            if override_types and target_model_norm:
                # Merge with existing types (overrides may only cover some slots)
                existing_types = set(json.loads(required_filament_types)) if required_filament_types else set()
                # Replace types for overridden slots, keep others
                all_types = existing_types | set(override_types)
                required_filament_types = json.dumps(sorted(all_types))

    # Build plate constraint (#1306). Derived from the file unless the caller
    # set it; a cross-model item's plates live on its variants instead, since
    # each candidate is a separate slice.
    plate_type_given = (
        "required_plate_type" in data.model_fields_set and data.required_plate_type != PLATE_TYPE_FROM_FILE
    )
    if plate_type_given:
        required_plate_type = _requested_plate_type(data.required_plate_type)
    elif variant_specs:
        required_plate_type = PLATE_TYPE_ANY
    else:
        required_plate_type = _plate_type_from_3mf(file_path, data.plate_id)
    if variant_specs and required_plate_type != PLATE_TYPE_ANY:
        raise HTTPException(400, "One plate type cannot be set for a job with printer alternatives")
    if variant_specs and data.required_plate_pattern:
        # Each alternative is its own slice and may be for a different plate
        # type, so one pattern cannot be valid for all of them.
        raise HTTPException(400, "A plate pattern cannot be combined with printer alternatives")
    required_plate_pattern = await _validate_plate_pattern(db, data.required_plate_pattern, required_plate_type)

    # Validate quantity
    quantity = max(1, data.quantity)

    # Validate batch_id if provided. Client passes batch_id when adding items
    # into a pre-created batch (multi-plate auto-batch or "Group as batch" flow).
    # 404 keeps the existing-id leak surface low.
    batch = None
    batch_id = None
    if data.batch_id is not None:
        result = await db.execute(select(PrintBatch).where(PrintBatch.id == data.batch_id))
        existing_batch = result.scalar_one_or_none()
        if not existing_batch:
            raise HTTPException(404, "Batch not found")
        await _ensure_batch_in_scope(db, existing_batch.id, printer_scope)
        # A grouping whose jobs all failed takes new ones, and is open again.
        if existing_batch.status not in ("active", "failed"):
            raise HTTPException(400, "Cannot add items to a non-active batch")
        if existing_batch.status == "failed":
            existing_batch.status = "active"
        if (
            actor is not None
            and existing_batch.created_by_id is not None
            and existing_batch.created_by_id != actor.id
            and not actor.has_permission(Permission.QUEUE_UPDATE_ALL.value)
        ):
            raise HTTPException(404, "Batch not found")
        batch = existing_batch
        batch_id = existing_batch.id

    # Create batch if quantity > 1 and no batch_id provided
    if batch_id is None and quantity > 1:
        # Derive batch name from source file
        batch_name_base = "Batch"
        if archive:
            batch_name_base = archive.print_name or archive.filename or "Batch"
        elif library_file:
            if library_file.file_metadata:
                batch_name_base = library_file.file_metadata.get("print_name") or library_file.filename
            else:
                batch_name_base = library_file.filename
        elif variant_specs:
            # A cross-model job carries neither archive_id nor library_file_id --
            # the candidates are the files (#671) -- so both branches above miss
            # and every such batch was named "Batch". Unreachable until the print
            # dialog could ask for more than one copy of one (#3101). Name it
            # after the first candidate, which is what the dialog names the job
            # after and what the resolver prefers when both printers are free.
            first_file = variant_specs[0][1]
            batch_name_base = (first_file.file_metadata or {}).get("print_name") or first_file.filename or "Batch"
        batch_name_base = batch_name_base.replace(".gcode.3mf", "").replace(".3mf", "")

        batch = PrintBatch(
            name=f"{batch_name_base} ×{quantity}",
            archive_id=data.archive_id,
            library_file_id=data.library_file_id,
            quantity=quantity,
            status="active",
            created_by_id=actor.id if actor else None,
        )
        db.add(batch)
        await db.flush()  # Get batch.id before creating items
        batch_id = batch.id

    # Positions are one sequence across every pending item (#3200), so a new
    # item lands relative to the whole list, not to its printer's share of it.
    queue_scope = (PrintQueueItem.status == "pending",)
    await lock_queue_positions(db)

    insert_position = max(1, data.insert_position or 1)
    if data.insert_at_top or data.insert_position is not None:
        max_pos = await max_queue_position(db)
        insert_position = min(insert_position, max_pos + 1)
        await db.execute(
            update(PrintQueueItem)
            .where(*queue_scope)
            .where(PrintQueueItem.position >= insert_position)
            .values(position=PrintQueueItem.position + quantity)
        )
        start_position = insert_position
    else:
        start_position = await max_queue_position(db) + 1

    # Resolve print_time_seconds for SJF scheduling (cache on item at creation)
    cached_print_time = _cached_print_time(archive, library_file, data.plate_id)

    # Validate project exists before insert so a bogus ID yields 404, not an FK-constraint 500
    if data.project_id is not None:
        project_result = await db.execute(select(Project).where(Project.id == data.project_id))
        if not project_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Project not found")

    ams_mapping_json = json.dumps(data.ams_mapping) if data.ams_mapping else None
    # Same Text-as-JSON convention for the rack-position pick (#1784).
    nozzle_rack_choice_json = json.dumps(data.nozzle_rack_choice) if data.nozzle_rack_choice else None
    # Reprint fallback: the caller didn't specify an explicit ams_mapping (no
    # per-slot filament-mapping edit was made), but the archive carries the
    # slicer's own live-resolved AMS-slot pick from the original print (see
    # `extra_data.slicer_ams_mapping`, written by the VP-queue path via
    # `_extract_slicer_ams_mapping_json`). Reuse it so the reprint dispatches
    # to the exact same physical spool instead of the scheduler re-deriving a
    # (possibly ambiguous) mapping from just the file's static type/color.
    #
    # Global tray IDs only mean something relative to the specific printer
    # they were resolved against, so this only fires when the reprint targets
    # that exact printer (`extra_data.slicer_ams_mapping.printer_id`) — never
    # for a model-based dispatch (data.printer_id is None) or a reprint aimed
    # at a different printer, where the same tray number can hold a
    # completely different spool (#2700 review).
    #
    # It also stands down when the request carries force-color-match overrides:
    # those are the caller asking the scheduler to match strictly against the
    # printer's live trays, and they are only ever applied inside
    # `_compute_ams_mapping_for_printer` — the function a stored mapping makes
    # the scheduler skip. Same precedence as the VP-side toggle pair (#2700
    # review).
    #
    # Note this is otherwise unconditional — it applies regardless of whether
    # the physical spool in that slot has changed since the original print.
    # #1308 covers re-verifying a stored mapping against live AMS state at
    # dispatch time; that check is a separate PR and, once merged, will also
    # catch a stale slot inherited through this fallback.
    wants_live_color_match = any(
        isinstance(o, dict) and o.get("force_color_match") for o in (data.filament_overrides or [])
    )
    if ams_mapping_json is None and not wants_live_color_match:
        ams_mapping_json = saved_slicer_ams_mapping(archive, data.printer_id)

    # Whether the job clears its own plate (#3576): an explicit value wins, else
    # the library file's flag, else (cross-model) all the alternatives', else
    # the archive's — so a reprint inherits what the original print had.
    clears_plate = data.clears_plate
    if clears_plate is None:
        if library_file:
            clears_plate = bool(library_file.clears_plate)
        elif variant_specs:
            # Display only: each alternative carries its own value, and the one
            # that wins the printer decides at dispatch (_resolve_variant).
            clears_plate = all(
                spec.clears_plate if spec.clears_plate is not None else bool(variant_file.clears_plate)
                for spec, variant_file, _model in variant_specs
            )
        elif archive:
            clears_plate = bool(archive.clears_plate)
        else:
            clears_plate = False

    # Security boundary: the browser's estimated_cost is only a display hint.
    # Budget enforcement and the persisted reservation value must be derived
    # from the server-owned archive/library metadata and spool assignments.
    # Priced with the mapping the item is stored with, the slicer's saved one
    # included (#3580): that is the one its print is charged at. Not priced
    # with billing off, when nothing reads it.
    spoolman_once = SpoolmanOnce()
    if not await is_billing_enabled(db):
        trusted_estimated_cost = None
    elif variant_specs:
        variant_costs = [
            await estimate_queue_source_cost(
                db,
                library_file=variant_file,
                plate_id=spec.plate_id,
                ams_mapping=spec.ams_mapping,
                printer_id=data.printer_id,
                spoolman_once=spoolman_once,
            )
            for spec, variant_file, _model in variant_specs
        ]
        trusted_estimated_cost = (
            max(cost for cost in variant_costs if cost is not None)
            if variant_costs and all(cost is not None for cost in variant_costs)
            else None
        )
    else:
        trusted_estimated_cost = await estimate_queue_source_cost(
            db,
            archive=archive,
            library_file=library_file,
            plate_id=plate_id,
            ams_mapping=ams_mapping_json,
            printer_id=data.printer_id,
            spoolman_once=spoolman_once,
        )

    await validate_print_budget(
        db,
        cost_center_id=data.cost_center_id,
        estimated_cost=trusted_estimated_cost,
        current_user=actor,
        quantity=quantity,
    )

    # An option the request leaves out takes the Settings > Print Queue
    # default (#4086); one it sends, an explicit off included, is kept.
    from backend.app.services.print_defaults import default_print_options

    defaults = await default_print_options(db)
    options = {
        key: value if (value := getattr(data, key)) is not None else defaults[key]
        for key in ("bed_levelling", "flow_cali", "vibration_cali", "layer_inspect", "timelapse", "nozzle_offset_cali")
    }

    items = []
    for i in range(quantity):
        item = PrintQueueItem(
            printer_id=data.printer_id,
            target_model=target_model_norm,
            extra_target_models=extra_target_models_json,
            target_location=data.target_location,
            required_filament_types=required_filament_types,
            filament_overrides=filament_overrides_json,
            required_plate_type=required_plate_type,
            required_plate_pattern=required_plate_pattern,
            archive_id=data.archive_id,
            library_file_id=data.library_file_id,
            cost_center_id=data.cost_center_id,
            estimated_cost=trusted_estimated_cost,
            scheduled_time=data.scheduled_time,
            require_previous_success=data.require_previous_success,
            auto_off_after=data.auto_off_after,
            # Without queue:start_unreviewed the job waits for someone to
            # start it, whatever the request asked for (#1620)
            manual_start=data.manual_start or review_required,
            skip_filament_check=data.skip_filament_check,
            ams_mapping=ams_mapping_json,
            nozzle_rack_choice=nozzle_rack_choice_json,
            plate_id=plate_id,
            bed_levelling=options["bed_levelling"],
            flow_cali=options["flow_cali"],
            vibration_cali=options["vibration_cali"],
            layer_inspect=options["layer_inspect"],
            timelapse=options["timelapse"],
            use_ams=data.use_ams,
            nozzle_offset_cali=options["nozzle_offset_cali"],
            confirm_outcome=data.confirm_outcome,
            clears_plate=clears_plate,
            preheat_override=data.preheat_override,
            label=data.label,
            preheat_chamber_target_override=data.preheat_chamber_target_override,
            gcode_injection=data.gcode_injection,
            cleanup_library_after_dispatch=data.cleanup_library_after_dispatch,
            project_id=data.project_id,
            position=start_position + i,
            status="pending",
            created_by_id=actor.id if actor else None,
            batch_id=batch_id,
            print_time_seconds=cached_print_time,
        )
        db.add(item)
        items.append(item)

    if variant_specs:
        variant_values = [
            _variant_values(spec, library_file, model, position)
            for position, (spec, library_file, model) in enumerate(variant_specs)
        ]
        if data.clears_plate is not None:
            # An explicit job-level value applies to every alternative (#3576).
            for values in variant_values:
                values["clears_plate"] = data.clears_plate
        if plate_type_given:
            # Asked to ignore plates: the alternatives hold the constraint (#1306).
            for values in variant_values:
                values["required_plate_type"] = PLATE_TYPE_ANY
        # The row starts with the shortest candidate's estimate. Shortest Job
        # First does not read it while no printer has taken a candidate (it
        # works the shortest out from the candidates, see _sjf_print_time in
        # the scheduler); the candidate a printer takes writes its own.
        estimates = [v["print_time_seconds"] for v in variant_values if v["print_time_seconds"]]
        for item in items:
            # Each copy in a quantity>1 batch gets its own candidate rows —
            # attempt counts are per-item, and two copies must be free to land on
            # different printers.
            item.variants.extend(PrintQueueVariant(**values) for values in variant_values)
            item.print_time_seconds = min(estimates) if estimates else None

    await db.commit()

    # Refresh the first item for the response
    item = items[0]
    await db.refresh(item)
    await db.refresh(item, ["archive", "printer", "library_file", "created_by", "batch", "cost_center"])

    source_name = f"archive {data.archive_id}" if data.archive_id else f"library file {data.library_file_id}"
    target_desc = data.printer_id or (f"model {target_model_norm}" if target_model_norm else "unassigned")
    qty_desc = f" (×{quantity})" if quantity > 1 else ""
    logger.info("Added %s to queue for %s%s", source_name, target_desc, qty_desc)

    await announce_queue_jobs_added(db, [i.id for i in items])

    return _enrich_response(item)


def _releases_model_job(item: PrintQueueItem, update_data: dict) -> bool:
    """Whether an edit lets the scheduler dispatch ``item`` as an "any printer
    of a model" job: it starts a waiting one, or takes the printer off one that
    keeps its model. The scheduler then picks from its creator's printers,
    which a limited key may not reach (see ``ensure_model_target_allowed``).
    """
    if update_data.get("printer_id", item.printer_id) is not None:
        return False
    if not update_data.get("target_model", item.target_model):
        return False
    starts = bool(item.manual_start) and "manual_start" in update_data and not update_data["manual_start"]
    return starts or item.printer_id is not None


@router.patch("/bulk", response_model=PrintQueueBulkUpdateResponse)
async def bulk_update_queue_items(
    data: PrintQueueBulkUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_UPDATE_ALL,
            Permission.QUEUE_UPDATE_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Bulk update multiple queue items with the same values.

    Only pending items can be updated. Non-pending items are skipped.
    Items not owned by the user are also skipped (unless user has *_all permission).
    """
    user, can_modify_all = auth_result

    if not data.item_ids:
        raise HTTPException(400, "No item IDs provided")

    # Get fields to update (exclude item_ids and unset fields)
    update_data = data.model_dump(exclude={"item_ids"}, exclude_unset=True)
    if not update_data:
        raise HTTPException(400, "No fields to update")

    # Validate printer_id if being changed
    bulk_printer: Printer | None = None
    if "printer_id" in update_data and update_data["printer_id"] is not None:
        printer_scope.ensure(update_data["printer_id"])
        result = await db.execute(select(Printer).where(Printer.id == update_data["printer_id"]))
        bulk_printer = result.scalar_one_or_none()
        if not bulk_printer:
            raise HTTPException(400, "Printer not found")

    # Build plate (#1306). A pattern comes with the type it is set up under, and
    # goes only to the jobs whose file was sliced for that type.
    sets_plate = "required_plate_type" in update_data or "required_plate_pattern" in update_data
    bulk_plate_type = update_data.pop("required_plate_type", None)
    bulk_plate_pattern = update_data.pop("required_plate_pattern", None)
    if sets_plate:
        if bulk_plate_type != PLATE_TYPE_FROM_FILE:
            bulk_plate_type = _requested_plate_type(bulk_plate_type)
        bulk_plate_pattern = await _validate_plate_pattern(
            db, bulk_plate_pattern, None if bulk_plate_type == PLATE_TYPE_FROM_FILE else bulk_plate_type
        )

    # Fetch all items, minus any bound to a printer the caller can't see (#1727)
    result = await db.execute(
        select(PrintQueueItem)
        .where(PrintQueueItem.id.in_(data.item_ids))
        .options(selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file))
    )
    items = [item for item in result.scalars().all() if printer_scope.allows(item.printer_id)]

    # Switching plate clearing on takes printers:clear_plate (#3576). Checked
    # for the whole request before any row changes, on the rows it may change.
    if any(
        item.status == "pending"
        and item.dispatching_at is None
        and (can_modify_all or (user is not None and item.created_by_id == user.id))
        and _switches_clears_plate_on(item, update_data)
        for item in items
    ):
        require_clear_plate_permission(actor)

    updated_count = 0
    skipped_count = 0
    # Left where they are: sliced for a model the new printer can't run (#3843)
    mismatched_count = 0
    # Left where they are: the plate chosen does not fit their file (#1306)
    wrong_plate_count = 0
    validates_billing_fields = "cost_center_id" in update_data or "estimated_cost" in update_data
    spoolman_once = SpoolmanOnce()  # one spool list for every item priced below

    for item in items:
        # Skip non-pending rows and rows a dispatch worker has claimed (#2615) —
        # editing a claimed row mid-upload would split it from the in-flight
        # dispatch, so it's excluded from the bulk change (cancel to move it).
        if item.status != "pending" or item.dispatching_at is not None:
            skipped_count += 1
            continue

        # Ownership check
        if not can_modify_all and item.created_by_id != user.id:
            skipped_count += 1
            continue

        # Clearing "wait for manual start" starts the job, which needs the
        # same right as the start button (#1620)
        if (
            item.manual_start
            and "manual_start" in update_data
            and not update_data["manual_start"]
            and not may_start_queue_item(user, can_modify_all, item.created_by_id)
        ):
            skipped_count += 1
            continue
        if _releases_model_job(item, update_data):
            try:
                ensure_model_target_allowed(user, printer_scope)
            except HTTPException:
                skipped_count += 1
                continue

        item_update_data = update_data.copy()
        rebinds = "printer_id" in item_update_data and item_update_data["printer_id"] != item.printer_id
        # A job with printer alternatives picks its own printer (#671), as the
        # single edit refuses to override.
        if rebinds and item.variants:
            skipped_count += 1
            continue
        # Cross-model safety gate (#2578, #3843), as the single edit applies it.
        if (
            rebinds
            and bulk_printer is not None
            and gcode_mismatch_message(await _queue_item_sliced_for(db, item), bulk_printer.model)
        ):
            mismatched_count += 1
            continue
        variant_plate_types: dict[int, str | None] = {}
        if sets_plate:
            if item.variants:
                if bulk_plate_type not in (PLATE_TYPE_ANY, PLATE_TYPE_FROM_FILE):
                    wrong_plate_count += 1
                    continue
                variant_plate_types = _variant_plate_types(item, bulk_plate_type)
                item_update_data["required_plate_type"] = PLATE_TYPE_ANY
            elif bulk_plate_type == PLATE_TYPE_ANY:
                item_update_data["required_plate_type"] = PLATE_TYPE_ANY
            else:
                file_type = _plate_type_from_3mf(await _resolve_source_path(db, item), item.plate_id)
                if bulk_plate_type not in (PLATE_TYPE_FROM_FILE, file_type):
                    wrong_plate_count += 1
                    continue
                item_update_data["required_plate_type"] = file_type
            item_update_data["required_plate_pattern"] = bulk_plate_pattern
        if validates_billing_fields:
            # Priced as it is stored below: on another printer without the
            # mapping resolved against the one it leaves, as the single edit
            # prices it. Its tray numbers name other spools there (#3580).
            trusted_estimated_cost = await _trusted_item_estimated_cost(
                db,
                item,
                printer_id=item_update_data.get("printer_id", item.printer_id),
                plate_id=item.plate_id,
                ams_mapping=PRINTER_RESOLVED_DEFAULTS["ams_mapping"] if rebinds else item.ams_mapping,
                spoolman_once=spoolman_once,
            )
            item_update_data["estimated_cost"] = trusted_estimated_cost
            await validate_print_budget(
                db,
                cost_center_id=item_update_data.get("cost_center_id", item.cost_center_id),
                estimated_cost=trusted_estimated_cost,
                current_user=actor,
                exclude_queue_item_id=item.id,
                check_access=_moves_cost_center(item, item_update_data),  # as the single edit (#4026)
            )
            if _moves_cost_center(item, item_update_data):
                await _ensure_creator_may_bill(
                    db,
                    item,
                    cost_center_id=item_update_data["cost_center_id"],
                    estimated_cost=trusted_estimated_cost,
                )

        # Re-check right before changing it, as the single edit does (#2615):
        # the validations above are awaited, and a scheduler worker may have
        # claimed the row (or it stopped being pending) meanwhile. Nothing on
        # this row has been changed yet, so skipping it leaves it as it is.
        current = (
            await db.execute(
                select(PrintQueueItem.status, PrintQueueItem.dispatching_at).where(PrintQueueItem.id == item.id)
            )
        ).one_or_none()
        if current is None or current.status != "pending" or current.dispatching_at is not None:
            skipped_count += 1
            continue

        if rebinds:
            # Now bound to this printer: not to a model, and nothing worked
            # out for the old printer carries over.
            item.target_model = None
            item.target_location = None
            drop_printer_resolved(item)
        _apply_clears_plate_update(item, item_update_data)
        _apply_variant_plate_types(item, variant_plate_types)
        for field, value in item_update_data.items():
            setattr(item, field, value)
        updated_count += 1

    await db.commit()

    logger.info(
        "Bulk updated %s queue items, skipped %s, %s sliced for another model, %s for another build plate",
        updated_count,
        skipped_count,
        mismatched_count,
        wrong_plate_count,
    )
    return PrintQueueBulkUpdateResponse(
        updated_count=updated_count,
        skipped_count=skipped_count + mismatched_count + wrong_plate_count,
        message=f"Updated {updated_count} items"
        + (f", skipped {skipped_count} non-pending/not-owned" if skipped_count else "")
        + (
            f", skipped {mismatched_count} sliced for a model {bulk_printer.model} can't run"
            if mismatched_count and bulk_printer
            else ""
        )
        + (f", skipped {wrong_plate_count} sliced for another build plate" if wrong_plate_count else ""),
    )


# --- Batch endpoints ---


def _validate_plate_targets(
    plates: list[PrintBatchPlateTarget] | None,
) -> list[PrintBatchPlateTarget] | None:
    """Reject duplicate plates and orders that ask for nothing at all.

    A duplicate would violate the (batch_id, plate_id) unique constraint at
    flush time — and on SQLite/PostgreSQL a NULL plate_id slips past that
    constraint entirely, so the check has to happen here to catch two
    "whole file" rows in one order.
    """
    if plates is None:
        return None
    if not plates:
        raise HTTPException(400, "plates must contain at least one plate")

    seen: set[int | None] = set()
    for target in plates:
        if target.plate_id in seen:
            label = target.plate_id if target.plate_id is not None else "whole file"
            raise HTTPException(400, f"Duplicate plate in order: {label}")
        seen.add(target.plate_id)

    if all(target.quantity_target == 0 for target in plates):
        raise HTTPException(400, "Order must request at least one print")
    return plates


async def _validate_batch_project(
    db: AsyncSession, project_id: int | None, current_user: User | ApiKeyActor | None
) -> None:
    """404 on a bogus project id rather than letting the FK blow up as a 500."""
    if project_id is None:
        return
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(404, "Project not found")


async def _load_batch_for_write(
    db: AsyncSession, batch_id: int, current_user: User | ApiKeyActor | None, permission: Permission
) -> PrintBatch:
    """Fetch a batch the caller is allowed to modify, or 404.

    404 rather than 403 on the ownership miss, matching the rest of this
    module: a 403 would confirm the id exists to someone enumerating.
    """
    result = await db.execute(
        select(PrintBatch).options(selectinload(PrintBatch.plates)).where(PrintBatch.id == batch_id)
    )
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(404, "Batch not found")
    if (
        current_user is not None
        and batch.created_by_id is not None
        and batch.created_by_id != current_user.id
        and not current_user.has_permission(permission.value)
    ):
        raise HTTPException(404, "Batch not found")
    return batch


# Deliberately without the existing batch's id: the caller may not be allowed
# to read it. They can look it up by the pair, which applies the usual
# ownership rules.
_EXTERNAL_REF_TAKEN = "A batch for this external_source and external_ref already exists"


async def _ensure_batch_in_scope(db: AsyncSession, batch_id: int, printer_scope: PrinterScope) -> None:
    """404 a batch holding jobs on printers the caller can't see (#1727).

    Cancelling or ungrouping acts on every member, so doing it to only the
    visible ones would leave a batch that reads cancelled with jobs still
    pending, and refusing outright is the honest answer.
    """
    if printer_scope.is_unrestricted:
        return
    result = await db.execute(select(PrintQueueItem.printer_id).where(PrintQueueItem.batch_id == batch_id))
    if not all(printer_scope.allows(pid) for (pid,) in result.all()):
        raise HTTPException(404, "Batch not found")


# Jobs a copy can be made of: queued, printing now, or in History (a re-queue,
# #4018), which comes back with the settings it was queued with.
_HISTORY_STATUSES = ("completed", "failed", "cancelled", "skipped")
_DUPLICABLE_STATUSES = ("pending", "printing", *_HISTORY_STATUSES)


async def _runs_owed(db: AsyncSession, sources: list[PrintQueueItem]) -> dict[tuple[int | None, int | None], int]:
    """Runs each order plate still owes, for the History jobs among *sources*.

    A re-queued run of an active order takes one of these (#4018): a failed,
    cancelled or skipped run is not counted as dispatched, so its plate owes
    it again, and the copy is that run rather than an extra job.
    """
    batch_ids = {s.batch_id for s in sources if s.batch_id is not None and s.status in _HISTORY_STATUSES}
    owed: dict[tuple[int | None, int | None], int] = {}
    for batch_id in batch_ids:
        batch = await db.get(PrintBatch, batch_id)
        if batch is None or batch.status != "active":
            continue
        for plate in (await load_progress(db, batch)).plates:
            owed[(batch_id, plate.plate_id)] = plate.remaining
    return owed


@router.post("/duplicate", response_model=PrintQueueDuplicateResponse)
async def duplicate_queue_items(
    data: PrintQueueDuplicateRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    review_required: bool = QueueReviewRequired,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Queue another copy of each job in ``item_ids``, at the end of the queue (#3441).

    Each copy is cloned the way an order's remaining runs are
    (``add_queue_item_clone``): same file, plate, target, cross-model
    candidates, project, mappings and print options, but a new run. On an
    "any printer of a model" job the printer the scheduler picked, and what
    was worked out for it (tray mapping, "Print Anyway", nozzle choice), stay
    with the original. Not copied either: the scheduled time and a
    ``manual_start`` the scheduler set (``held_by_scheduler``). The copy is an
    extra job, not one of the order's runs, except for a History job (the
    Re-queue button, #4018) whose active order still owes its plate a run.

    Gated like ``POST /queue/``: the caller must be able to see the job and to
    queue its files, and the copy's target has to be in their printer scope.
    A job that fails any of that, or is a printer-card upload whose file goes when the original dispatches (#2819),
    gets no copy and counts as skipped.
    """
    from backend.app.services.print_scheduler import held_by_scheduler

    item_ids = list(dict.fromkeys(data.item_ids))
    result = await db.execute(
        select(PrintQueueItem).where(PrintQueueItem.id.in_(item_ids)).options(selectinload(PrintQueueItem.variants))
    )
    by_id = {item.id: item for item in result.scalars().all()}
    can_read_all = actor is None or actor.has_permission(Permission.QUEUE_READ_ALL.value)
    can_read_own = actor is None or actor.has_permission(Permission.QUEUE_READ_OWN.value)

    async def _may_copy(item: PrintQueueItem) -> bool:
        if not printer_scope.allows(item.printer_id):
            return False
        if not can_read_all and not (can_read_own and actor is not None and item.created_by_id == actor.id):
            return False
        if item.status not in _DUPLICABLE_STATUSES:
            return False
        if item.cleanup_library_after_dispatch and item.archive_id is None:
            return False
        try:
            if item.archive_id is not None:
                archive = await db.get(PrintArchive, item.archive_id)
                if archive is None:
                    return False
                await _assert_can_queue_archive(archive, actor, printer_scope)
            for library_file_id in [item.library_file_id, *(v.library_file_id for v in item.variants)]:
                if library_file_id is None:
                    continue
                library_file = (
                    await db.execute(LibraryFile.active().where(LibraryFile.id == library_file_id))
                ).scalar_one_or_none()
                if library_file is None:
                    return False
                _assert_can_queue_library_file(library_file, actor)
            # The copy keeps a user-chosen printer, and waits for any printer
            # of the model when the original's was the scheduler's pick.
            if item.printer_id is not None and not (item.target_model or item.variants):
                printer_scope.ensure(item.printer_id)
            else:
                ensure_model_target_allowed(current_user, printer_scope)
        except HTTPException:
            return False
        return True

    sources = [by_id[item_id] for item_id in item_ids if item_id in by_id]
    sources = [item for item in sources if await _may_copy(item)]

    created: list[PrintQueueItem] = []
    if sources:
        await lock_queue_positions(db)
        position = await next_queue_position(db)
        owed = await _runs_owed(db, sources)
        for source in sources:
            clone = await add_queue_item_clone(db, source, position=position, created_by_id=actor.id if actor else None)
            run = (source.batch_id, source.plate_id)
            if source.status in _HISTORY_STATUSES and owed.get(run, 0) > 0:
                owed[run] -= 1
            else:
                clone.batch_id = None
            if held_by_scheduler(source):
                clone.manual_start = False
            # The dispatcher's own jobs wait for review (#1620), as an order's
            # remaining runs do.
            if review_required:
                clone.manual_start = True
            created.append(clone)
            position += 1
        try:
            await _validate_copies_budget(db, created, actor)
        except HTTPException:
            await db.rollback()
            raise
        await db.commit()
        await announce_queue_jobs_added(db, [item.id for item in created])

    logger.info("Duplicated %d queue item(s), skipped %d", len(created), len(item_ids) - len(created))
    return PrintQueueDuplicateResponse(
        created_ids=[item.id for item in created], skipped_count=len(item_ids) - len(created)
    )


@router.post("/batches", response_model=PrintBatchResponse)
async def create_batch(
    data: PrintBatchCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Create a batch.

    Two modes:
    * ``item_ids`` provided: assign the listed pending queue items to a new
      batch ("Group as batch" UI action).
    * ``item_ids`` omitted/empty: create an empty batch so the client can
      pass the returned ``id`` on subsequent ``POST /queue/`` calls. Used by
      the multi-plate auto-batch flow in PrintModal.

    ``plates`` turns the batch into an order with per-plate targets (#342):
    progress is then measured against what was asked for rather than against
    what happened to be queued, so a failed run still counts as owed. Omitting
    it keeps the pre-#342 behaviour exactly.
    """
    if not data.name or not data.name.strip():
        raise HTTPException(400, "Batch name is required")

    plate_targets = _validate_plate_targets(data.plates)
    await _validate_batch_project(db, data.project_id, actor)
    # The file the batch prints: 0 is none, any other id passes the same source
    # checks as POST /queue/, and a missing one answers like a hidden one.
    data.archive_id = data.archive_id or None
    data.library_file_id = data.library_file_id or None
    if data.archive_id is not None:
        batch_archive = await db.get(PrintArchive, data.archive_id)
        if batch_archive is None:
            raise HTTPException(404, "Archive not found")
        await _assert_can_queue_archive(batch_archive, actor, printer_scope)
    if data.library_file_id is not None:
        batch_file = (
            await db.execute(LibraryFile.active().where(LibraryFile.id == data.library_file_id))
        ).scalar_one_or_none()
        if batch_file is None:
            raise HTTPException(404, "Library file not found")
        _assert_can_queue_library_file(batch_file, actor)
    if data.external_source is not None:
        existing = await db.execute(
            select(PrintBatch.id).where(
                PrintBatch.external_source == data.external_source,
                PrintBatch.external_ref == data.external_ref,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(409, _EXTERNAL_REF_TAKEN)

    batch = PrintBatch(
        name=data.name.strip()[:255],
        archive_id=data.archive_id,
        library_file_id=data.library_file_id,
        quantity=len(data.item_ids) if data.item_ids else 1,
        status="active",
        created_by_id=actor.id if actor else None,
        project_id=data.project_id,
        due_date=data.due_date,
        notes=data.notes,
        external_source=data.external_source,
        external_ref=data.external_ref,
    )
    db.add(batch)
    try:
        await db.flush()  # Need batch.id before assigning to items
    except IntegrityError:
        # Lost a race with a concurrent create for the same external record:
        # the unique index caught what the lookup above could not.
        await db.rollback()
        raise HTTPException(409, _EXTERNAL_REF_TAKEN) from None

    if plate_targets is not None:
        for target in plate_targets:
            db.add(
                PrintBatchPlate(
                    batch_id=batch.id,
                    plate_id=target.plate_id,
                    plate_name=target.plate_name,
                    quantity_target=target.quantity_target,
                    sort_order=target.sort_order,
                )
            )
        # The legacy `quantity` column is display-only; keep it meaningful for
        # anything still reading it by making it the order's total.
        batch.quantity = max(1, sum(t.quantity_target for t in plate_targets))

    assigned = 0
    if data.item_ids:
        result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_(data.item_ids)))
        items = result.scalars().all()
        for item in items:
            if item.status != "pending":
                continue
            if item.batch_id is not None:
                continue
            if not printer_scope.allows(item.printer_id):
                continue
            if (
                actor is not None
                and item.created_by_id != actor.id
                and not actor.has_permission(Permission.QUEUE_UPDATE_ALL.value)
            ):
                continue
            item.batch_id = batch.id
            assigned += 1
        batch.quantity = max(assigned, 1)

    await db.commit()
    await db.refresh(batch)

    logger.info("Created batch %s '%s' with %s assigned items", batch.id, batch.name, assigned)
    return await _build_batch_response(db, batch)


@router.patch("/batches/{batch_id}", response_model=PrintBatchResponse)
async def update_batch(
    batch_id: int,
    data: PrintBatchUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_UPDATE_OWN),
    actor: User | ApiKeyActor | None = RequestActor,
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Edit an order's header or its per-plate targets while it runs (#342).

    Production requirements change mid-run, so targets are editable. Lowering a
    target below what has already been dispatched is allowed and simply leaves
    ``remaining`` at zero — cancelling the surplus queue items is a separate,
    explicit action, because silently deleting queued work on a number change
    would be a nasty surprise.
    """
    await _ensure_batch_in_scope(db, batch_id, printer_scope)
    batch = await _load_batch_for_write(db, batch_id, actor, Permission.QUEUE_UPDATE_ALL)

    plate_targets = _validate_plate_targets(data.plates)
    if data.project_id is not None:
        await _validate_batch_project(db, data.project_id, actor)

    if data.name is not None:
        if not data.name.strip():
            raise HTTPException(400, "Batch name is required")
        batch.name = data.name.strip()[:255]
    if "project_id" in data.model_fields_set:
        batch.project_id = data.project_id
    if "due_date" in data.model_fields_set:
        batch.due_date = data.due_date
    if "notes" in data.model_fields_set:
        batch.notes = data.notes
    if data.status is not None:
        batch.status = data.status

    if plate_targets is not None:
        existing = {row.plate_id: row for row in batch.plates}
        for target in plate_targets:
            row = existing.pop(target.plate_id, None)
            if row is None:
                db.add(
                    PrintBatchPlate(
                        batch_id=batch.id,
                        plate_id=target.plate_id,
                        plate_name=target.plate_name,
                        quantity_target=target.quantity_target,
                        sort_order=target.sort_order,
                    )
                )
            else:
                row.quantity_target = target.quantity_target
                row.sort_order = target.sort_order
                if target.plate_name is not None:
                    row.plate_name = target.plate_name
        # Plates absent from the payload are dropped — the list is the order.
        for orphan in existing.values():
            await db.delete(orphan)
        batch.quantity = max(1, sum(t.quantity_target for t in plate_targets))

    await db.flush()
    await db.refresh(batch)
    # Raising a target on a finished order reopens it; lowering one on a
    # running order can complete it.
    await refresh_batch_status(db, batch)
    await db.commit()
    await db.refresh(batch)

    logger.info("Updated batch %s", batch.id)
    return await _build_batch_response(db, batch)


async def _validate_copies_budget(
    db: AsyncSession, copies: list[PrintQueueItem], actor: User | ApiKeyActor | None
) -> None:
    """An order's copies are billed to their template's cost centre: the
    dispatcher must be allowed to print with it, and its budget must hold
    every copy, as POST /queue/ checks for a quantity. Only with billing on;
    then a copy without a cost centre is refused as POST /queue/ refuses it."""
    by_center: dict[int | None, list[PrintQueueItem]] = {}
    for copy in copies:
        by_center.setdefault(copy.cost_center_id, []).append(copy)
    spoolman_once = SpoolmanOnce()  # one spool list for every copy
    for cost_center_id, center_copies in by_center.items():
        estimates = [
            await _trusted_item_estimated_cost(
                db,
                copy,
                printer_id=copy.printer_id,
                plate_id=copy.plate_id,
                ams_mapping=copy.ams_mapping,
                spoolman_once=spoolman_once,
            )
            for copy in center_copies
        ]
        await validate_print_budget(
            db,
            cost_center_id=cost_center_id,
            estimated_cost=None if any(e is None for e in estimates) else sum(e for e in estimates if e is not None),
            current_user=actor,
        )
        # Set after the check: a pending copy's estimate counts as held, and
        # the copies must not be counted against themselves.
        for copy, estimate in zip(center_copies, estimates, strict=True):
            copy.estimated_cost = estimate


@router.post("/batches/{batch_id}/dispatch", response_model=PrintBatchResponse)
async def dispatch_batch(
    batch_id: int,
    data: PrintBatchDispatchRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    review_required: bool = QueueReviewRequired,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Queue the runs this order still owes (#342).

    Each new item is cloned from the most recent item for the same plate in
    this batch, so it inherits the printer/model target, AMS mapping, filament
    overrides and print options the user already chose — and the validation
    those went through at creation time.
    """
    await _ensure_batch_in_scope(db, batch_id, printer_scope)
    batch = await _load_batch_for_write(db, batch_id, actor, Permission.QUEUE_UPDATE_ALL)
    if batch.status == "cancelled":
        raise HTTPException(400, "Cannot dispatch a cancelled batch")

    # Dispatch starts prints, so it must not be a weaker door than POST /queue/.
    await _assert_can_dispatch_batch_sources(db, batch.id, actor, printer_scope)

    try:
        created = await dispatch_remaining(
            db,
            batch,
            plate_id=data.plate_id,
            only_plate=data.only_plate,
            limit=data.limit,
            created_by_id=actor.id if actor else None,
        )
    except BatchDispatchError as exc:
        raise HTTPException(400, str(exc)) from exc
    # The clones inherit their templates' targets, which whoever queued them
    # was allowed; the dispatcher has to be allowed them too (#1727).
    try:
        for item in created:
            printer_scope.ensure(item.printer_id)
            if item.printer_id is None:
                ensure_model_target_allowed(current_user, printer_scope)
        await _validate_copies_budget(db, created, actor)
    except HTTPException:
        await db.rollback()
        raise
    # A clone copies its template's "wait for manual start", which is off once
    # staff started the template; the dispatcher's own jobs still wait (#1620)
    if review_required:
        for item in created:
            item.manual_start = True

    await db.commit()
    await announce_queue_jobs_added(db, [item.id for item in created])
    await db.refresh(batch)

    logger.info("Batch %s dispatched %d item(s)", batch.id, len(created))
    return await _build_batch_response(db, batch)


@router.post("/batches/{batch_id}/ungroup", response_model=PrintBatchUngroupResponse)
async def ungroup_batch(
    batch_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_UPDATE_OWN),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Disband a batch: clear batch_id from all members and delete the batch row.

    Items stay in the queue. Only ungroups items the caller owns (unless they
    hold QUEUE_UPDATE_ALL). A batch with all members ungrouped is deleted.
    """
    result = await db.execute(select(PrintBatch).where(PrintBatch.id == batch_id))
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(404, "Batch not found")

    can_modify_all = actor is None or actor.has_permission(Permission.QUEUE_UPDATE_ALL.value)
    if not can_modify_all and batch.created_by_id != (actor.id if actor else None):
        raise HTTPException(404, "Batch not found")
    await _ensure_batch_in_scope(db, batch_id, printer_scope)

    result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.batch_id == batch_id))
    items = result.scalars().all()
    ungrouped = 0
    remaining = 0
    for item in items:
        if not can_modify_all and item.created_by_id != (actor.id if actor else None):
            remaining += 1
            continue
        item.batch_id = None
        ungrouped += 1

    # Delete the batch row only when all members were ungrouped — otherwise it
    # still owns the items the caller couldn't touch.
    if remaining == 0:
        await db.delete(batch)

    await db.commit()

    logger.info("Ungrouped batch %s (%s items)", batch_id, ungrouped)
    return PrintBatchUngroupResponse(
        ungrouped_count=ungrouped,
        message=f"Ungrouped {ungrouped} item(s)",
    )


@router.get("/batches", response_model=list[PrintBatchResponse])
async def list_batches(
    status: str | None = Query(None, description="Filter by status (active, completed, cancelled)"),
    external_source: str | None = Query(None, description="Filter by the integration that created the batch"),
    external_ref: str | None = Query(None, description="Filter by the external record the batch fulfils"),
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """List print batches with progress stats.

    Batches with neither queue items nor per-plate targets are omitted. Those
    are empty shells — a grouping whose items were deleted with their source
    archive, or a create that never got as far as adding any — and they carry
    nothing to show, track or dispatch. A brand-new order is still listed
    before its first dispatch, because its targets say what it owes.
    """
    current_user, can_read_all = auth_result
    query = (
        select(PrintBatch)
        .where(
            select(PrintQueueItem.id).where(PrintQueueItem.batch_id == PrintBatch.id).exists()
            | select(PrintBatchPlate.id).where(PrintBatchPlate.batch_id == PrintBatch.id).exists()
        )
        .order_by(PrintBatch.created_at.desc())
    )
    if status:
        query = query.where(PrintBatch.status == status)
    if external_source is not None:
        query = query.where(PrintBatch.external_source == external_source)
    if external_ref is not None:
        query = query.where(PrintBatch.external_ref == external_ref)
    if current_user is not None and not can_read_all:
        query = query.where(PrintBatch.created_by_id == current_user.id)
    if printer_scope.printer_ids is not None:
        # A batch with a job on a printer the caller can't see is missing for
        # them, as when cancelling or ungrouping it.
        query = query.where(
            ~select(PrintQueueItem.id)
            .where(
                PrintQueueItem.batch_id == PrintBatch.id,
                PrintQueueItem.printer_id.is_not(None),
                PrintQueueItem.printer_id.not_in(printer_scope.printer_ids),
            )
            .exists()
        )
    result = await db.execute(query)
    batches = result.scalars().all()

    # Resolve creator names in one query rather than one per batch.
    creator_ids = {b.created_by_id for b in batches if b.created_by_id is not None}
    usernames: dict[int, str] = {}
    if creator_ids:
        rows = await db.execute(select(User.id, User.username).where(User.id.in_(creator_ids)))
        usernames = {row[0]: row[1] for row in rows.all()}

    return [await _build_batch_response(db, batch, usernames=usernames) for batch in batches]


@router.get("/batches/{batch_id}", response_model=PrintBatchResponse)
async def get_batch(
    batch_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Get a print batch with progress stats."""
    current_user, can_read_all = auth_result
    result = await db.execute(select(PrintBatch).where(PrintBatch.id == batch_id))
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(404, "Batch not found")
    if (
        current_user is not None
        and not can_read_all
        and (batch.created_by_id is None or batch.created_by_id != current_user.id)
    ):
        raise HTTPException(404, "Batch not found")
    await _ensure_batch_in_scope(db, batch_id, printer_scope)
    return await _build_batch_response(db, batch)


@router.delete("/batches/{batch_id}")
async def cancel_batch(
    batch_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_DELETE_ALL),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Cancel all pending items in a batch and mark batch as cancelled."""
    result = await db.execute(select(PrintBatch).where(PrintBatch.id == batch_id))
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(404, "Batch not found")
    await _ensure_batch_in_scope(db, batch_id, printer_scope)

    # Cancel all pending queue items in this batch
    result = await db.execute(
        select(PrintQueueItem).where(and_(PrintQueueItem.batch_id == batch_id, PrintQueueItem.status == "pending"))
    )
    pending_items = result.scalars().all()
    cancelled_count = 0
    cancelled_ids: list[int] = []
    for item in pending_items:
        item.status = "cancelled"
        item.completed_at = datetime.now(timezone.utc)
        await release_budget_reservation(
            db,
            source_type="print_queue",
            source_id=item.id,
            status="released",
        )
        cancelled_ids.append(item.id)
        cancelled_count += 1

    batch.status = "cancelled"
    await db.commit()

    # Same as the single-item path: a dispatch already preheating for one of
    # these cannot see the status change on its own (#2727).
    from backend.app.services.print_scheduler import scheduler as _scheduler

    for _cancelled_id in cancelled_ids:
        _scheduler.notify_dispatch_cancelled(_cancelled_id)

    return {"message": f"Batch cancelled, {cancelled_count} pending items cancelled"}


async def _build_batch_response(
    db: AsyncSession, batch: PrintBatch, *, usernames: dict[int, str] | None = None
) -> PrintBatchResponse:
    """Build a batch response with per-plate progress derived from queue items.

    ``usernames`` lets the list endpoint resolve every creator in one query
    instead of one per batch.
    """
    progress = await load_progress(db, batch)

    created_by_username = None
    if batch.created_by_id:
        if usernames is not None:
            created_by_username = usernames.get(batch.created_by_id)
        else:
            result = await db.execute(select(User).where(User.id == batch.created_by_id))
            user = result.scalar_one_or_none()
            if user:
                created_by_username = user.username

    return PrintBatchResponse(
        id=batch.id,
        name=batch.name,
        archive_id=batch.archive_id,
        library_file_id=batch.library_file_id,
        quantity=batch.quantity,
        status=batch.status,
        created_at=batch.created_at,
        completed_at=batch.completed_at,
        created_by_id=batch.created_by_id,
        created_by_username=created_by_username,
        project_id=batch.project_id,
        due_date=batch.due_date,
        notes=batch.notes,
        external_source=batch.external_source,
        external_ref=batch.external_ref,
        pending_count=progress.pending,
        printing_count=progress.printing,
        completed_count=progress.completed,
        failed_count=progress.failed,
        cancelled_count=progress.cancelled,
        skipped_count=progress.skipped,
        has_targets=progress.has_targets,
        target_count=progress.target,
        remaining_count=progress.remaining,
        dispatchable_count=progress.dispatchable_remaining,
        actual_cost=progress.actual_cost,
        estimated_remaining_cost=progress.estimated_remaining_cost,
        filament_used_grams=progress.filament_used_grams,
        print_time_seconds=progress.print_time_seconds,
        plates=[
            PrintBatchPlateProgress(
                plate_id=plate.plate_id,
                plate_name=plate.plate_name,
                quantity_target=plate.quantity_target,
                dispatched=plate.dispatched,
                remaining=plate.remaining,
                pending_count=plate.pending,
                printing_count=plate.printing,
                completed_count=plate.completed,
                failed_count=plate.failed,
                cancelled_count=plate.cancelled,
                skipped_count=plate.skipped,
                actual_cost=plate.actual_cost,
                estimated_remaining_cost=plate.estimated_remaining_cost,
                filament_used_grams=plate.filament_used_grams,
                print_time_seconds=plate.print_time_seconds,
                can_dispatch=plate.can_dispatch,
            )
            for plate in progress.plates
        ],
    )


@router.get("/{item_id}", response_model=PrintQueueItemResponse)
async def get_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Get a specific queue item."""
    current_user, can_read_all = auth_result
    result = await db.execute(
        select(PrintQueueItem)
        .options(
            selectinload(PrintQueueItem.archive),
            selectinload(PrintQueueItem.printer),
            selectinload(PrintQueueItem.library_file),
            selectinload(PrintQueueItem.created_by),
            selectinload(PrintQueueItem.batch),
            selectinload(PrintQueueItem.cost_center),
            # Cross-model candidates (#671) and their files, for the card label.
            selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
        )
        .where(PrintQueueItem.id == item_id)
    )
    item = result.scalar_one_or_none()
    if not item or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")
    if (
        current_user is not None
        and not can_read_all
        and (item.created_by_id is None or item.created_by_id != current_user.id)
    ):
        raise HTTPException(404, "Queue item not found")
    return _enrich_response(item)


@router.patch("/{item_id}", response_model=PrintQueueItemResponse)
async def update_queue_item(
    item_id: int,
    data: PrintQueueItemUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_UPDATE_ALL,
            Permission.QUEUE_UPDATE_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Update a queue item."""
    user, can_modify_all = auth_result

    result = await db.execute(
        select(PrintQueueItem)
        # Needed by the cross-model guard below, and by the response builder —
        # without it _variant_summaries falls back to [] and a PATCH would strip
        # the alternatives out of the payload it echoes back.
        .options(selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file))
        .where(PrintQueueItem.id == item_id)
    )
    item = result.scalar_one_or_none()
    if not item or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")

    # Ownership check
    if not can_modify_all:
        if item.created_by_id != user.id:
            raise HTTPException(403, "You can only update your own queue items")

    if item.status != "pending":
        raise HTTPException(400, "Can only update pending items")

    # Dispatch claim (#2615): the row is pending but a scheduler worker has
    # already claimed it and is uploading to its printer. Editing now (e.g.
    # reassigning printer_id) would split the queue row from the in-flight
    # archive/expected-print/physical command. Reject until dispatch finishes;
    # to move it, cancel first (the coordinated escape) and re-queue.
    if item.dispatching_at is not None:
        raise HTTPException(409, "Item is being dispatched — cancel it first to make changes")

    update_data = data.model_dump(exclude_unset=True)

    # Clearing "wait for manual start" starts the job, which needs the same
    # right as the start button (#1620)
    if (
        item.manual_start
        and "manual_start" in update_data
        and not update_data["manual_start"]
        and not may_start_queue_item(user, can_modify_all, item.created_by_id)
    ):
        raise HTTPException(403, _AWAITING_REVIEW)
    if _releases_model_job(item, update_data):
        ensure_model_target_allowed(user, printer_scope)
    # Switching plate clearing on takes printers:clear_plate (#3576)
    if _switches_clears_plate_on(item, update_data):
        require_clear_plate_permission(actor)

    # Normalize target_model if being updated (see add_to_queue for why the
    # code map has to run first).
    if "target_model" in update_data and update_data["target_model"]:
        update_data["target_model"] = normalize_model_name(update_data["target_model"])
        ensure_model_target_allowed(user, printer_scope)

    # A cross-model item (#671) owns its own printer decision: each candidate
    # carries its model, and the resolver folds the winner onto the row at
    # dispatch. Assigning a printer here would leave a row with variants *and* a
    # printer_id, and the fixed-printer branch of the scheduler wins that race —
    # so it would dispatch a row whose library_file_id is still null and die in
    # the upload. Narrowing target_model is refused for the same reason: it
    # would silently discard every alternative the user queued.
    #
    # Compared against the current value rather than merely present, because the
    # edit dialog re-sends target_model unchanged on every save.
    if item.variants:
        for field in ("printer_id", "target_model"):
            if field in update_data and update_data[field] != getattr(item, field):
                raise HTTPException(
                    400,
                    "This job has printer alternatives — remove them before assigning a printer or model",
                )

    # Cannot specify both printer_id and target_model
    new_printer_id = update_data.get("printer_id", item.printer_id)
    new_target_model = update_data.get("target_model", item.target_model)
    if new_printer_id and new_target_model:
        raise HTTPException(400, "Cannot specify both printer_id and target_model")

    # Validate new printer_id if being changed (and not None)
    if "printer_id" in update_data and update_data["printer_id"] is not None:
        printer_scope.ensure(update_data["printer_id"])
        result = await db.execute(select(Printer).where(Printer.id == update_data["printer_id"]))
        new_printer = result.scalar_one_or_none()
        if not new_printer:
            raise HTTPException(400, "Printer not found")
        # Cross-model safety gate (#2578, #3843), as for a target model below.
        if mismatch := gcode_mismatch_message(await _queue_item_sliced_for(db, item), new_printer.model):
            raise HTTPException(400, mismatch)

    # Validate target_model has active printers
    if "target_model" in update_data and update_data["target_model"]:
        active_model = await _active_printer_model(db, update_data["target_model"])
        if active_model is None:
            raise HTTPException(400, f"No active printers for model: {update_data['target_model']}")
        update_data["target_model"] = active_model

        # Cross-model safety gate (#2578) — same check as the create route, so
        # a mismatched target can't be introduced by editing either.
        if mismatch := gcode_mismatch_message(await _queue_item_sliced_for(db, item), update_data["target_model"]):
            raise HTTPException(400, mismatch)

    # More models the job may also run on (#2590): validated against the target
    # it ends up with. A new target or a printer without a new list drops them,
    # so a model picked for one target never rides along to another.
    if "extra_target_models" in update_data:
        extras = update_data["extra_target_models"]
        if extras and item.variants:
            raise HTTPException(400, "Cannot combine more models with variants — each variant names its model")
        update_data["extra_target_models"] = (
            await _extra_models_json(db, extras, new_target_model, await _queue_item_sliced_for(db, item))
            if extras and not new_printer_id
            else None
        )
        if extras and new_printer_id:
            raise HTTPException(400, "More models need a target model: they are for a job that waits for any printer")
    elif item.extra_target_models and (
        new_printer_id or (new_target_model or "").lower() != (item.target_model or "").lower()
    ):
        update_data["extra_target_models"] = None

    # A job that now waits for any printer of a model keeps nothing that was
    # resolved against one printer: the scheduler picks the printer and maps
    # its trays then (#3239). The edit dialog omits both fields on such a move.
    if new_target_model and not new_printer_id:
        update_data["ams_mapping"] = None
        if item.printer_id and "skip_filament_check" not in update_data:
            update_data["skip_filament_check"] = False
    # Likewise a job moved off its printer to another one: what the dialog
    # sends for the new printer is kept, the rest goes with the old one.
    if item.printer_id is not None and new_printer_id != item.printer_id:
        for field, default in PRINTER_RESOLVED_DEFAULTS.items():
            update_data.setdefault(field, default)

    # Serialize ams_mapping to JSON for TEXT column storage
    if "ams_mapping" in update_data:
        update_data["ams_mapping"] = json.dumps(update_data["ams_mapping"]) if update_data["ams_mapping"] else None

    # Serialize filament_overrides to JSON for TEXT column storage, keeping only
    # the slots this item's plate actually prints (#2551 — same shared-override
    # list the create path narrows).
    if "filament_overrides" in update_data:
        overrides = update_data["filament_overrides"]
        if overrides:
            overrides = overrides_for_plate(
                overrides,
                await _resolve_source_path(db, item),
                update_data.get("plate_id", item.plate_id),
            )
        update_data["filament_overrides"] = json.dumps(overrides) if overrides else None

    # Serialize H2C rack-swap nozzle pick (#1780) to JSON for TEXT column
    # storage; same Text-as-opaque-blob convention as ams_mapping above.
    if "nozzle_mapping" in update_data:
        update_data["nozzle_mapping"] = (
            json.dumps(update_data["nozzle_mapping"]) if update_data["nozzle_mapping"] else None
        )

    # Same Text-as-JSON convention for the rack-position pick (#1784). An empty
    # object clears it, which is how the UI says "assign these for me again".
    if "nozzle_rack_choice" in update_data:
        update_data["nozzle_rack_choice"] = (
            json.dumps(update_data["nozzle_rack_choice"]) if update_data["nozzle_rack_choice"] else None
        )

    # Build plate constraint (#1306). An explicit value wins; otherwise a change
    # of plate re-reads the plate type from the file, since plates in one 3MF can
    # be sliced for different beds.
    variant_plate_types: dict[int, str | None] = {}
    if item.variants:
        if update_data.get("required_plate_pattern"):
            raise HTTPException(400, "A plate pattern cannot be combined with printer alternatives")
        if "required_plate_type" in update_data:
            variant_plate_types = _variant_plate_types(item, update_data["required_plate_type"])
            update_data["required_plate_type"] = PLATE_TYPE_ANY
    elif "required_plate_type" in update_data and update_data["required_plate_type"] != PLATE_TYPE_FROM_FILE:
        update_data["required_plate_type"] = _requested_plate_type(update_data["required_plate_type"])
    elif "required_plate_type" in update_data or (
        "plate_id" in update_data and update_data["plate_id"] != item.plate_id
    ):
        update_data["required_plate_type"] = _plate_type_from_3mf(
            await _resolve_source_path(db, item), update_data.get("plate_id", item.plate_id)
        )
    # A pattern belongs to one plate type. When the type changes and the caller
    # did not say which pattern to use, drop it rather than reject an edit that
    # only moved the job to another plate of the file.
    if (
        "required_plate_pattern" not in update_data
        and item.required_plate_pattern
        and "required_plate_type" in update_data
        and update_data["required_plate_type"] != item.required_plate_type
    ):
        update_data["required_plate_pattern"] = None
    if "required_plate_pattern" in update_data:
        update_data["required_plate_pattern"] = await _validate_plate_pattern(
            db,
            update_data.get("required_plate_pattern", item.required_plate_pattern),
            update_data.get("required_plate_type", item.required_plate_type),
        )

    trusted_estimated_cost = await _trusted_item_estimated_cost(
        db,
        item,
        printer_id=update_data.get("printer_id", item.printer_id),
        plate_id=update_data.get("plate_id", item.plate_id),
        ams_mapping=update_data.get("ams_mapping", item.ams_mapping),
    )
    update_data["estimated_cost"] = trusted_estimated_cost

    # The editor's right to bill the center is checked only when the edit
    # moves the job to another one (#4026): a job stays on its own center
    # when someone with queue:update_all edits it, member or not.
    await validate_print_budget(
        db,
        cost_center_id=update_data.get("cost_center_id", item.cost_center_id),
        estimated_cost=trusted_estimated_cost,
        current_user=actor,
        exclude_queue_item_id=item.id,
        check_access=_moves_cost_center(item, update_data),
    )
    if _moves_cost_center(item, update_data):
        await _ensure_creator_may_bill(
            db,
            item,
            cost_center_id=update_data["cost_center_id"],
            estimated_cost=trusted_estimated_cost,
        )

    # Another plate takes another time: shortest-job-first orders by it (#3375).
    # An item with alternatives keeps theirs, the shortest (create).
    if "plate_id" in update_data and update_data["plate_id"] != item.plate_id and not item.variants:
        update_data["print_time_seconds"] = _cached_print_time(
            await db.get(PrintArchive, item.archive_id) if item.archive_id else None,
            await db.get(LibraryFile, item.library_file_id) if item.library_file_id else None,
            update_data["plate_id"],
        )

    # Re-check the dispatch claim right before mutating (#2615). Several awaited
    # validations ran since the guard above, and a scheduler worker may have
    # claimed the row in that gap. A fresh read (item isn't dirty yet, so no
    # autoflush races the check) narrows the window to effectively nothing.
    claimed = (
        await db.execute(select(PrintQueueItem.dispatching_at).where(PrintQueueItem.id == item_id))
    ).scalar_one_or_none()
    if claimed is not None:
        raise HTTPException(409, "Item is being dispatched — cancel it first to make changes")

    _apply_clears_plate_update(item, update_data)
    _apply_variant_plate_types(item, variant_plate_types)
    for field, value in update_data.items():
        setattr(item, field, value)

    await db.commit()
    await db.refresh(item, ["archive", "printer", "library_file", "created_by", "batch", "cost_center"])

    logger.info("Updated queue item %s", item_id)
    return _enrich_response(item)


def _cached_print_time(
    archive: PrintArchive | None, library_file: LibraryFile | None, plate_id: int | None
) -> int | None:
    """The slicer's time for the plate a queue item prints, cached on it for
    shortest-job-first: the plate's own from the 3MF, else the whole file's."""
    cached_print_time = None
    if archive:
        cached_print_time = archive.print_time_seconds
        if plate_id:
            archive_path = settings.base_dir / archive.file_path
            if archive_path.exists():
                plate_time = _extract_print_time_from_3mf(archive_path, plate_id)
                if plate_time is not None:
                    cached_print_time = plate_time
    elif library_file:
        if library_file.file_metadata:
            cached_print_time = library_file.file_metadata.get("print_time_seconds")
        if plate_id:
            lib_path = Path(library_file.file_path)
            library_file_path = lib_path if lib_path.is_absolute() else settings.base_dir / library_file.file_path
            if library_file_path.exists():
                plate_time = _extract_print_time_from_3mf(library_file_path, plate_id)
                if plate_time is not None:
                    cached_print_time = plate_time
    return cached_print_time


async def _remove_queue_item(db: AsyncSession, item: PrintQueueItem) -> bool:
    """Delete *item*, or cancel it when its order still needs it (#2960).

    Returns True when the row was deleted. The caller commits. A completed run
    is always deleted: it is the record of something that was actually made,
    and rewriting it as cancelled would falsify the order's progress.
    """
    item_id = item.id
    keep_as_cancelled = item.status != "completed" and await _is_orders_last_source(db, item)

    await release_budget_reservation(
        db,
        source_type="print_queue",
        source_id=item_id,
        status="released",
    )
    if keep_as_cancelled:
        item.status = "cancelled"
        item.completed_at = datetime.now(timezone.utc)
        await db.flush()
        # The order may have been sitting on "completed" if this run's target
        # was met by it; cancelling reopens it.
        await refresh_batch_status_for_item(db, item_id)
    else:
        await db.delete(item)
    return not keep_as_cancelled


async def _refresh_batches_after_delete(db: AsyncSession, batch_ids: list[int | None]) -> None:
    """A grouping whose last open job was deleted may be finished now. After the commit."""
    for batch_id in dict.fromkeys(i for i in batch_ids if i is not None):
        try:
            batch = await db.get(PrintBatch, batch_id)
            if batch is not None and await refresh_batch_status(db, batch):
                await db.commit()
        except Exception as e:
            logger.warning("Failed to refresh batch %s after a delete: %s", batch_id, e)


def _notify_dispatch_cancelled(item_ids: list[int]) -> None:
    """Stop an in-flight preheat for these items, once their change is committed.

    The dispatch coroutine is parked in a sleep and cannot see the status we
    just wrote (#2727); woken before the commit, it would read the old one.
    """
    from backend.app.services.print_scheduler import scheduler as _scheduler

    for item_id in item_ids:
        _scheduler.notify_dispatch_cancelled(item_id)


@router.delete("/{item_id}")
async def delete_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_DELETE_ALL,
            Permission.QUEUE_DELETE_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Remove an item from the queue.

    An order's last surviving run for a plate is cancelled instead of deleted
    (#2960). The row is what a later dispatch clones, so removing it would
    leave the order reporting work outstanding that nothing could ever
    produce. A completed run is exempt: it is the record of something that was
    actually made, and rewriting it as cancelled would falsify the order's
    progress.
    """
    user, can_modify_all = auth_result

    result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")

    # Ownership check
    if not can_modify_all:
        if item.created_by_id != user.id:
            raise HTTPException(403, "You can only delete your own queue items")

    if item.status == "printing":
        raise HTTPException(400, "Cannot delete item that is currently printing")

    batch_id = item.batch_id
    keep_as_cancelled = not await _remove_queue_item(db, item)
    await db.commit()
    if not keep_as_cancelled:
        await _refresh_batches_after_delete(db, [batch_id])
    _notify_dispatch_cancelled([item_id])

    if keep_as_cancelled:
        logger.info("Kept queue item %s as cancelled — last source for its batch order plate", item_id)
        return {
            "message": "Item cancelled rather than deleted: it is the only run the order can re-queue this plate from",
            "deleted": False,
        }

    logger.info("Deleted queue item %s", item_id)
    return {"message": "Queue item deleted", "deleted": True}


@router.post("/reorder")
async def reorder_queue(
    data: PrintQueueReorder,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_UPDATE_ALL),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Bulk update positions for queue items."""
    for reorder_item in data.items:
        result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == reorder_item.id))
        item = result.scalar_one_or_none()
        # Jobs on printers the caller can't see keep their place (#1727)
        if item and item.status == "pending" and printer_scope.allows(item.printer_id):
            item.position = reorder_item.position

    await db.commit()
    logger.info("Reordered %s queue items", len(data.items))
    return {"message": f"Reordered {len(data.items)} items"}


@router.post("/printer/{printer_id}/resume")
async def resume_queue_after_failure(
    printer_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.QUEUE_UPDATE_ALL),
):
    """Clear the previous-success gate for a printer and restore skipped items.

    Single atomic op (#1818):

    * Sets ``gate_acknowledged=True`` on every ``failed`` / ``aborted`` queue
      item for this printer that's still in the scheduler's lookback window,
      so the next ``_check_previous_success`` call ignores them.
    * Restores ``skipped`` items whose ``error_message`` matches the
      scheduler's exact "Previous print failed or was aborted" gate string
      back to ``pending`` (clears ``error_message`` + ``completed_at``).

    Returns counts so the UI can render a precise toast. No-op endpoint
    (zero counts) when called against a printer with no gate to clear.
    """
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    ack_result = await db.execute(
        select(PrintQueueItem)
        .where(PrintQueueItem.printer_id == printer_id)
        .where(PrintQueueItem.status.in_(["failed", "aborted"]))
        .where(PrintQueueItem.gate_acknowledged == False)  # noqa: E712
    )
    to_ack = ack_result.scalars().all()
    for failed_item in to_ack:
        failed_item.gate_acknowledged = True

    restore_result = await db.execute(
        select(PrintQueueItem)
        .where(PrintQueueItem.printer_id == printer_id)
        .where(PrintQueueItem.status == "skipped")
        .where(PrintQueueItem.error_message == "Previous print failed or was aborted")
    )
    to_restore = restore_result.scalars().all()
    for skipped_item in to_restore:
        skipped_item.status = "pending"
        skipped_item.error_message = None
        skipped_item.completed_at = None

    await db.commit()

    logger.info(
        "Resume after failure on printer %s: acknowledged %d failure(s), restored %d skipped item(s)",
        printer_id,
        len(to_ack),
        len(to_restore),
    )
    return {"acknowledged": len(to_ack), "restored": len(to_restore)}


@router.post("/model/{model}/resume")
async def resume_model_queue_after_failure(
    model: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_UPDATE_ALL),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Clear the previous-success gate on every printer of a model the caller may use.

    A job for any printer of a model waits, rather than being skipped, when the
    last print failed on every free one; this is its Resume. Same effect per
    printer as :func:`resume_queue_after_failure`, which has no skipped jobs to
    restore here.
    """
    from backend.app.services.print_scheduler import scheduler

    printers = await scheduler._printers_for_model(db, model, None, printer_scope)
    printer_ids = [p.id for p in printers]
    acknowledged = 0
    if printer_ids:
        result = await db.execute(
            select(PrintQueueItem)
            .where(PrintQueueItem.printer_id.in_(printer_ids))
            .where(PrintQueueItem.status.in_(["failed", "aborted"]))
            .where(PrintQueueItem.gate_acknowledged == False)  # noqa: E712
        )
        for failed_item in result.scalars().all():
            failed_item.gate_acknowledged = True
            acknowledged += 1
        await db.commit()

    logger.info(
        "Resume after failure for model %s: acknowledged %d failure(s) on %d printer(s)",
        model,
        acknowledged,
        len(printer_ids),
    )
    return {"acknowledged": acknowledged, "printers": len(printer_ids)}


@router.post("/{item_id}/cancel")
async def cancel_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_UPDATE_ALL,
            Permission.QUEUE_UPDATE_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Cancel a pending queue item."""
    user, can_modify_all = auth_result

    result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")

    # Ownership check
    if not can_modify_all:
        if item.created_by_id != user.id:
            raise HTTPException(403, "You can only cancel your own queue items")

    if item.status not in ("pending",):
        raise HTTPException(400, f"Cannot cancel item with status '{item.status}'")

    item.status = "cancelled"
    item.completed_at = datetime.now(timezone.utc)
    await release_budget_reservation(
        db,
        source_type="print_queue",
        source_id=item.id,
        status="released",
    )
    await db.commit()
    await refresh_batches_after([item.id])

    # Stop an in-flight preheat for this item: the dispatch coroutine is
    # parked in a sleep and cannot see the status we just wrote (#2727).
    from backend.app.services.print_scheduler import scheduler as _scheduler

    _scheduler.notify_dispatch_cancelled(item_id)

    logger.info("Cancelled queue item %s", item_id)
    return {"message": "Queue item cancelled"}


@router.post("/{item_id}/start-now")
async def start_queue_item_now(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_UPDATE_ALL,
            Permission.QUEUE_UPDATE_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """End a job's queue preheat or heat soak and send it now (#3839).

    The same rights as starting a job. 409 when the job is not heating (the
    stage just ended, or it never ran), so a late click changes nothing.
    """
    user, can_modify_all = auth_result

    result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")
    if not can_modify_all and user is not None and item.created_by_id != user.id:
        raise HTTPException(403, "You can only start your own queue items")

    from backend.app.services.print_scheduler import scheduler as _scheduler

    if item.status != "pending" or not _scheduler.request_preheat_skip(item_id):
        raise HTTPException(409, "This job is not preheating")
    logger.info("Queue item %s: Start now — ending its preheat", item_id)
    return {"message": "Starting now"}


@router.post("/{item_id}/stop")
async def stop_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_UPDATE_ALL,
            Permission.QUEUE_UPDATE_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Stop an actively printing queue item.

    Ownership-scoped (#1625-followup): callers with QUEUE_UPDATE_OWN can stop
    their own items; callers with QUEUE_UPDATE_ALL can stop any item. Mirrors
    the /cancel shape. Pre-fix this required QUEUE_UPDATE_ALL — Operators
    holding only _OWN saw the Stop button in the queue UI but got 403 on click.
    """

    user, can_modify_all = auth_result

    result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")

    # Ownership check — mirrors /cancel. Ownerless items (created_by_id IS NULL)
    # require _ALL: stop is destructive and an _OWN holder can't claim "they
    # own it" the way /start does (#1670).
    if not can_modify_all and user is not None:
        if item.created_by_id is None or item.created_by_id != user.id:
            raise HTTPException(403, "You can only stop your own queue items")

    if item.status != "printing":
        raise HTTPException(400, f"Can only stop items that are printing, current status: '{item.status}'")

    # Capture values we need for background task
    printer_id = item.printer_id
    auto_off_after = item.auto_off_after

    # Send the stop and mark the printer as user-stopped, even when the stop
    # couldn't be sent: the job is closed below either way, so a "failed" the
    # printer reports later is the user's cancel. Marked before the first await
    # so an on_print_complete arriving during the db.commit() yield already
    # sees the flag (no spurious "print failed" notification).
    from backend.app.services.print_control import stop_print_by_user

    stop_sent = False
    try:
        # A printing job always has a printer; without one there is nothing to stop.
        if printer_id is not None:
            stop_sent = stop_print_by_user(printer_id, mark_when_unsent=True)
        if not stop_sent:
            logger.warning("stop_print returned False for printer %s - printer may not be connected", printer_id)
    except Exception as e:
        logger.error("Error sending stop command for queue item %s: %s", item_id, e)

    # Update queue item status regardless - if printer is off, print is already stopped
    item.status = "cancelled"
    item.completed_at = datetime.now(timezone.utc)
    item.error_message = "Stopped by user" if stop_sent else "Stopped by user (printer was offline)"

    # Reconcile the linked archive when the printer is offline (#2603). When the
    # stop command reaches the printer it later reports the stop over MQTT and
    # on_print_complete flips the archive to cancelled/failed. When the printer is
    # offline no such event ever arrives, so the archive would stay "printing"
    # forever (queue row cancelled, archive still printing — the reporter's
    # archive 436). Close it out here, mirroring what the MQTT path would have
    # done. Only touch a still-"printing" archive so we never overwrite a real
    # completion that raced in.
    closed_archive_id: int | None = None
    if not stop_sent and item.archive_id:
        archive = await db.get(PrintArchive, item.archive_id)
        if archive and archive.status == "printing":
            archive.status = "cancelled"
            archive.completed_at = datetime.now(timezone.utc)
            # The vocabulary key every user cancel stores (#2974); that the
            # printer was offline is on the queue row's error_message.
            archive.failure_reason = "userCancelled"
            # The run's log entry, so the stop counts in the print log and
            # failure statistics. Without word from the printer, how far it got
            # is unknown: no grams, cost or wear are entered. Should the printer
            # report the real end after all, that entry is replaced.
            from backend.app.services.print_log import write_log_entry

            await write_log_entry(
                db,
                status="cancelled",
                archive_id=archive.id,
                queue_item_id=item.id,
                print_name=archive.print_name,
                plate_id=item.plate_id if item.plate_id is not None else archive.plate_id,
                printer_name=await db.scalar(select(Printer.name).where(Printer.id == printer_id)),
                printer_id=printer_id,
                started_at=archive.started_at,
                completed_at=archive.completed_at,
                filament_type=archive.filament_type,
                filament_color=archive.filament_color,
                failure_reason=archive.failure_reason,
                thumbnail_path=archive.thumbnail_path,
                created_by_id=archive.created_by_id,
                ended_offline=True,
            )
            closed_archive_id = archive.id
    if not stop_sent:
        # No print end will come to charge the run and release what the job
        # held of its cost centre's budget, so release it here, as a cancel
        # does. A stop that reached the printer leaves it to the print's end.
        await release_budget_reservation(db, source_type="print_queue", source_id=item.id, status="released")

    await db.commit()
    await refresh_batches_after([item.id])
    if closed_archive_id is not None:
        await ws_manager.send_archive_updated({"id": closed_archive_id, "status": "cancelled"})
    if closed_archive_id is not None and printer_id is not None:
        # Its run ended here, not at a print's end (archive redesign).
        from backend.app.main import _publish_run_completed
        from backend.app.services.print_log import run_being_ended

        ended = await run_being_ended(db, closed_archive_id, printer_id, None)
        await _publish_run_completed(ended.id if ended is not None else None, printer_id)

    logger.info("Stopped printing queue item %s (stop command sent: %s)", item_id, stop_sent)

    # Schedule power-off if the queue item opted in. Delegates to the smart-plug
    # manager so the off honours each plug's configured strategy (time delay or
    # temperature threshold), is cancelled if the printer starts printing again,
    # and never cuts power on a loaded print (#1890). Previously an inline block
    # hardcoded a 50°C / 600s cooldown wait and powered off on the timeout
    # regardless of print state.
    if auto_off_after:
        from backend.app.services.smart_plug_manager import smart_plug_manager

        try:
            await smart_plug_manager.schedule_off_after_queue_job(printer_id, db)
        except Exception as e:
            logger.warning("Auto-off: Failed to schedule power-off for printer %s: %s", printer_id, e)

    return {"message": "Print stopped" if stop_sent else "Queue item cancelled (printer was offline)"}


@router.post("/{item_id}/start")
async def start_queue_item(
    item_id: int,
    skip_filament_check: bool = Query(default=False),
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(
            Permission.QUEUE_UPDATE_ALL,
            Permission.QUEUE_UPDATE_OWN,
        )
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Manually start a staged (manual_start) queue item.

    Ownership-scoped (#1625-followup): callers with QUEUE_UPDATE_OWN can
    start their own items + claim ownership of NULL-owner items (VP-uploaded
    items arrive unattributed per #1670). Callers with QUEUE_UPDATE_ALL can
    start any item. Pre-fix this required QUEUE_UPDATE_OWN with no ownership
    check, so _OWN holders could start anyone's queue items via direct API.

    Clears the manual_start flag so the scheduler picks it up. When
    ``skip_filament_check`` is false (the default) the live filament
    deficit (#1496) is checked first — if the assigned spool can't satisfy
    a slot's required grams, the route returns ``409`` with the deficit
    payload so the caller can show a confirm dialog and retry with
    ``skip_filament_check=true``. The same goes for a filament the printer has
    no tray for at all (#2799): ``409`` with ``code=unmatched_filament`` and
    the missing filaments.
    """
    user, can_modify_all = auth_result

    result = await db.execute(
        select(PrintQueueItem)
        .options(
            selectinload(PrintQueueItem.archive),
            selectinload(PrintQueueItem.printer),
            selectinload(PrintQueueItem.library_file),
            selectinload(PrintQueueItem.batch),
            selectinload(PrintQueueItem.variants).selectinload(PrintQueueVariant.library_file),
        )
        .where(PrintQueueItem.id == item_id)
    )
    item = result.scalar_one_or_none()
    if not item or not printer_scope.allows(item.printer_id):
        raise HTTPException(404, "Queue item not found")

    # Ownership check — softer than /cancel because /start is the entry point
    # for #1670's VP-import flow: an unowned item is claimable by the first
    # _OWN holder who clicks ▶, and the route below credits them as owner.
    # An item with a DIFFERENT owner → 403.
    if not can_modify_all and user is not None:
        if item.created_by_id is not None and item.created_by_id != user.id:
            raise HTTPException(403, "You can only start your own queue items")
    if not may_start_queue_item(user, can_modify_all, item.created_by_id):
        raise HTTPException(403, _AWAITING_REVIEW)
    if item.printer_id is None and item.target_model:
        # The scheduler picks from the creator's printers, which a limited key
        # may not reach (and claiming an unowned job makes the owner creator).
        ensure_model_target_allowed(user, printer_scope)

    if item.status != "pending":
        raise HTTPException(400, f"Can only start pending items, current status: '{item.status}'")

    item.estimated_cost = await _trusted_item_estimated_cost(
        db,
        item,
        printer_id=item.printer_id,
        plate_id=item.plate_id,
        ams_mapping=item.ams_mapping,
    )

    await validate_print_budget(
        db,
        cost_center_id=item.cost_center_id,
        estimated_cost=item.estimated_cost,
        current_user=actor,
        exclude_queue_item_id=item.id,
    )

    from backend.app.services.print_scheduler import _mapping_is_all_unresolved, scheduler as _scheduler

    # The mapping dispatch would print with now (#3966). The questions below
    # are about it, and it is stored on release: "Print Anyway" keeps a stored
    # mapping unchecked, so a stale one (spools moved since) would print a
    # slot from a tray nobody was asked about. None when it cannot be told,
    # and for a job already released with "Print Anyway", whose mapping may be
    # a deliberate pick. A convenience, so a failure must not break Start.
    try:
        start_mapping = await _scheduler.mapping_for_start(db, item)
    except Exception:
        logger.exception("Queue item %s: mapping check before start failed", item_id)
        start_mapping = None
    # Its printer reports no trays (switched off, or not heard from since a
    # restart): nothing the questions below could ask about is known, and a
    # "Print Anyway" would keep a stored mapping nobody checked (#4022). The
    # job is released as it is; dispatch checks its mapping once the printer
    # reports its trays, and holds it again, asking then, if anything is short.
    unjudged = _scheduler.start_mapping_unjudged(item)

    # Live deficit check — re-evaluated against current spool state, so a
    # spool swap between scheduler flagging and the user clicking ▶ clears
    # the block automatically.
    if not skip_filament_check and not unjudged:
        deficit_rows = [
            d.to_dict()
            for d in await compute_deficit_for_queue_item(
                db, item, ams_mapping=start_mapping if start_mapping else None
            )
        ]
        if not deficit_rows and item.printer_id is None:
            # An "any model" job that waits because the spools on its printers
            # are short (Loaded filament first, #3587) has no printer for the
            # check above; its printers are named one by one (#3659). As with
            # the check below, a failure must not break Start.
            try:
                deficit_rows = await _scheduler.model_job_filament_deficit(db, item)
            except Exception:
                logger.exception("Queue item %s: filament check before start failed", item_id)

        # A filament the printer has no tray for at all (#2799). Without this,
        # Start on an item the scheduler held for exactly that would release it
        # only for the next pass to hold it again, and nothing would ever offer
        # "Print Anyway".
        # A convenience, not a gate: the scheduler holds the item again if the
        # filament is still missing, so a failure here must not break Start.
        try:
            missing = await _scheduler.missing_filament_for_start(db, item)
        except Exception:
            logger.exception("Queue item %s: filament check before start failed", item_id)
            missing = None
        # Asked first, and with the short spools in the same question (#3966):
        # "Print Anyway" skips both checks, so a confirmation that named only
        # the short spool would print without a filament nobody was asked about.
        if missing:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "unmatched_filament",
                    "missing": missing,
                    "deficit": deficit_rows,
                },
            )
        if deficit_rows:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "insufficient_filament",
                    "deficit": deficit_rows,
                },
            )

    if (
        start_mapping
        and not _mapping_is_all_unresolved(start_mapping)
        and json.dumps(start_mapping) != item.ams_mapping
    ):
        item.ams_mapping = json.dumps(start_mapping)

    # Print Anyway / no deficit: clear the flags and let the scheduler dispatch.
    item.manual_start = False
    item.filament_short = False
    # Persist the user's "Print Anyway" decision so the scheduler does not
    # immediately re-flag this item on the next tick (#1698-followup). The
    # pre-fix behaviour bounced between "user said anyway" and
    # "scheduler re-blocked on same deficit" forever.
    if skip_filament_check and not unjudged:
        item.skip_filament_check = True
    # Credit the clicker as the item's owner when no prior owner is set —
    # VP-uploaded queue items arrive over FTP unattributed, so without this
    # the print log's User column stays blank even when auth is on
    # (#1670). An item that already has a creator (UI-added queue items)
    # keeps that attribution; the dispatcher is not promoted over the
    # original uploader.
    if user is not None and item.created_by_id is None:
        item.created_by_id = user.id
    await db.commit()
    await db.refresh(item, ["archive", "printer", "library_file", "created_by", "batch", "cost_center"])

    logger.info(
        "Manually started queue item %s (cleared manual_start; skip_filament_check=%s%s)",
        item_id,
        item.skip_filament_check,
        "; printer reports no trays, checked at dispatch" if unjudged else "",
    )
    return _enrich_response(item)
