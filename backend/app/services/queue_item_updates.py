"""Atomic bulk queue edits with existing ownership and printer restrictions."""

from sqlalchemy import case, false, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.services.queue_item_printer import PRINTER_RESOLVED_DEFAULTS
from backend.app.services.queue_model_compat import sliced_model_conflict


async def _rebind_conflict(
    db: AsyncSession,
    item_id: int,
    printer_model: str,
    *,
    owner_id: int | None,
    can_modify_all: bool,
    allowed_printer_ids: set[int] | None,
) -> str | None:
    """Return why one row may not move to ``printer_model``, or ``None``.

    Only rows that are actually editable by this caller are considered, so a
    row that is skipped for being printing, claimed, owning live variants,
    owned by another user or sitting on a forbidden printer keeps its existing
    reason instead of being reported as a model mismatch. Applying the same
    ownership and printer scope as the update below keeps the reported
    ``incompatible_count`` from describing rows the caller cannot read.
    """
    conditions = [
        PrintQueueItem.id == item_id,
        PrintQueueItem.status == "pending",
        PrintQueueItem.dispatching_at.is_(None),
        PrintQueueItem.raw_gcode_binding.is_(None),
        ~select(PrintQueueVariant.id).where(PrintQueueVariant.queue_item_id == PrintQueueItem.id).exists(),
    ]
    if not can_modify_all:
        conditions.append(PrintQueueItem.created_by_id == owner_id if owner_id is not None else false())
    if allowed_printer_ids is not None:
        conditions.append(or_(PrintQueueItem.printer_id.is_(None), PrintQueueItem.printer_id.in_(allowed_printer_ids)))
    row = (
        await db.execute(
            select(PrintArchive, LibraryFile)
            .select_from(PrintQueueItem)
            .outerjoin(PrintArchive, PrintArchive.id == PrintQueueItem.archive_id)
            .outerjoin(LibraryFile, LibraryFile.id == PrintQueueItem.library_file_id)
            .where(*conditions)
        )
    ).first()
    if row is None:
        return None
    return sliced_model_conflict(row[0], row[1], printer_model)


async def apply_bulk_queue_updates(
    db: AsyncSession,
    item_ids: list[int],
    update_data: dict,
    *,
    owner_id: int | None,
    can_modify_all: bool,
    allowed_printer_ids: set[int] | None,
    printer_model: str | None = None,
    incompatible_ids: list[int] | None = None,
) -> tuple[int, int]:
    """Skip unknown/uneditable rows; guard each update against concurrent claims.

    ``printer_model`` is the model of the row's new printer, when the caller
    moves rows onto a specific printer. Rows whose file was sliced for another
    model are skipped and collected in ``incompatible_ids`` so the caller can
    report them, instead of failing the whole bulk request (#629).
    """
    # Fetch existing IDs first so skipped_count keeps the legacy behavior of
    # ignoring unknown IDs while still applying edits atomically below.
    result = await db.execute(select(PrintQueueItem.id).where(PrintQueueItem.id.in_(item_ids)))
    item_ids = result.scalars().all()

    updated_count = 0
    skipped_count = 0

    for existing_id in item_ids:
        item_update_data = update_data.copy()
        # ``rebinds`` stays a SQL predicate, not a bool: it is evaluated inside
        # the atomic UPDATE below so a concurrent claim cannot slip past it.
        rebinds = None
        if "printer_id" in item_update_data:
            next_printer = item_update_data["printer_id"]
            rebinds = PrintQueueItem.printer_id.is_distinct_from(next_printer)
            if next_printer is not None and printer_model is not None:
                conflict = await _rebind_conflict(
                    db,
                    existing_id,
                    printer_model,
                    owner_id=owner_id,
                    can_modify_all=can_modify_all,
                    allowed_printer_ids=allowed_printer_ids,
                )
                if conflict is not None:
                    if incompatible_ids is not None:
                        incompatible_ids.append(existing_id)
                    skipped_count += 1
                    continue

        conditions = [
            PrintQueueItem.id == existing_id,
            PrintQueueItem.status == "pending",
            PrintQueueItem.dispatching_at.is_(None),
            PrintQueueItem.raw_gcode_binding.is_(None),
        ]
        if not can_modify_all:
            conditions.append(PrintQueueItem.created_by_id == owner_id if owner_id is not None else false())
        if allowed_printer_ids is not None:
            conditions.append(
                or_(PrintQueueItem.printer_id.is_(None), PrintQueueItem.printer_id.in_(allowed_printer_ids))
            )

        if rebinds is not None:
            # A variant job chooses its own printer. Keep this check and the
            # pending/claim guard in the atomic UPDATE, rather than a stale read.
            has_variants = (
                select(PrintQueueVariant.id).where(PrintQueueVariant.queue_item_id == PrintQueueItem.id).exists()
            )
            conditions.append(or_(~rebinds, ~has_variants))
            for field, default in PRINTER_RESOLVED_DEFAULTS.items():
                item_update_data[field] = case((rebinds, default), else_=getattr(PrintQueueItem, field))
            for field in ("target_model", "target_location"):
                item_update_data[field] = case((rebinds, None), else_=getattr(PrintQueueItem, field))

        result = await db.execute(update(PrintQueueItem).where(*conditions).values(**item_update_data))
        if result.rowcount:
            updated_count += 1
        else:
            skipped_count += 1

    return updated_count, skipped_count
