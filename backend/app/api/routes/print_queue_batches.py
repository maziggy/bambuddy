"""Queue endpoints for batch orders and their steps."""

import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.api.queue_validation import (
    require_model_target_scope,
)
from backend.app.core.auth import (
    OwnershipAccess,
    require_ownership_permission,
    require_permission_with_key,
)
from backend.app.core.database import DB_SESSION
from backend.app.core.permissions import Permission
from backend.app.core.row_visibility import (
    RowVisibility,
    require_archive_source,
    require_library_source,
    require_queue_creation,
    resolve_row_visibility,
)
from backend.app.models.print_batch import PrintBatch, PrintBatchPlate
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.project import Project
from backend.app.models.user import User
from backend.app.schemas.print_queue import (
    PrintBatchCreate,
    PrintBatchDispatchRequest,
    PrintBatchPlateProgress,
    PrintBatchPlateTarget,
    PrintBatchResponse,
    PrintBatchStep,
    PrintBatchUngroupResponse,
    PrintBatchUpdate,
)
from backend.app.services.batch_sequence import RESOLVABLE, WAITING_PREFIX, sequence_head
from backend.app.services.print_batch import (
    BatchDispatchError,
    batch_dispatch_lock,
    batch_jobs_outside_printer_scope,
    dispatch_remaining,
    load_progress,
    refresh_batch_status,
)
from backend.app.services.queue_announcements import announce_queue_jobs_added
from backend.app.services.queue_item_printer import drop_printer_resolved
from backend.app.services.queue_position import lock_queue_positions
from backend.app.services.queue_review import queue_review_required_for

logger = logging.getLogger(__name__)

router = APIRouter()


async def _assert_can_dispatch_batch_sources(db: AsyncSession, batch_id: int, visibility: RowVisibility) -> None:
    """Check every source a dispatch can clone, including cross-model variants."""
    members = PrintQueueItem.batch_id == batch_id
    archive_ids = await db.scalars(
        select(PrintQueueItem.archive_id).where(members, PrintQueueItem.archive_id.is_not(None)).distinct()
    )
    library_ids = set(
        await db.scalars(
            select(PrintQueueItem.library_file_id).where(members, PrintQueueItem.library_file_id.is_not(None))
        )
    )
    variant_ids = set(await db.scalars(select(PrintQueueVariant.library_file_id).join(PrintQueueItem).where(members)))
    if not visibility.can_use_model_target and (
        variant_ids
        or await db.scalar(select(PrintQueueItem.id).where(members, PrintQueueItem.target_model.is_not(None)).limit(1))
    ):
        require_model_target_scope(visibility)
    library_ids.update(variant_ids)
    for archive_id in archive_ids:
        if archive_id is not None:
            await require_archive_source(db, archive_id, visibility)
    for file_id in library_ids:
        if file_id is not None:
            await require_library_source(db, file_id, visibility)


def _validate_plate_targets(
    plates: list[PrintBatchPlateTarget] | None,
) -> list[PrintBatchPlateTarget] | None:
    """Reject duplicate plates, including NULL, and orders with no target."""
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


async def _validate_batch_project(db: AsyncSession, project_id: int | None, current_user: User | None) -> None:
    """404 on a bogus project id rather than letting the FK blow up as a 500."""
    if project_id is None:
        return
    result = await db.execute(select(Project).where(Project.id == project_id))
    if not result.scalar_one_or_none():
        raise HTTPException(404, "Project not found")


async def ensure_batch_in_scope(db: AsyncSession, batch_id: int, printer_scope: set[int] | None) -> None:
    if printer_scope is not None and await db.scalar(select(batch_jobs_outside_printer_scope(batch_id, printer_scope))):
        raise HTTPException(404, "Batch not found")


async def _load_batch_for_write(
    db: AsyncSession,
    batch_id: int,
    current_user: User | None,
    printer_scope: set[int] | None,
    permission: Permission,
    *,
    reserve: bool = False,
) -> PrintBatch:
    """Fetch a writable batch or return the same 404 as a missing batch."""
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
    await ensure_batch_in_scope(db, batch_id, printer_scope)
    if reserve:
        # Keep appends out while reading or changing the sequence.
        reserved_id = await db.scalar(
            update(PrintBatch)
            .where(PrintBatch.id == batch_id)
            .values(status=PrintBatch.status)
            .returning(PrintBatch.id)
        )
        if reserved_id is None:
            raise HTTPException(404, "Batch not found")
        await db.refresh(batch)
        await ensure_batch_in_scope(db, batch_id, printer_scope)
    return batch


@router.post("/batches", response_model=PrintBatchResponse)
async def create_batch(
    data: PrintBatchCreate,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.QUEUE_CREATE)),
):
    """Group existing pending jobs or create a new order with per-plate targets."""
    if not data.name or not data.name.strip():
        raise HTTPException(400, "Batch name is required")

    visibility = await require_queue_creation(db, access.user, access.api_key)
    current_user = visibility.user
    plate_targets = _validate_plate_targets(data.plates)
    await _validate_batch_project(db, data.project_id, current_user)

    archive_id, library_file_id = data.archive_id or None, data.library_file_id or None
    if archive_id is not None:
        await require_archive_source(db, archive_id, visibility)
    if library_file_id is not None:
        await require_library_source(db, library_file_id, visibility)

    batch = PrintBatch(
        name=data.name.strip()[:255],
        archive_id=archive_id,
        library_file_id=library_file_id,
        quantity=len(data.item_ids) if data.item_ids else 1,
        status="active",
        created_by_id=current_user.id if current_user else None,
        project_id=data.project_id,
        due_date=data.due_date,
        notes=data.notes,
        run_in_order=data.run_in_order,
    )
    db.add(batch)
    await db.flush()  # Need batch.id before assigning to items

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
        result = await db.execute(
            select(PrintQueueItem)
            .where(PrintQueueItem.id.in_(data.item_ids))
            .order_by(PrintQueueItem.position, PrintQueueItem.id)
            .with_for_update()
        )
        items = result.scalars().all()
        for item in items:
            if item.status != "pending" or item.raw_gcode_binding is not None:
                continue
            if item.printer_id is not None and not visibility.allows_printer(item.printer_id):
                continue
            if item.batch_id is not None:
                continue
            if (
                current_user is not None
                and item.created_by_id != current_user.id
                and not current_user.has_permission(Permission.QUEUE_UPDATE_ALL.value)
            ):
                continue
            if batch.run_in_order and item.dispatching_at is not None:
                raise HTTPException(409, "Cannot order a batch while a member is dispatching")
            item.batch_id = batch.id
            assigned += 1
            if batch.run_in_order:
                item.batch_position = assigned
        if batch.run_in_order and assigned != len(set(data.item_ids)):
            raise HTTPException(409, "All jobs must be available for ordered grouping")
        batch.quantity = max(assigned, 1)

    await db.commit()
    await db.refresh(batch)

    logger.info("Created batch %s '%s' with %s assigned items", batch.id, batch.name, assigned)
    return await _build_batch_response(db, batch)


@router.patch("/batches/{batch_id}", response_model=PrintBatchResponse)
async def update_batch(
    batch_id: int,
    data: PrintBatchUpdate,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.QUEUE_UPDATE_OWN)),
):
    """Edit an order's header and targets, retaining previously dispatched jobs."""
    visibility = await resolve_row_visibility(db, access.user, access.api_key)
    current_user = visibility.user
    changing_order = data.run_in_order is not None and "legacy_status" not in data.model_fields_set
    async with batch_dispatch_lock(db, batch_id):
        if changing_order:
            await lock_queue_positions(db)
        batch = await _load_batch_for_write(
            db,
            batch_id,
            current_user,
            visibility.printer_ids,
            Permission.QUEUE_UPDATE_ALL,
            reserve=changing_order and db.get_bind().dialect.name == "sqlite",
        )
        if "legacy_status" in data.model_fields_set:
            raise HTTPException(400, "Batch status is managed by the queue. Use DELETE to cancel the batch.")

        if data.run_in_order is not None and data.run_in_order != batch.run_in_order:
            members = (
                await db.scalars(
                    select(PrintQueueItem)
                    .where(PrintQueueItem.batch_id == batch.id)
                    .order_by(PrintQueueItem.position, PrintQueueItem.id)
                    .with_for_update()
                )
            ).all()
            if any(item.dispatching_at is not None or item.status == "printing" for item in members):
                raise HTTPException(409, "Cannot change batch order while a member is printing or dispatching")
            batch.run_in_order = data.run_in_order
            next_position = max((item.batch_position or 0 for item in members), default=0) + 1
            for item in members:
                if batch.run_in_order and item.batch_position is None and item.status == "pending":
                    item.batch_position = next_position
                    next_position += 1
                if item.waiting_reason and item.waiting_reason.startswith(WAITING_PREFIX):
                    item.waiting_reason = None

        plate_targets = _validate_plate_targets(data.plates)
        if data.project_id is not None:
            await _validate_batch_project(db, data.project_id, current_user)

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
        return await _build_batch_response(db, batch, sequence_user=current_user)


@router.post("/batches/{batch_id}/steps/{item_id}/{action}", response_model=PrintBatchResponse)
async def resolve_batch_step(
    batch_id: int,
    item_id: int,
    action: Literal["retry", "skip"],
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.QUEUE_UPDATE_OWN)),
):
    """Retry or explicitly pass the blocked head of an ordered batch."""
    visibility = await resolve_row_visibility(db, access.user, access.api_key)
    user = visibility.user
    async with batch_dispatch_lock(db, batch_id):
        batch = await _load_batch_for_write(db, batch_id, user, visibility.printer_ids, Permission.QUEUE_UPDATE_ALL)
        item = await db.scalar(
            select(PrintQueueItem)
            .options(selectinload(PrintQueueItem.variants))
            .where(PrintQueueItem.id == item_id, PrintQueueItem.batch_id == batch.id)
            .with_for_update()
        )
        if item is None or (
            user is not None
            and item.created_by_id != user.id
            and not user.has_permission(Permission.QUEUE_UPDATE_ALL.value)
        ):
            raise HTTPException(404, "Batch step not found")
        if (
            await sequence_head(db, batch_id) is not item
            or item.status not in RESOLVABLE
            or item.dispatching_at is not None
        ):
            raise HTTPException(409, "Only the blocked first step can be retried or skipped")
        if action == "skip":
            item.batch_step_skipped = True
            await db.flush()
            await refresh_batch_status(db, batch)
        else:
            if item.printer_id is not None and (item.target_model or item.variants):
                item.printer_id = None
                drop_printer_resolved(item)
            item.status = "pending"
            item.started_at = item.completed_at = None
            item.error_message = item.waiting_reason = None
            item.manual_start = item.filament_short = item.skip_filament_check = False
            item.gate_acknowledged = False
            item.dispatch_attempts = 0
            batch.status = "active"
            batch.completed_at = None
        await db.commit()
        await db.refresh(batch)
    return await _build_batch_response(db, batch, sequence_user=user)


@router.post("/batches/{batch_id}/dispatch", response_model=PrintBatchResponse)
async def dispatch_batch(
    batch_id: int,
    data: PrintBatchDispatchRequest,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.QUEUE_CREATE)),
):
    """Queue the runs this order still owes (#342).

    Each new item is cloned from the most recent item for the same plate in
    this batch, so it inherits the printer/model target, AMS mapping, filament
    overrides and print options the user already chose — and the validation
    those went through at creation time.
    """
    visibility = await require_queue_creation(db, access.user, access.api_key)
    current_user = visibility.user
    async with batch_dispatch_lock(db, batch_id):
        await lock_queue_positions(db)
        batch = await _load_batch_for_write(
            db,
            batch_id,
            current_user,
            visibility.printer_ids,
            Permission.QUEUE_UPDATE_ALL,
            reserve=db.get_bind().dialect.name == "sqlite",
        )
        if batch.status == "cancelled":
            raise HTTPException(400, "Cannot dispatch a cancelled batch")
        await _assert_can_dispatch_batch_sources(db, batch.id, visibility)
        try:
            created = await dispatch_remaining(
                db,
                batch,
                plate_id=data.plate_id,
                only_plate=data.only_plate,
                limit=data.limit,
                created_by_id=current_user.id if current_user else None,
                manual_start_required=queue_review_required_for(current_user),
            )
        except BatchDispatchError as exc:
            raise HTTPException(400, str(exc)) from exc

        await db.commit()
        await db.refresh(batch)

    logger.info("Batch %s dispatched %d item(s)", batch.id, len(created))
    await announce_queue_jobs_added([item.id for item in created])
    return await _build_batch_response(db, batch)


@router.post("/batches/{batch_id}/ungroup", response_model=PrintBatchUngroupResponse)
async def ungroup_batch(
    batch_id: int,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.QUEUE_UPDATE_OWN)),
):
    """Disband a batch: clear batch_id from all members and delete the batch row.

    Items stay in the queue. Only ungroups items the caller owns (unless they
    hold QUEUE_UPDATE_ALL). A batch with all members ungrouped is deleted.
    """
    result = await db.execute(select(PrintBatch).where(PrintBatch.id == batch_id))
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(404, "Batch not found")

    visibility = await resolve_row_visibility(db, access.user, access.api_key)
    current_user = visibility.user
    can_modify_all = current_user is None or current_user.has_permission(Permission.QUEUE_UPDATE_ALL.value)
    if not can_modify_all and batch.created_by_id != (current_user.id if current_user else None):
        raise HTTPException(404, "Batch not found")

    await ensure_batch_in_scope(db, batch_id, visibility.printer_ids)
    result = await db.execute(select(PrintQueueItem).where(PrintQueueItem.batch_id == batch_id))
    items = result.scalars().all()
    ungrouped = 0
    remaining = 0
    for item in items:
        if not can_modify_all and item.created_by_id != (current_user.id if current_user else None):
            remaining += 1
            continue
        item.batch_id = item.batch_position = None
        item.batch_step_skipped = False
        if item.waiting_reason and item.waiting_reason.startswith(WAITING_PREFIX):
            item.waiting_reason = None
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
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """List print batches with progress stats.

    Batches with neither queue items nor per-plate targets are omitted. Those
    are empty shells — a grouping whose items were deleted with their source
    archive, or a create that never got as far as adding any — and they carry
    nothing to show, track or dispatch. A brand-new order is still listed
    before its first dispatch, because its targets say what it owes.
    """
    current_user, can_read_all, _ = access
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
    if current_user is not None and not can_read_all:
        query = query.where(PrintBatch.created_by_id == current_user.id)
    if (scope := access.printer_ids) is not None:
        query = query.where(~batch_jobs_outside_printer_scope(PrintBatch.id, scope))
    result = await db.execute(query)
    batches = result.scalars().all()

    # Resolve creator names in one query rather than one per batch.
    creator_ids = {b.created_by_id for b in batches if b.created_by_id is not None}
    usernames: dict[int, str] = {}
    if creator_ids:
        rows = await db.execute(select(User.id, User.username).where(User.id.in_(creator_ids)))
        usernames = {row[0]: row[1] for row in rows.all()}

    return [
        await _build_batch_response(db, batch, usernames=usernames, sequence_user=current_user) for batch in batches
    ]


@router.get("/batches/{batch_id}", response_model=PrintBatchResponse)
async def get_batch(
    batch_id: int,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.QUEUE_READ_ALL,
            Permission.QUEUE_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Get a print batch with progress stats."""
    current_user, can_read_all, _ = access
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
    await ensure_batch_in_scope(db, batch_id, access.printer_ids)
    return await _build_batch_response(db, batch, sequence_user=current_user)


@router.delete("/batches/{batch_id}")
async def cancel_batch(
    batch_id: int,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.QUEUE_DELETE_ALL)),
):
    """Cancel all pending items in a batch and mark batch as cancelled."""
    async with batch_dispatch_lock(db, batch_id):
        batch = await db.scalar(select(PrintBatch).where(PrintBatch.id == batch_id).with_for_update())
        if batch is None:
            raise HTTPException(404, "Batch not found")
        await ensure_batch_in_scope(db, batch_id, access.printer_ids)
        cancelled_ids = (
            await db.scalars(
                update(PrintQueueItem)
                .where(PrintQueueItem.batch_id == batch_id, PrintQueueItem.status == "pending")
                .values(status="cancelled", completed_at=datetime.now(timezone.utc))
                .returning(PrintQueueItem.id)
            )
        ).all()
        batch.status = "cancelled"
        await db.commit()

    from backend.app.services.print_scheduler import scheduler

    for item_id in cancelled_ids:
        scheduler.notify_dispatch_cancelled(item_id)
    return {"message": f"Batch cancelled, {len(cancelled_ids)} pending items cancelled"}


async def _build_batch_response(
    db: AsyncSession, batch: PrintBatch, *, usernames: dict[int, str] | None = None, sequence_user: User | None = None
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

    head = await sequence_head(db, batch.id) if batch.run_in_order else None
    step = None
    if head is not None:
        step = PrintBatchStep(
            id=head.id,
            position=head.batch_position,
            status=head.status,
            can_resolve=head.status in RESOLVABLE
            and head.dispatching_at is None
            and (
                sequence_user is None
                or head.created_by_id == sequence_user.id
                or sequence_user.has_permission(Permission.QUEUE_UPDATE_ALL.value)
            ),
        )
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
        run_in_order=batch.run_in_order,
        sequence_head=step,
        pending_count=progress.pending,
        printing_count=progress.printing,
        completed_count=progress.completed,
        accepted_count=progress.accepted,
        unconfirmed_count=progress.unconfirmed,
        rejected_count=progress.rejected,
        good_quantity=progress.good_quantity,
        reject_quantity=progress.reject_quantity,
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
                accepted_count=plate.accepted,
                unconfirmed_count=plate.unconfirmed,
                rejected_count=plate.rejected,
                good_quantity=plate.good_quantity,
                reject_quantity=plate.reject_quantity,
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
