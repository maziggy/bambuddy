"""Stage a raw file for exactly one configured provider and expose its attempt."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import OwnershipAccess, require_permission_with_key
from backend.app.core.database import DB_SESSION
from backend.app.core.permissions import Permission
from backend.app.core.row_visibility import (
    RowVisibility,
    require_archive_source,
    require_library_source,
    require_queue_creation,
)
from backend.app.core.user_printer_scope import prepare_printer_scope_write
from backend.app.models.api_key import APIKey
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import PrinterIdentity
from backend.app.models.printer_preview import PrinterPreview
from backend.app.models.provider_dispatch import ProviderDispatchAttempt
from backend.app.models.user import User
from backend.app.schemas.print_queue import PrintQueueItemResponse
from backend.app.services.printer_providers.beta import (
    enabled_beta_providers,
    preview_printer_query,
    provider_beta_enabled,
)
from backend.app.services.printer_providers.monitor import printer_preview_monitor
from backend.app.services.queue_material_policy import material_allowlist
from backend.app.services.queue_position import next_queue_position
from backend.app.services.queue_source_metadata import resolve_verified_raw_gcode
from backend.app.services.raw_gcode_compatibility import (
    RawGcodeQueueCreate,
    missing_compatibility_fields,
    parse_stored_profile,
)
from backend.app.utils.library_files import RawGcodeError
from backend.app.utils.local_time import to_naive_utc

router = APIRouter()


async def _raw_queue_access(
    db: AsyncSession, access: OwnershipAccess, data: RawGcodeQueueCreate
) -> tuple[RowVisibility, User]:
    visibility = await require_queue_creation(db, access.user, access.api_key)
    user = visibility.user
    if user is None:
        raise HTTPException(403, "Raw G-code staging requires an authenticated user and the active printer beta.")
    if not visibility.has_permission(Permission.PRINTERS_READ) or not visibility.allows_printer(data.printer_id):
        raise HTTPException(404, "Printer not found")
    provider = await db.scalar(
        select(PrinterPreview.provider)
        .join(PrinterIdentity, PrinterIdentity.id == PrinterPreview.printer_id)
        .where(PrinterIdentity.id == data.printer_id, PrinterIdentity.provider == PrinterPreview.provider)
    )
    if provider is None:
        raise HTTPException(404, "Printer not found")
    if not await provider_beta_enabled(db, provider):
        raise HTTPException(403, "Raw G-code staging requires the active printer beta.")
    if data.archive_id is not None:
        await require_archive_source(db, data.archive_id, visibility)
    elif data.library_file_id is not None:
        await require_library_source(db, data.library_file_id, visibility)
    return visibility, user


@router.post("/raw-gcode", status_code=201)
async def stage_raw_gcode(
    data: RawGcodeQueueCreate,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.QUEUE_CREATE)),
) -> dict[str, int]:
    """Bind one vetted raw source to one configured device, pending write support."""
    _, caller = await _raw_queue_access(db, access, data)
    caller_id = caller.id
    api_key_id = access.api_key.id if access.api_key is not None else None
    if not data.plate_ready:
        raise HTTPException(409, "Confirm that the printer plate is ready.")
    item = PrintQueueItem(
        printer_id=data.printer_id,
        label=data.label,
        archive_id=data.archive_id,
        library_file_id=data.library_file_id,
        scheduled_time=to_naive_utc(data.scheduled_time or datetime.now(timezone.utc)),
        manual_start=True,
        manual_start_approved=False,
        use_ams=False,
        bed_levelling=False,
        vibration_cali=False,
        nozzle_offset_cali=False,
        preheat_override="off",
        waiting_reason="raw_gcode_staged",
    )
    try:
        source = await resolve_verified_raw_gcode(db, item, data.source_sha256)
    except RawGcodeError as exc:
        raise HTTPException(409, str(exc)) from exc

    async with printer_preview_monitor.activation_lock:
        await prepare_printer_scope_write(db)
        user = await db.get(User, caller_id, populate_existing=True)
        key = await db.get(APIKey, api_key_id, populate_existing=True) if api_key_id is not None else None
        if user is None or not user.is_active or (api_key_id is not None and key is None):
            raise HTTPException(403, "The staging account is unavailable.")
        visibility, caller = await _raw_queue_access(db, OwnershipAccess(user, False, key), data)
        result = await db.execute(
            preview_printer_query().where(PrinterIdentity.id == data.printer_id).with_for_update()
        )
        target = result.one_or_none()
        if target is None:
            raise HTTPException(404, "Printer not found")
        printer, preview = target
        if not preview.raw_gcode_profile or printer.awaiting_plate_clear:
            raise HTTPException(409, "The printer profile or plate confirmation is unavailable.")
        profile = parse_stored_profile(preview.raw_gcode_profile, printer_id=printer.id)
        if profile is None:
            # A profile from an older schema cannot be dispatched with; name it
            # instead of letting pydantic fail the staging request with a 500.
            raise HTTPException(409, detail={"code": "profile_invalid"})
        if profile.sha256 != data.profile_sha256:
            raise HTTPException(409, "The selected printer profile has changed.")
        material = data.material.upper()
        allowed = await material_allowlist(db, caller.id)
        if allowed is not None and material not in allowed:
            raise HTTPException(403, detail={"code": "material_policy_restricted"})
        try:
            missing = missing_compatibility_fields(source.metadata, profile, material)
        except RawGcodeError as exc:
            raise HTTPException(409, str(exc)) from exc
        if missing and not data.confirm_missing_metadata:
            raise HTTPException(409, detail={"code": "raw_gcode_metadata_missing", "fields": missing})
        if missing and not visibility.has_permission(Permission.PRINTERS_UPDATE):
            raise HTTPException(403, "Printer update permission is required to confirm missing G-code metadata.")
        item.created_by_id = caller.id
        item.raw_gcode_binding = {
            "source_sha256": source.sha256,
            "profile_sha256": profile.sha256,
            "printer_id": printer.id,
            "printer_name": printer.name,
            "material": material,
            "plate_ready": True,
            "confirmed_metadata_fields": missing,
            "attested_by_id": caller.id,
            "attested_at": datetime.now(timezone.utc).isoformat(),
        }
        item.position = await next_queue_position(db)
        db.add(item)
        await db.flush()
        item_id = item.id
        await db.commit()
    return {"id": item_id}


async def enrich_raw_gcode_phases(db: AsyncSession, items, responses: list[PrintQueueItemResponse]) -> None:
    """Bound printer jobs carry their own state without extra legacy reads."""
    raw_jobs = {view.id: view for view in responses if view.raw_gcode_staged}
    if raw_jobs:
        result = await db.execute(
            select(ProviderDispatchAttempt.queue_id, ProviderDispatchAttempt.phase)
            .where(ProviderDispatchAttempt.queue_id.in_(raw_jobs))
            .order_by(ProviderDispatchAttempt.reserved_at.desc(), ProviderDispatchAttempt.id.desc())
        )
        phases = {}
        for queue_id, phase in result:
            phases.setdefault(queue_id, phase)
        for queue_id, view in raw_jobs.items():
            view.raw_gcode_phase = phases.get(queue_id)
        staged = [
            view
            for view in raw_jobs.values()
            if view.status == "pending" and view.raw_gcode_phase in (None, "not_started")
        ]
        enabled_providers = await enabled_beta_providers(db) if staged else set()
        if enabled_providers:
            result = await db.execute(
                select(PrinterPreview.printer_id, PrinterPreview.approved_dispatch_profile_sha256).where(
                    PrinterPreview.printer_id.in_({view.printer_id for view in staged}),
                    PrinterPreview.provider.in_(enabled_providers),
                )
            )
            approvals = dict(result.tuples().all())
            binding_by_id = {item.id: item.raw_gcode_binding for item in items if item.id in raw_jobs}
            for view in staged:
                view.raw_gcode_dispatch_available = (
                    approvals.get(view.printer_id) == binding_by_id[view.id]["profile_sha256"]
                )
