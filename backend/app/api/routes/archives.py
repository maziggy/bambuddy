import io
import json
import logging
import math
import re as _re
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import and_, case as case, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from backend.app.api.archive_video import TimelapseSource, archive_video_response
from backend.app.api.gcode_preview import gcode_preview_response
from backend.app.api.routes import archive_merges, archive_neutral_closure
from backend.app.api.routes.archives_runs import (
    _load_run_aggregates as _load_run_aggregates,
    archive_to_response as archive_to_response,
    compute_time_accuracy as compute_time_accuracy,
)
from backend.app.core.auth import (
    OwnershipAccess,
    RequirePermissionIfAuthEnabled,
    allowed_printer_ids_for_user,
    check_printer_access,
    require_media_token_ownership,
    require_ownership_permission,
    require_permission_with_key,
    user_can_access_printer,
)
from backend.app.core.config import settings
from backend.app.core.database import DB_SESSION
from backend.app.core.permissions import Permission
from backend.app.core.row_visibility import RowVisibility, require_archive_source, resolve_row_visibility
from backend.app.models.archive import PrintArchive
from backend.app.models.print_log import RUN_OUTCOME_UNKNOWN, PrintLogEntry as PrintLogEntry
from backend.app.models.printer import Printer
from backend.app.models.project import Project
from backend.app.models.user import User
from backend.app.schemas.archive import (
    ArchiveEnergyHistoryPoint,
    ArchiveResponse,
    ArchiveSlim,
    ArchiveStats,
    ArchiveUpdate,
    OutcomeConfirmation,
)
from backend.app.schemas.print_log import PrintLogResponse
from backend.app.schemas.slicer import SliceRequest
from backend.app.services.archive import ArchiveDeletionConflict, ArchiveService, ThreeMFParser
from backend.app.services.archive_cost_recalculation import (
    mirror_inherited_cost,
    one_print_cost,
    projected_print_runs,
    recalculate_archive_costs,
)
from backend.app.services.archive_plate_estimates import read_archive_plate_estimates
from backend.app.services.archive_scope import (
    archive_printed_on,
    archive_printer_conditions as _archive_printer_conditions,
    archive_status_in_scope,
    archive_visibility_conditions as _archive_history_conditions,
    ensure_archive_visible as _ensure_archive_history_visible,
    ensure_current_archive_visible as _ensure_archive_visible,
    ensure_whole_archive_visible,
    whole_archive_conditions,
)
from backend.app.services.slice_formats import (
    is_server_sliceable_filename,
    unsliceable_detail,
)
from backend.app.services.slicer_mixed_recipes import mixed_recipe_metadata
from backend.app.utils.archive_budget import (
    MAX_TIMELAPSE_UPLOAD_BYTES,
    ArchiveBudgetError,
    read_json_member,
    read_upload_limited,
)
from backend.app.utils.http import build_content_disposition
from backend.app.utils.local_time import calendar_bounds, parse_calendar_bound
from backend.app.utils.safe_path import assert_under, safe_join_under
from backend.app.utils.threemf_tools import (
    extract_embedded_presets_from_3mf,
    extract_nozzle_mapping_from_3mf,
    extract_project_filaments_from_3mf,
    extract_source_filament_slots,
    extract_support_filament_slots_from_3mf,
    model_plate_names_and_objects,
    names_carry_gcode,
    preview_build_volume,
    slice_filament_is_used,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/archives", tags=["archives"])
router.include_router(archive_merges.router)
router.include_router(archive_neutral_closure.router)


@router.post("/{archive_id}/runs/{run_id}/outcome")
@router.post("/{archive_id}/outcome")
async def confirm_production_outcome(
    archive_id: int,
    outcome: OutcomeConfirmation,
    run_id: int | None = None,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_UPDATE_ALL, Permission.ARCHIVES_UPDATE_OWN, include_api_key=True
        )
    ),
):
    """Inspect or correct the current run with normal ownership and printer scopes."""
    from backend.app.api.routes.archives_runs import confirm_production_outcome as confirm

    return await confirm(archive_id, outcome, run_id, db, auth_result)


@router.get("/outcome-link/{token}/{verdict}")
async def production_outcome_link_page(
    request: Request,
    token: str,
    verdict: str,
    db: AsyncSession = DB_SESSION,
):
    """Read-only landing page; unfurlers never record an inspection through GET."""
    from backend.app.api.routes.archives_runs import production_outcome_link_page as confirm

    return await confirm(request, token, verdict, db)


@router.post("/outcome-link/{token}/{verdict}")
async def confirm_production_outcome_link(
    request: Request,
    token: str,
    verdict: str,
    db: AsyncSession = DB_SESSION,
):
    """An expiring capability can answer just this run, once, with no other authority."""
    from backend.app.api.routes.archives_runs import confirm_production_outcome_link as confirm

    return await confirm(request, token, verdict, db)


def _safe_filename(filename: str) -> str:
    """Extract basename from a client-supplied filename, preventing path traversal.

    Normalizes backslashes (Windows paths) before extracting so that
    '..\\\\..\\\\evil.3mf' is correctly stripped to 'evil.3mf' on Linux.
    """
    return Path(filename.replace("\\", "/")).name


_TIMELAPSE_FILENAME_TS_RE = _re.compile(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})")
_DEFAULT_TIMELAPSE_OFFSETS_HOURS: tuple[int, ...] = (0, 8, -8, 7, -7, 1, -1)
_DEFAULT_TIMELAPSE_TOLERANCE = timedelta(hours=4)
_DEFAULT_TIMELAPSE_AMBIGUITY_MARGIN = timedelta(minutes=15)


def _match_timelapse_by_timestamp(
    video_files: list[dict],
    archive_start: datetime | None,
    *,
    tolerance: timedelta = _DEFAULT_TIMELAPSE_TOLERANCE,
    ambiguity_margin: timedelta = _DEFAULT_TIMELAPSE_AMBIGUITY_MARGIN,
    offsets_hours: tuple[int, ...] = _DEFAULT_TIMELAPSE_OFFSETS_HOURS,
) -> tuple[dict | None, timedelta | None]:
    """Pick the timelapse whose filename timestamp best matches the print start time.

    Bambu timelapse filenames embed the printer-local START time (e.g.
    "video_2026-05-08_09-41-29.mp4"). The printer's clock may be offset from the
    server's — especially in LAN-Only mode where NTP is unreachable — so we try a
    small set of common UTC offsets and keep the (video, offset) pair with the
    smallest absolute distance from archive_start. We deliberately do NOT consider
    archive_end here: the filename is start time, not end time, so comparing it to
    completion is not a real signal (Strategy 3 handles end via file mtime).

    Because the offset list densely covers a wide span, an unrelated video's
    filename can coincidentally land near a later print's start at some offset.
    To avoid that false positive, we require the best (video, offset) pair to
    beat the next-best pair *from a different video* by at least `ambiguity_margin`.
    When the top two candidates from different videos are too close to call,
    we return None and let the caller fall back to manual selection.
    """
    if archive_start is None:
        return None, None

    # (diff, video) for every (video, offset) pair within tolerance.
    candidates: list[tuple[timedelta, dict]] = []

    for f in video_files:
        fname = f.get("name", "")
        m = _TIMELAPSE_FILENAME_TS_RE.search(fname)
        if not m:
            continue
        try:
            file_time = datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S")
        except ValueError:
            continue

        for hour_offset in offsets_hours:
            adjusted = file_time - timedelta(hours=hour_offset)
            diff = abs(adjusted - archive_start)
            if diff <= tolerance:
                candidates.append((diff, f))

    if not candidates:
        return None, None

    candidates.sort(key=lambda c: c[0])
    best_diff, best_video = candidates[0]
    best_name = best_video.get("name")

    for diff, video in candidates[1:]:
        if video.get("name") != best_name and (diff - best_diff) < ambiguity_margin:
            # Another video matches almost as well — refuse to auto-pick.
            return None, None

    return best_video, best_diff


def _archive_visibility_conditions(access: OwnershipAccess) -> tuple[ColumnElement[bool], ...]:
    conditions = _archive_printer_conditions(access)
    if access.can_access_all:
        return conditions
    owner = PrintArchive.created_by_id == access.user.id if access.user is not None else false()
    return (*conditions, owner)


async def _validate_archive_printer_target(db: AsyncSession, printer_id: int | None, access: OwnershipAccess) -> None:
    if printer_id is None:
        return
    visibility = await resolve_row_visibility(db, access.user, access.api_key)
    if not visibility.allows_printer(printer_id):
        raise HTTPException(404, "Printer not found")
    if await db.get(Printer, printer_id) is None:
        raise HTTPException(400, "Printer not found")


def _validate_user_filter_permission(current_user: User | None, created_by_id: int | None):
    """Raise 403 if created_by_id filter is used without stats:filter_by_user permission."""
    if created_by_id is None or current_user is None:
        return
    if current_user.is_admin:
        return
    if not current_user.has_permission(Permission.STATS_FILTER_BY_USER.value):
        raise HTTPException(status_code=403, detail="Permission stats:filter_by_user required")


def _apply_user_filter(conditions: list, created_by_id: int | None):
    """Append created_by_id filter to conditions list if specified."""
    if created_by_id is not None:
        if created_by_id == -1:
            conditions.append(PrintArchive.created_by_id.is_(None))
        else:
            conditions.append(PrintArchive.created_by_id == created_by_id)


def _apply_run_user_filter(conditions: list, created_by_id: int | None):
    """Append created_by_id filter scoped to PrintLogEntry rows."""
    from backend.app.models.print_log import PrintLogEntry

    if created_by_id is not None:
        if created_by_id == -1:
            conditions.append(PrintLogEntry.created_by_id.is_(None))
        else:
            conditions.append(PrintLogEntry.created_by_id == created_by_id)


def _printer_scope_condition(printer_id_column, user: User | None):
    """Return the SQL visibility condition for a user's printer scope."""
    allowed_printer_ids = allowed_printer_ids_for_user(user)
    if allowed_printer_ids is None:
        return None
    return or_(printer_id_column.is_(None), printer_id_column.in_(allowed_printer_ids))


def _as_utc(value: datetime) -> datetime:
    """Treat stored naive timestamps as UTC for dashboard bucketing."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _energy_bucket_start(value: datetime, bucket: str) -> datetime:
    utc_value = _as_utc(value)
    if bucket == "day":
        return utc_value.replace(hour=0, minute=0, second=0, microsecond=0)
    return utc_value.replace(minute=0, second=0, microsecond=0)


async def _energy_history_points(
    db: AsyncSession,
    *,
    dt_from: datetime | None,
    dt_to: datetime | None,
    bucket: str,
    energy_cost_per_kwh: float,
    user: User | None,
    can_read_all: bool,
) -> list[ArchiveEnergyHistoryPoint]:
    from backend.app.models.smart_plug import SmartPlug
    from backend.app.models.smart_plug_energy_snapshot import SmartPlugEnergySnapshot

    plug_query = select(SmartPlug.id)
    if user is not None and not can_read_all:
        scope_condition = _printer_scope_condition(SmartPlug.printer_id, user)
        if scope_condition is not None:
            plug_query = plug_query.where(scope_condition)

    plug_ids_result = await db.execute(plug_query)
    plug_ids = [row[0] for row in plug_ids_result.all()]
    if not plug_ids:
        return []

    buckets: dict[datetime, dict[str, float | int]] = {}
    for plug_id in plug_ids:
        samples: list[tuple[datetime, float]] = []
        if dt_from is not None:
            baseline_result = await db.execute(
                select(SmartPlugEnergySnapshot.recorded_at, SmartPlugEnergySnapshot.lifetime_kwh)
                .where(
                    SmartPlugEnergySnapshot.plug_id == plug_id,
                    SmartPlugEnergySnapshot.recorded_at <= dt_from,
                )
                .order_by(SmartPlugEnergySnapshot.recorded_at.desc())
                .limit(1)
            )
            baseline = baseline_result.one_or_none()
            if baseline is not None:
                samples.append((baseline.recorded_at, float(baseline.lifetime_kwh)))

        range_conditions = [SmartPlugEnergySnapshot.plug_id == plug_id]
        if dt_from is not None:
            range_conditions.append(SmartPlugEnergySnapshot.recorded_at > dt_from)
        if dt_to is not None:
            range_conditions.append(SmartPlugEnergySnapshot.recorded_at <= dt_to)
        rows_result = await db.execute(
            select(SmartPlugEnergySnapshot.recorded_at, SmartPlugEnergySnapshot.lifetime_kwh)
            .where(*range_conditions)
            .order_by(SmartPlugEnergySnapshot.recorded_at.asc())
        )
        samples.extend((row.recorded_at, float(row.lifetime_kwh)) for row in rows_result.all())
        if len(samples) < 2:
            continue

        previous_kwh = samples[0][1]
        for recorded_at, lifetime_kwh in samples[1:]:
            delta = max(0.0, lifetime_kwh - previous_kwh)
            if delta > 0:
                bucket_start = _energy_bucket_start(recorded_at, bucket)
                current = buckets.setdefault(bucket_start, {"energy_kwh": 0.0, "sample_count": 0})
                current["energy_kwh"] = float(current["energy_kwh"]) + delta
                current["sample_count"] = int(current["sample_count"]) + 1
            previous_kwh = lifetime_kwh

    return [
        ArchiveEnergyHistoryPoint(
            bucket_start=bucket_start,
            energy_kwh=round(float(values["energy_kwh"]), 3),
            energy_cost=round(float(values["energy_kwh"]) * energy_cost_per_kwh, 3),
            sample_count=int(values["sample_count"]),
        )
        for bucket_start, values in sorted(buckets.items(), key=lambda item: item[0])
    ]


def _rescan_archive_metadata(archive: PrintArchive) -> None:
    file_path = safe_join_under(settings.base_dir, archive.file_path)
    if not file_path.is_file():
        raise FileNotFoundError
    metadata = ThreeMFParser(file_path, plate_number=archive.plate_id).parse()
    archive.plate_estimates = read_archive_plate_estimates(settings.base_dir, archive.file_path)
    fields = "filament_type filament_color print_time_seconds filament_used_grams layer_height nozzle_diameter"
    fields += " bed_temperature bed_type nozzle_temperature makerworld_url designer"
    for field in fields.split():
        if metadata.get(field) is not None:
            setattr(archive, field, metadata[field])


@router.get("/", response_model=list[ArchiveResponse])
async def list_archives(
    printer_id: int | None = None,
    project_id: int | None = None,
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    tz: str | None = Query(None, max_length=100),
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """List archived prints."""
    visible = _archive_history_conditions(auth_result)
    if printer_id:
        if auth_result.printer_ids is not None and not auth_result.allows_printer(printer_id):
            return []
        visible = (*visible, archive_printed_on(printer_id))
    service = ArchiveService(db)
    archives = await service.list_archives(
        project_id=project_id,
        date_from=date_from,
        date_to=date_to,
        tz=tz,
        limit=limit,
        offset=offset,
        visible=visible,
    )

    duplicate_hashes, duplicate_name_hash_pairs = await service.get_duplicate_hashes_and_names(visible)

    duplicate_hashes_in_page = {
        a.content_hash for a in archives if a.content_hash and a.content_hash in duplicate_hashes
    }
    duplicate_name_hash_keys_in_page = {
        (a.print_name.lower(), a.content_hash)
        for a in archives
        if a.print_name and a.content_hash and (a.print_name.lower(), a.content_hash) in duplicate_name_hash_pairs
    }

    duplicate_meta_by_archive_id: dict[int, tuple[int, int, int]] = {}

    if duplicate_hashes_in_page or duplicate_name_hash_keys_in_page:
        duplicate_group_conditions = []
        if duplicate_hashes_in_page:
            duplicate_group_conditions.append(PrintArchive.content_hash.in_(duplicate_hashes_in_page))
        if duplicate_name_hash_keys_in_page:
            name_hash_conditions = [
                and_(func.lower(PrintArchive.print_name) == name, PrintArchive.content_hash == hash_)
                for name, hash_ in duplicate_name_hash_keys_in_page
            ]
            duplicate_group_conditions.extend(name_hash_conditions)

        duplicate_group_rows = await db.execute(
            select(
                PrintArchive.id,
                PrintArchive.created_at,
                PrintArchive.content_hash,
                func.lower(PrintArchive.print_name).label("print_name_lower"),
            ).where(or_(*duplicate_group_conditions), PrintArchive.deleted_at.is_(None), *visible)
        )

        duplicate_groups_by_hash: dict[str, list[tuple[int, datetime]]] = defaultdict(list)
        duplicate_groups_by_name_hash: dict[tuple[str, str], list[tuple[int, datetime]]] = defaultdict(list)

        for archive_id, created_at, content_hash, print_name_lower in duplicate_group_rows.all():
            if content_hash and content_hash in duplicate_hashes_in_page:
                duplicate_groups_by_hash[content_hash].append((archive_id, created_at))
            if (
                print_name_lower
                and content_hash
                and (print_name_lower, content_hash) in duplicate_name_hash_keys_in_page
            ):
                duplicate_groups_by_name_hash[(print_name_lower, content_hash)].append((archive_id, created_at))

        for group in duplicate_groups_by_hash.values():
            if len(group) < 2:
                continue
            group.sort(key=lambda x: x[1])
            original_id = group[0][0]
            duplicate_count = len(group) - 1
            for sequence, (archive_id, _) in enumerate(group):
                duplicate_meta_by_archive_id[archive_id] = (sequence, original_id, duplicate_count)

        # Keep hash-based grouping precedence; name/hash groups only fill missing items.
        for group in duplicate_groups_by_name_hash.values():
            if len(group) < 2:
                continue
            group.sort(key=lambda x: x[1])
            original_id = group[0][0]
            duplicate_count = len(group) - 1
            for sequence, (archive_id, _) in enumerate(group):
                duplicate_meta_by_archive_id.setdefault(archive_id, (sequence, original_id, duplicate_count))

    run_aggregates = await _load_run_aggregates(db, [a.id for a in archives], auth_result)

    # Build response with duplicate sequence and original archive ID pre-computed
    result = []
    for a in archives:
        has_hash_dup = a.content_hash in duplicate_hashes if a.content_hash else False
        has_name_dup = (
            bool(a.print_name and a.content_hash)
            and (a.print_name.lower(), a.content_hash) in duplicate_name_hash_pairs
        )
        has_duplicate = has_hash_dup or has_name_dup

        # Pre-compute duplicate sequence and original archive ID
        duplicate_sequence = 0
        original_archive_id: int | None = None
        duplicate_count = 1 if has_duplicate else 0

        if has_duplicate and a.id in duplicate_meta_by_archive_id:
            duplicate_sequence, original_archive_id, duplicate_count = duplicate_meta_by_archive_id[a.id]

        result.append(
            archive_to_response(
                a,
                duplicate_count=duplicate_count,
                duplicate_sequence=duplicate_sequence,
                original_archive_id=original_archive_id,
                run_aggregate=run_aggregates.get(a.id),
            )
        )
    return result


@router.get("/no-3mf-warning")
async def no_3mf_warning(
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Whether to nudge the user about install step 4 ("Store sent files on
    external storage"). True iff any archive in the last 30 days was created
    via the no-3MF fallback path — that's the deterministic symptom of the
    slicer-side variant of the setting being off.

    Complements the connection-diagnostic ``external_storage`` check, which
    only catches the printer-side variant of the setting. On older slicers
    where the toggle lives only in BambuStudio, the printer never reports it
    and the diagnostic passes — this endpoint surfaces the symptom instead.

    Dismissal is handled client-side via localStorage (one-shot): once the
    user has been told, no further nudge until they clear browser storage.
    The backend stays stateless.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    conditions = [
        PrintArchive.created_at >= cutoff,
        PrintArchive.deleted_at.is_(None),
        PrintArchive.extra_data.isnot(None),
    ]
    conditions.extend(_archive_visibility_conditions(auth_result))
    result = await db.execute(select(PrintArchive.extra_data).where(*conditions))
    for (extra_data,) in result.all():
        if extra_data and extra_data.get("no_3mf_available"):
            return {"has_fallback": True}
    return {"has_fallback": False}


@router.get("/slim", response_model=list[ArchiveSlim])
async def list_archives_slim(
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    tz: str | None = Query(None, max_length=100),
    created_by_id: int | None = Query(None, description="Filter by user who created the print (-1 for no user)"),
    limit: int = Query(default=10000, le=50000),
    offset: int = 0,
    db: AsyncSession = DB_SESSION,
    auth_result: tuple[User | None, bool] = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
        )
    ),
):
    """Per-event listing for stats/dashboard widgets.

    Reads from print_log_entries so reprints contribute each run and
    orphaned events (archive deleted, log row survived via ON DELETE
    SET NULL) still aggregate consistently with Quick Stats. The sliced
    print_time_seconds is joined from the archive when available; for
    orphan events it is null and downstream widgets fall back to the
    measured duration_seconds.
    """
    from backend.app.models.print_log import PrintLogEntry

    current_user, can_read_all = auth_result
    _validate_user_filter_permission(current_user, created_by_id)
    # Callers without ARCHIVES_READ_ALL can only see their own runs — pin
    # the filter unconditionally so a caller-supplied ?created_by_id=
    # can't widen the listing past their own scope. The existing
    # _validate_user_filter_permission rejects ?created_by_id= without
    # STATS_FILTER_BY_USER, so the only way to reach this is owner-self
    # filtering anyway, but pinning here is the fail-closed default.
    if current_user is not None and not can_read_all:
        created_by_id = current_user.id
    filters = []
    dt_from, dt_to = calendar_bounds(date_from, date_to, tz)
    if dt_from is not None:
        filters.append(PrintLogEntry.created_at >= dt_from)
    if dt_to is not None:
        filters.append(PrintLogEntry.created_at <= dt_to)
    _apply_run_user_filter(filters, created_by_id)
    printer_scope = _printer_scope_condition(PrintLogEntry.printer_id, current_user)
    if printer_scope is not None:
        filters.append(printer_scope)

    query = (
        select(
            PrintLogEntry.printer_id,
            PrintLogEntry.print_name,
            PrintArchive.print_time_seconds,
            PrintLogEntry.started_at,
            PrintLogEntry.completed_at,
            PrintLogEntry.duration_seconds,
            PrintLogEntry.filament_used_grams,
            PrintLogEntry.filament_type,
            PrintLogEntry.filament_color,
            PrintLogEntry.status,
            PrintLogEntry.cost,
            PrintLogEntry.energy_kwh,
            PrintLogEntry.energy_cost,
            PrintLogEntry.created_at,
        )
        .outerjoin(PrintArchive, PrintArchive.id == PrintLogEntry.archive_id)
        .where(*filters)
        .order_by(PrintLogEntry.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await db.execute(query)
    rows = result.all()

    return [
        {
            "printer_id": r.printer_id,
            "print_name": r.print_name,
            "print_time_seconds": r.print_time_seconds,
            "actual_time_seconds": (
                # Measured elapsed time for every status (#1390): failed /
                # cancelled prints still ran for some duration, and Quick
                # Stats already counts that. Widgets that fall back to
                # print_time_seconds (slicer estimate) for non-completed
                # events would diverge from Quick Stats — so expose the
                # measured value here unconditionally.
                #
                # Trust an explicit 0 from reconnect reconciliation instead of
                # recomputing the multi-day disconnect gap from timestamps.
                r.duration_seconds
                if r.duration_seconds is not None
                else (
                    int((r.completed_at - r.started_at).total_seconds())
                    if r.started_at and r.completed_at and (r.completed_at - r.started_at).total_seconds() > 0
                    else None
                )
            ),
            "filament_used_grams": r.filament_used_grams,
            "filament_type": r.filament_type,
            "filament_color": r.filament_color,
            "status": r.status,
            "started_at": r.started_at,
            "completed_at": r.completed_at,
            "cost": r.cost,
            "energy_kwh": r.energy_kwh,
            "energy_cost": r.energy_cost,
            "quantity": 1,
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.get("/energy-history", response_model=list[ArchiveEnergyHistoryPoint])
async def get_archive_energy_history(
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    tz: str | None = Query(None, max_length=100),
    bucket: str = Query("hour", pattern="^(hour|day)$"),
    db: AsyncSession = DB_SESSION,
    auth_result: tuple[User | None, bool] = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
        )
    ),
):
    """Return smart-plug history buckets with costs from the existing energy price setting."""
    from backend.app.api.routes.settings import get_setting

    current_user, can_read_all = auth_result
    if current_user is not None and not can_read_all:
        return []
    dt_from, dt_to = calendar_bounds(date_from, date_to, tz)
    energy_cost_per_kwh_str = await get_setting(db, "energy_cost_per_kwh")
    energy_cost_per_kwh = float(energy_cost_per_kwh_str) if energy_cost_per_kwh_str else 0.15
    return await _energy_history_points(
        db,
        dt_from=dt_from,
        dt_to=dt_to,
        bucket=bucket,
        energy_cost_per_kwh=energy_cost_per_kwh,
        user=current_user,
        can_read_all=can_read_all,
    )


@router.get("/search", response_model=list[ArchiveResponse])
async def search_archives(
    q: str = Query(..., min_length=2, description="Search query"),
    printer_id: int | None = None,
    project_id: int | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = DB_SESSION,
    auth_result: tuple[User | None, bool] = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
        )
    ),
):
    """Full-text search across archives.

    Searches print_name, filename, tags, notes, designer, and filament_type fields.
    Supports partial matches with wildcards (e.g., 'vor*' matches 'voron').
    """
    from sqlalchemy import text
    from sqlalchemy.orm import selectinload

    from backend.app.core.db_dialect import is_sqlite

    user, can_read_all = auth_result
    access = OwnershipAccess(user, can_read_all)
    if printer_id and not access.allows_printer(printer_id):
        return []
    filters = list(_archive_history_conditions(access))
    if printer_id:
        filters.append(archive_printed_on(printer_id))
    if project_id:
        filters.append(PrintArchive.project_id == project_id)
    if status:
        filters.append(archive_status_in_scope(access) == status)
    search_term = q.strip()

    # Build dialect-specific full-text search query
    if is_sqlite():
        # SQLite FTS5: wildcard suffix for partial matches
        if not search_term.endswith("*"):
            search_term = f"{search_term}*"
        fts_query = text("""
            SELECT rowid FROM archive_fts
            WHERE archive_fts MATCH :search_term
            ORDER BY rank
            LIMIT :limit OFFSET :offset
        """)
    else:
        # PostgreSQL: tsvector + plainto_tsquery with prefix matching
        fts_query = text("""
            SELECT id FROM print_archives
            WHERE to_tsvector('simple',
                COALESCE(print_name, '') || ' ' ||
                COALESCE(filename, '') || ' ' ||
                COALESCE(tags, '') || ' ' ||
                COALESCE(notes, '') || ' ' ||
                COALESCE(designer, '') || ' ' ||
                COALESCE(filament_type, '')
            ) @@ to_tsquery('simple', :search_term)
            LIMIT :limit OFFSET :offset
        """)
        # Convert "benchy" to "benchy:*" for prefix matching in tsquery
        search_term = " & ".join(f"{word}:*" for word in search_term.split() if word)

    try:
        result = await db.execute(fts_query, {"search_term": search_term, "limit": limit + 100, "offset": 0})
        matched_ids = [row[0] for row in result.fetchall()]
    except Exception as e:
        logger.warning("FTS search failed, falling back to LIKE search: %s", e)
        # Fallback to LIKE search if FTS fails
        like_pattern = f"%{q}%"
        query = (
            select(PrintArchive)
            .options(selectinload(PrintArchive.project))
            .where(
                (
                    (PrintArchive.print_name.ilike(like_pattern))
                    | (PrintArchive.filename.ilike(like_pattern))
                    | (PrintArchive.tags.ilike(like_pattern))
                    | (PrintArchive.notes.ilike(like_pattern))
                    | (PrintArchive.designer.ilike(like_pattern))
                    | (PrintArchive.filament_type.ilike(like_pattern))
                ),
                PrintArchive.deleted_at.is_(None),
            )
            .order_by(PrintArchive.created_at.desc())
        )

        query = query.where(*filters)
        query = query.limit(limit).offset(offset)
        result = await db.execute(query)
        archives = result.scalars().all()
        # Load run aggregates so multi-run archives' time/accuracy badge is
        # suppressed consistently with the main list endpoint (#1608).
        run_aggregates = await _load_run_aggregates(db, [a.id for a in archives], access)
        return [archive_to_response(a, run_aggregate=run_aggregates.get(a.id)) for a in archives]

    if not matched_ids:
        return []

    # Fetch full archive records for matched IDs (excluding soft-deleted, #1343)
    query = (
        select(PrintArchive)
        .options(selectinload(PrintArchive.project))
        .where(PrintArchive.id.in_(matched_ids), PrintArchive.deleted_at.is_(None))
    )
    query = query.where(*filters)

    result = await db.execute(query)
    archives_dict = {a.id: a for a in result.scalars().all()}

    # Preserve FTS ranking order and apply pagination
    ordered_archives = [archives_dict[id] for id in matched_ids if id in archives_dict]
    paginated = ordered_archives[offset : offset + limit]

    # Load run aggregates so multi-run archives' time/accuracy badge is
    # suppressed consistently with the main list endpoint (#1608).
    run_aggregates = await _load_run_aggregates(db, [a.id for a in paginated], access)
    return [archive_to_response(a, run_aggregate=run_aggregates.get(a.id)) for a in paginated]


@router.post("/search/rebuild-index")
async def rebuild_search_index(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.ARCHIVES_UPDATE_ALL),
):
    """Rebuild the full-text search index from existing archives.

    Use this if search results seem incomplete or incorrect.
    """
    from sqlalchemy import text

    from backend.app.core.db_dialect import is_sqlite

    try:
        if is_sqlite():
            # SQLite: rebuild FTS5 virtual table
            await db.execute(text("DELETE FROM archive_fts"))
            await db.execute(
                text("""
                INSERT INTO archive_fts(rowid, print_name, filename, tags, notes, designer, filament_type)
                SELECT id, print_name, filename, tags, notes, designer, filament_type
                FROM print_archives
            """)
            )
            await db.commit()

            result = await db.execute(text("SELECT COUNT(*) FROM archive_fts"))
            count = result.scalar() or 0
        else:
            # PostgreSQL: GIN index is auto-maintained, just reindex
            await db.execute(text("REINDEX INDEX idx_archives_fulltext"))
            await db.commit()

            result = await db.execute(text("SELECT COUNT(*) FROM print_archives"))
            count = result.scalar() or 0

        return {"message": f"Search index rebuilt with {count} entries"}
    except Exception as e:
        logger.error("Failed to rebuild search index: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to rebuild index: {str(e)}")


@router.get("/analysis/failures")
async def analyze_failures(
    days: int | None = None,
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    tz: str | None = Query(None, max_length=100),
    all_time: bool = False,
    printer_id: int | None = None,
    project_id: int | None = None,
    created_by_id: int | None = Query(None, description="Filter by user who created the print (-1 for no user)"),
    db: AsyncSession = DB_SESSION,
    auth_result: tuple[User | None, bool] = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
        )
    ),
):
    """Return failure totals, breakdowns, recent failures and a weekly trend."""
    current_user, can_read_all = auth_result
    _validate_user_filter_permission(current_user, created_by_id)
    # Callers without ARCHIVES_READ_ALL are scoped to their own runs (#2).
    if current_user is not None and not can_read_all:
        created_by_id = current_user.id

    from backend.app.services.failure_analysis import FailureAnalysisService

    service = FailureAnalysisService(db)
    return await service.analyze_failures(
        days=days,
        date_from=date_from,
        date_to=date_to,
        tz=tz,
        all_time=all_time,
        printer_id=printer_id,
        project_id=project_id,
        created_by_id=created_by_id,
        allowed_printer_ids=allowed_printer_ids_for_user(current_user),
    )


@router.get("/compare")
async def compare_archives(
    archive_ids: str = Query(..., description="Comma-separated archive IDs (2-5)"),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Compare multiple archives side by side.

    Compares print settings, filament usage, and print times.
    Also analyzes correlation between settings and success/failure.

    Args:
        archive_ids: Comma-separated list of 2-5 archive IDs to compare
    """
    from backend.app.services.archive_comparison import ArchiveComparisonService

    # Parse and validate archive IDs
    try:
        ids = [int(id.strip()) for id in archive_ids.split(",")]
    except ValueError:
        raise HTTPException(400, "Invalid archive IDs format")

    if len(ids) < 2:
        raise HTTPException(400, "At least 2 archives required for comparison")
    if len(ids) > 5:
        raise HTTPException(400, "Maximum 5 archives can be compared at once")

    # Verify the caller is allowed to see every archive in the comparison.
    # This also applies printer scope for ARCHIVES_READ_ALL callers.
    existing = await db.execute(select(PrintArchive).where(PrintArchive.id.in_(ids)))
    archives_by_id = {archive.id: archive for archive in existing.scalars().all()}
    for archive_id in ids:
        _ensure_archive_visible(archives_by_id.get(archive_id), auth_result)

    service = ArchiveComparisonService(db)
    try:
        return await service.compare_archives(ids)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/export")
async def export_archives(
    format: str = Query("csv", description="Export format: csv or xlsx"),
    fields: str | None = Query(None, description="Comma-separated field names"),
    printer_id: int | None = None,
    project_id: int | None = None,
    status: str | None = None,
    date_from: str | None = Query(None, description="Start date (ISO format)"),
    date_to: str | None = Query(None, description="End date (ISO format)"),
    tz: str | None = Query(None, max_length=100),
    search: str | None = None,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Export runs and legacy archives to CSV or Excel."""
    from backend.app.services.export import ExportService

    if format not in ("csv", "xlsx"):
        raise HTTPException(400, "Format must be 'csv' or 'xlsx'")

    field_list = None
    if fields:
        field_list = [f.strip() for f in fields.split(",")]

    date_from_dt = None
    date_to_dt = None
    if date_from:
        try:
            date_from_dt = parse_calendar_bound(date_from, tz)
        except ValueError:
            raise HTTPException(400, "Invalid date_from format")
    if date_to:
        try:
            date_to_dt = parse_calendar_bound(date_to, tz, end=True)
        except ValueError:
            raise HTTPException(400, "Invalid date_to format")

    service = ExportService(db)
    try:
        file_bytes, filename, content_type = await service.export_archives(
            format=format,
            fields=field_list,
            printer_id=printer_id,
            project_id=project_id,
            status=status,
            date_from=date_from_dt,
            date_to=date_to_dt,
            search=search,
            access=auth_result,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except ImportError as e:
        raise HTTPException(500, str(e))

    return StreamingResponse(
        io.BytesIO(file_bytes),
        media_type=content_type,
        headers={"Content-Disposition": build_content_disposition(filename)},
    )


@router.get("/stats/export")
async def export_stats(
    format: str = Query("csv", description="Export format: csv or xlsx"),
    days: int = 30,
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    tz: str | None = Query(None, max_length=100),
    all_time: bool = False,
    printer_id: int | None = None,
    project_id: int | None = None,
    created_by_id: int | None = Query(None, description="Filter by user who created the print (-1 for no user)"),
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.STATS_READ)),
):
    """Export statistics summary to CSV or Excel format."""
    visibility = await resolve_row_visibility(db, access.user, access.api_key)
    _validate_user_filter_permission(visibility.user, created_by_id)

    from backend.app.services.export import ExportService

    if format not in ("csv", "xlsx"):
        raise HTTPException(400, "Format must be 'csv' or 'xlsx'")

    service = ExportService(db)
    try:
        file_bytes, filename, content_type = await service.export_stats(
            format=format,
            days=days,
            date_from=date_from,
            date_to=date_to,
            tz=tz,
            all_time=all_time,
            printer_id=printer_id,
            project_id=project_id,
            created_by_id=created_by_id,
            allowed_printer_ids=visibility.printer_ids,
            include_unassigned=visibility.api_key is None or visibility.api_key.printer_ids is None,
        )
    except ImportError as e:
        raise HTTPException(500, str(e))

    return StreamingResponse(
        io.BytesIO(file_bytes),
        media_type=content_type,
        headers={"Content-Disposition": build_content_disposition(filename)},
    )


@router.get("/stats", response_model=ArchiveStats)
async def get_archive_stats(
    date_from: date | None = Query(None, description="Start date (inclusive), YYYY-MM-DD"),
    date_to: date | None = Query(None, description="End date (inclusive), YYYY-MM-DD"),
    tz: str | None = Query(None, max_length=100),
    created_by_id: int | None = Query(None, description="Filter by user who created the print (-1 for no user)"),
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.STATS_READ)),
):
    """Get statistics across all archives.

    Stats aggregate over PrintLogEntry (one row per print event), not over
    PrintArchive (one row per file). A reprint contributes a new PrintLogEntry
    so its filament/cost/time/energy add to the totals instead of overwriting
    the source archive's first-run values (#1378).
    """
    visibility = await resolve_row_visibility(db, access.user, access.api_key)
    _validate_user_filter_permission(visibility.user, created_by_id)

    base_conditions = []
    dt_from, dt_to = calendar_bounds(date_from, date_to, tz)
    if dt_from is not None:
        base_conditions.append(PrintLogEntry.created_at >= dt_from)
    if dt_to is not None:
        base_conditions.append(PrintLogEntry.created_at <= dt_to)
    _apply_run_user_filter(base_conditions, created_by_id)
    base_conditions.extend(visibility.printer_criteria(PrintLogEntry.printer_id))

    quality = (
        await db.execute(
            select(
                func.coalesce(func.sum(PrintLogEntry.good_quantity), 0),
                func.coalesce(func.sum(PrintLogEntry.reject_quantity), 0),
                func.count(PrintLogEntry.id).filter(
                    PrintLogEntry.confirm_requested.is_(True), PrintLogEntry.good_quantity.is_(None)
                ),
            ).where(PrintLogEntry.status == "completed", *base_conditions)
        )
    ).one()
    good_parts, rejected_parts, unconfirmed_runs = map(int, quality)

    # Total counts (one row per print event).
    total_result = await db.execute(select(func.count(PrintLogEntry.id)).where(*base_conditions))
    total_prints = total_result.scalar() or 0

    successful_result = await db.execute(
        select(func.count(PrintLogEntry.id)).where(PrintLogEntry.status == "completed", *base_conditions)
    )
    successful_prints = successful_result.scalar() or 0

    failed_result = await db.execute(
        select(func.count(PrintLogEntry.id)).where(PrintLogEntry.status.in_(("failed", "aborted")), *base_conditions)
    )
    failed_prints = failed_result.scalar() or 0

    # User/system-stopped prints — stopped/cancelled/skipped are distinct from
    # quality failures: the user (or the queue) interrupted them, the printer
    # didn't detect a fault. Bucketed separately so the Success Rate gauge
    # divides by completed + failed only (a cancelled print shouldn't drag
    # the gauge down), while still being visible in the breakdown so they
    # don't silently vanish from Total Prints (#1390).
    cancelled_result = await db.execute(
        select(func.count(PrintLogEntry.id)).where(
            PrintLogEntry.status.in_(("stopped", "cancelled", "skipped")), *base_conditions
        )
    )
    cancelled_prints = cancelled_result.scalar() or 0

    # Total elapsed time — PrintLogEntry stores duration_seconds directly so we
    # can sum it server-side. Rows missing duration fall back to the slicer
    # estimate from the archive (joined for that case only).
    time_rows = await db.execute(
        select(
            PrintLogEntry.duration_seconds,
            PrintLogEntry.started_at,
            PrintLogEntry.completed_at,
        ).where(*base_conditions)
    )
    total_seconds = 0
    for duration_seconds, started_at, completed_at in time_rows.all():
        # Trust an explicitly stored duration, including 0. Reconciled aborts
        # store 0 because their real end time is unknown.
        if duration_seconds is not None:
            total_seconds += duration_seconds
        elif started_at and completed_at:
            elapsed = (completed_at - started_at).total_seconds()
            if elapsed > 0:
                total_seconds += int(elapsed)
    total_time = total_seconds / 3600  # Convert to hours

    filament_result = await db.execute(
        select(func.coalesce(func.sum(PrintLogEntry.filament_used_grams), 0)).where(*base_conditions)
    )
    total_filament = filament_result.scalar() or 0

    cost_result = await db.execute(select(func.sum(PrintLogEntry.cost)).where(*base_conditions))
    total_cost = cost_result.scalar() or 0

    # By filament type (split comma-separated values for multi-material prints)
    filament_type_result = await db.execute(
        select(PrintLogEntry.filament_type).where(PrintLogEntry.filament_type.isnot(None), *base_conditions)
    )
    prints_by_filament: dict[str, int] = {}
    for (filament_types,) in filament_type_result.all():
        for ftype in filament_types.split(","):
            ftype = ftype.strip()
            if ftype:
                prints_by_filament[ftype] = prints_by_filament.get(ftype, 0) + 1

    # By printer
    printer_result = await db.execute(
        select(PrintLogEntry.printer_id, func.count(PrintLogEntry.id))
        .where(*base_conditions)
        .group_by(PrintLogEntry.printer_id)
    )
    prints_by_printer = {str(k): v for k, v in printer_result.all()}

    # Time accuracy — compare each completed run's actual duration to the
    # slicer's estimate on the linked archive. Runs without a linked archive
    # (NULL archive_id) or without an estimate are excluded.
    from backend.app.services.archive_plate_estimates import estimate_for_plate

    accuracy_rows = await db.execute(
        select(
            PrintLogEntry.duration_seconds,
            PrintLogEntry.started_at,
            PrintLogEntry.completed_at,
            PrintLogEntry.printer_id,
            PrintArchive.print_time_seconds,
            PrintArchive.plate_estimates,
            PrintLogEntry.plate_id,
        )
        .join(PrintArchive, PrintArchive.id == PrintLogEntry.archive_id)
        .where(
            PrintLogEntry.status == "completed",
            PrintLogEntry.duration_unmeasured.is_not(True),
            *base_conditions,
        )
    )
    # Exclude extreme deviations and runs with no trustworthy plate estimate.
    _ACCURACY_BAND_LO = 50.0
    _ACCURACY_BAND_HI = 200.0
    average_accuracy = None
    accuracy_by_printer: dict[str, float] = {}
    accuracies: list[float] = []
    printer_accuracies: dict[str, list[float]] = {}
    for duration_seconds, started_at, completed_at, run_printer_id, legacy_seconds, plates, plate_id in accuracy_rows:
        estimate_seconds, _ = estimate_for_plate(plates, plate_id, legacy_seconds)
        actual_seconds = duration_seconds
        if not actual_seconds and started_at and completed_at:
            elapsed = (completed_at - started_at).total_seconds()
            actual_seconds = int(elapsed) if elapsed > 0 else None
        if not actual_seconds or not estimate_seconds:
            continue
        accuracy = (estimate_seconds / actual_seconds) * 100
        if accuracy < _ACCURACY_BAND_LO or accuracy > _ACCURACY_BAND_HI:
            continue
        accuracies.append(accuracy)
        printer_key = str(run_printer_id) if run_printer_id else "unknown"
        printer_accuracies.setdefault(printer_key, []).append(accuracy)
    if accuracies:
        average_accuracy = round(sum(accuracies) / len(accuracies), 1)
    for printer_key, accs in printer_accuracies.items():
        accuracy_by_printer[printer_key] = round(sum(accs) / len(accs), 1)

    # Energy totals - check which mode to use
    from backend.app.api.routes.settings import get_setting

    energy_tracking_mode = await get_setting(db, "energy_tracking_mode") or "total"
    energy_cost_per_kwh_str = await get_setting(db, "energy_cost_per_kwh")
    energy_cost_per_kwh = float(energy_cost_per_kwh_str) if energy_cost_per_kwh_str else 0.15

    total_energy_kwh: float = 0.0
    total_energy_cost: float = 0.0
    energy_source: str | None = None
    energy_data_warming_up = False

    if energy_tracking_mode == "total" and not date_from and not date_to:
        # All-time total consumption — read live lifetime counters.
        total_energy_kwh = await _sum_live_plug_totals(db, visibility)
        total_energy_cost = total_energy_kwh * energy_cost_per_kwh
        energy_source = "smart_plug_live"
    elif energy_tracking_mode == "total":
        # Total consumption mode with a date filter (#941): use hourly snapshots
        # to compute per-plug (endpoint - baseline) deltas.
        total_energy_kwh, energy_data_warming_up = await _sum_snapshot_deltas(
            db,
            dt_from=dt_from,
            dt_to=dt_to,
            visibility=visibility,
        )
        total_energy_cost = total_energy_kwh * energy_cost_per_kwh
        energy_source = "smart_plug_snapshots"
    else:
        # Per-print mode: sum the per-run energy column from PrintLogEntry.
        energy_kwh_result = await db.execute(select(func.sum(PrintLogEntry.energy_kwh)).where(*base_conditions))
        total_energy_kwh = energy_kwh_result.scalar() or 0

        energy_cost_result = await db.execute(select(func.sum(PrintLogEntry.energy_cost)).where(*base_conditions))
        total_energy_cost = energy_cost_result.scalar() or 0
        energy_source = "print_logs"

    return ArchiveStats(
        confirmed_good_quantity=good_parts,
        confirmed_reject_quantity=rejected_parts,
        unconfirmed_prints=unconfirmed_runs,
        yield_percent=round(100 * good_parts / (good_parts + rejected_parts), 1)
        if good_parts + rejected_parts
        else None,
        total_prints=total_prints,
        successful_prints=successful_prints,
        failed_prints=failed_prints,
        cancelled_prints=cancelled_prints,
        total_print_time_hours=round(total_time, 1),
        total_filament_grams=round(total_filament, 1),
        total_cost=round(total_cost, 2),
        prints_by_filament_type=prints_by_filament,
        prints_by_printer=prints_by_printer,
        average_time_accuracy=average_accuracy,
        time_accuracy_by_printer=accuracy_by_printer if accuracy_by_printer else None,
        total_energy_kwh=round(total_energy_kwh, 3),
        total_energy_cost=round(total_energy_cost, 3),
        energy_source=energy_source,
        energy_data_warming_up=energy_data_warming_up,
    )


async def _sum_live_plug_totals(db: AsyncSession, visibility: RowVisibility) -> float:
    """Sum the live lifetime counter from every smart plug.

    Used for all-time "total consumption" mode. Only the current value is
    available so this can't be date-filtered — use `_sum_snapshot_deltas` for
    that case.
    """
    from backend.app.api.routes.settings import get_homeassistant_settings
    from backend.app.models.smart_plug import SmartPlug
    from backend.app.services.homeassistant import homeassistant_service
    from backend.app.services.mqtt_relay import mqtt_relay
    from backend.app.services.rest_smart_plug import rest_smart_plug_service
    from backend.app.services.tasmota import tasmota_service

    plugs_result = await db.execute(select(SmartPlug).where(*visibility.printer_criteria(SmartPlug.printer_id)))
    plugs = list(plugs_result.scalars().all())

    ha_settings = await get_homeassistant_settings(db)
    homeassistant_service.configure(ha_settings["ha_url"], ha_settings["ha_token"])

    total = 0.0
    for plug in plugs:
        if plug.plug_type == "tasmota":
            energy = await tasmota_service.get_energy(plug)
            if energy and energy.get("total") is not None:
                total += energy["total"]
        elif plug.plug_type == "homeassistant":
            energy = await homeassistant_service.get_energy(plug)
            if energy and energy.get("total") is not None:
                total += energy["total"]
        elif plug.plug_type == "mqtt":
            # MQTT plugs only expose today's counter, not lifetime.
            mqtt_data = mqtt_relay.smart_plug_service.get_plug_data(plug.id)
            if mqtt_data and mqtt_data.energy is not None:
                total += mqtt_data.energy
        elif plug.plug_type == "rest":
            energy = await rest_smart_plug_service.get_energy(plug)
            if energy and energy.get("today") is not None:
                total += energy["today"]
    return total


async def _sum_snapshot_deltas(
    db: AsyncSession,
    *,
    dt_from: datetime | None,
    dt_to: datetime | None,
    visibility: RowVisibility | None = None,
) -> tuple[float, bool]:
    """Sum per-plug energy consumption over a date range using hourly snapshots.

    For each plug:
      * baseline  = last snapshot at or before `dt_from` (ideal)
                    — if missing, fall back to the earliest snapshot ever
                      recorded for the plug and flag the result as warming up.
      * endpoint  = last snapshot at or before `dt_to` (or most recent overall)
      * delta     = max(0, endpoint - baseline)  — clamp counter resets to 0.

    Returns (total_kwh, warming_up). `warming_up = True` means at least one plug
    had no baseline before `dt_from` (fresh install or fresh upgrade), so the
    result undercounts the beginning of the range.
    """
    from backend.app.models.smart_plug import SmartPlug
    from backend.app.models.smart_plug_energy_snapshot import SmartPlugEnergySnapshot

    scope = visibility.printer_criteria(SmartPlug.printer_id) if visibility is not None else ()
    plug_ids_result = await db.execute(select(SmartPlug.id).where(*scope))
    plug_ids = [row[0] for row in plug_ids_result.all()]
    if not plug_ids:
        return 0.0, False

    total = 0.0
    warming_up = False
    for plug_id in plug_ids:
        baseline: float | None = None
        if dt_from is not None:
            baseline_q = await db.execute(
                select(SmartPlugEnergySnapshot.lifetime_kwh)
                .where(
                    SmartPlugEnergySnapshot.plug_id == plug_id,
                    SmartPlugEnergySnapshot.recorded_at <= dt_from,
                )
                .order_by(SmartPlugEnergySnapshot.recorded_at.desc())
                .limit(1)
            )
            baseline = baseline_q.scalar()
        if baseline is None:
            # No snapshot before range start — fall back to the earliest
            # snapshot ever recorded. Result undercounts the pre-first-snapshot
            # portion of the range; signal that to the frontend.
            earliest_q = await db.execute(
                select(SmartPlugEnergySnapshot.lifetime_kwh)
                .where(SmartPlugEnergySnapshot.plug_id == plug_id)
                .order_by(SmartPlugEnergySnapshot.recorded_at.asc())
                .limit(1)
            )
            baseline = earliest_q.scalar()
            if baseline is None:
                # No snapshots at all for this plug yet.
                warming_up = True
                continue
            warming_up = True

        endpoint_conditions = [SmartPlugEnergySnapshot.plug_id == plug_id]
        if dt_to is not None:
            endpoint_conditions.append(SmartPlugEnergySnapshot.recorded_at <= dt_to)
        endpoint_q = await db.execute(
            select(SmartPlugEnergySnapshot.lifetime_kwh)
            .where(*endpoint_conditions)
            .order_by(SmartPlugEnergySnapshot.recorded_at.desc())
            .limit(1)
        )
        endpoint = endpoint_q.scalar()
        if endpoint is None:
            continue

        total += max(0.0, endpoint - baseline)

    return total, warming_up


@router.get("/tags")
async def get_all_tags(
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """List all unique tags with usage counts.

    Returns a list of tags sorted by count (descending), then by name.
    """
    # Query all archives with non-null tags
    tag_conditions = [PrintArchive.tags.isnot(None), PrintArchive.deleted_at.is_(None)]
    tag_conditions.extend(_archive_visibility_conditions(auth_result))
    result = await db.execute(select(PrintArchive.tags).where(*tag_conditions))
    all_tags_rows = result.all()

    # Count occurrences of each tag
    tag_counts: dict[str, int] = {}
    for (tags_str,) in all_tags_rows:
        if tags_str:
            for tag in tags_str.split(","):
                tag = tag.strip()
                if tag:
                    tag_counts[tag] = tag_counts.get(tag, 0) + 1

    # Convert to list and sort by count (desc), then name (asc)
    tags_list = [{"name": name, "count": count} for name, count in tag_counts.items()]
    tags_list.sort(key=lambda x: (-x["count"], x["name"].lower()))

    return tags_list


@router.put("/tags/{tag_name}")
async def rename_tag(
    tag_name: str,
    request: Request,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Rename a tag across all archives.

    Request body should contain {"new_name": "new tag name"}.
    Returns the count of affected archives.
    """
    body = await request.json()
    new_name = body.get("new_name", "").strip()

    if not new_name:
        raise HTTPException(400, "new_name is required")

    if new_name == tag_name:
        return {"affected": 0}

    # Find all archives containing the old tag
    result = await db.execute(
        select(PrintArchive).where(
            PrintArchive.tags.isnot(None), PrintArchive.deleted_at.is_(None), *whole_archive_conditions(access)
        )
    )
    archives = list(result.scalars().all())

    affected = 0
    for archive in archives:
        if not archive.tags:
            continue
        tags = [t.strip() for t in archive.tags.split(",")]
        if tag_name in tags:
            # Replace old tag with new tag
            new_tags = [new_name if t == tag_name else t for t in tags]
            # Remove duplicates while preserving order
            seen = set()
            unique_tags = []
            for t in new_tags:
                if t not in seen:
                    seen.add(t)
                    unique_tags.append(t)
            archive.tags = ", ".join(unique_tags)
            affected += 1

    await db.commit()
    return {"affected": affected}


@router.delete("/tags/{tag_name}")
async def delete_tag(
    tag_name: str,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Delete a tag from all archives.

    Returns the count of affected archives.
    """
    # Find all archives containing the tag
    result = await db.execute(
        select(PrintArchive).where(
            PrintArchive.tags.isnot(None), PrintArchive.deleted_at.is_(None), *whole_archive_conditions(access)
        )
    )
    archives = list(result.scalars().all())

    affected = 0
    for archive in archives:
        if not archive.tags:
            continue
        tags = [t.strip() for t in archive.tags.split(",")]
        if tag_name in tags:
            # Remove the tag
            new_tags = [t for t in tags if t != tag_name]
            archive.tags = ", ".join(new_tags) if new_tags else None
            affected += 1

    await db.commit()
    return {"affected": affected}


@router.get("/{archive_id}", response_model=ArchiveResponse)
async def get_archive(
    archive_id: int,
    run_id: int | None = Query(None, gt=0),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Get a specific archive."""
    service = ArchiveService(db)
    found = await service.get_archive(archive_id)
    if found is None or found.deleted_at is not None:
        from backend.app.services.archive_merge import resolve_alias

        if (target := await resolve_alias(db, archive_id, auth_result)) is not None:
            found = await service.get_archive(target)
    archive = await _ensure_archive_history_visible(db, found, auth_result)

    # Find duplicates
    makerworld_id = archive.extra_data.get("makerworld_model_id") if archive.extra_data else None
    duplicates = await service.find_duplicates(
        archive_id=archive.id,
        content_hash=archive.content_hash,
        print_name=archive.print_name,
        makerworld_model_id=makerworld_id,
        visible=_archive_history_conditions(auth_result),
    )
    run_aggregates = await _load_run_aggregates(db, [archive.id], auth_result)
    summary = run_aggregates.get(archive.id, {})
    if run_id is not None:
        summary["selected_run"] = await _visible_archive_run(db, archive.id, run_id, auth_result)
    return archive_to_response(archive, duplicates, run_aggregate=summary)


@router.get("/{archive_id}/delete-impact")
async def get_archive_delete_impact(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Pre-flight for the delete-confirm modal (#1734).

    Returns the number of related queue items the user is about to remove
    AND whether any of them are currently printing (which would block the
    delete with a 409 — surfaced to the modal so it can disable the
    confirm button instead of failing on submit). Cheap, single endpoint —
    not folded into the archive GET response so the much larger list
    endpoint isn't forced to run the same query per row.
    """
    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)
    from backend.app.services.archive import _count_related_queue_items

    total, printing = await _count_related_queue_items(db, archive.id)
    return {"related_queue_items": total, "currently_printing": printing}


@router.get("/{archive_id}/runs", response_model=PrintLogResponse)
async def list_archive_runs(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """List visible print runs for the archive, newest first."""
    from backend.app.schemas.print_log import PrintLogEntrySchema
    from backend.app.services.archive_plate_estimates import estimate_for_plate
    from backend.app.services.print_log_run import run_visibility_conditions

    archive = await _ensure_archive_history_visible(db, await db.get(PrintArchive, archive_id), auth_result)

    rows = await db.execute(
        select(PrintLogEntry)
        .where(PrintLogEntry.archive_id == archive_id, *run_visibility_conditions(auth_result))
        .order_by(PrintLogEntry.started_at.desc().nulls_last(), PrintLogEntry.id.desc())
    )
    items = []
    for run in rows.scalars():
        item = PrintLogEntrySchema.model_validate(run)
        if run.status != RUN_OUTCOME_UNKNOWN:
            item.estimate_seconds, item.estimate_grams = estimate_for_plate(
                archive.plate_estimates, run.plate_id, archive.print_time_seconds, archive.filament_used_grams
            )
        item.has_timelapse = bool(run.timelapse_path)
        item.has_layer_timelapse = bool(run.layer_timelapse_path)
        items.append(item)
    return PrintLogResponse(items=items, total=len(items))


@router.get("/{archive_id}/similar")
async def find_similar_archives(
    archive_id: int,
    limit: int = 10,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Find archives with similar settings for comparison.

    Returns archives that match by:
    - Same print name (highest priority)
    - Same file content hash
    - Same filament type
    """
    from backend.app.services.archive_comparison import ArchiveComparisonService

    _ensure_archive_visible(await db.get(PrintArchive, archive_id), auth_result)

    service = ArchiveComparisonService(db)
    try:
        return await service.find_similar_archives(
            archive_id, limit=limit, visible=_archive_visibility_conditions(auth_result)
        )
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.patch("/{archive_id}", response_model=ArchiveResponse)
async def update_archive(
    archive_id: int,
    update_data: ArchiveUpdate,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_UPDATE_ALL,
            Permission.ARCHIVES_UPDATE_OWN,
            include_api_key=True,
        )
    ),
):
    """Update archive metadata (tags, notes, cost, is_favorite, project_id)."""
    from sqlalchemy.orm import selectinload

    user, can_modify_all, api_key = auth_result

    result = await db.execute(
        select(PrintArchive)
        .options(selectinload(PrintArchive.project), selectinload(PrintArchive.created_by))
        .where(PrintArchive.id == archive_id)
    )
    archive = result.scalar_one_or_none()
    if not archive:
        raise HTTPException(404, "Archive not found")

    if not user_can_access_printer(user, archive.printer_id):
        raise HTTPException(404, "Archive not found")
    if api_key is not None:
        check_printer_access(api_key, archive.printer_id)

    # Ownership check
    if not can_modify_all:
        if archive.created_by_id != user.id:
            raise HTTPException(403, "You can only update your own archives")

    await ensure_whole_archive_visible(db, archive, auth_result)

    # Declaring that the file clears its own plate is the same claim about the
    # machine as confirming a plate, so it needs printers:clear_plate — and only
    # when switching it on (#630).
    if update_data.clears_plate is True and not archive.clears_plate:
        from backend.app.api.queue_validation import require_clear_plate_permission
        from backend.app.core.row_visibility import RowVisibility

        await require_clear_plate_permission(db, RowVisibility(user, api_key, False))

    previous_grams, previous_cost = archive.filament_used_grams, archive.cost
    update_payload = update_data.model_dump(exclude_unset=True)
    new_printer_id = update_payload.get("printer_id")
    if new_printer_id is not None and new_printer_id != archive.printer_id:
        await _validate_archive_printer_target(db, new_printer_id, auth_result)
    new_project_id = update_payload.get("project_id")
    if (
        new_project_id is not None
        and new_project_id != archive.project_id
        and await db.get(Project, new_project_id) is None
    ):
        raise HTTPException(400, "Project not found")
    weight_changed = "filament_used_grams" in update_payload and update_payload["filament_used_grams"] != previous_grams
    can_set_cost = can_modify_all
    if weight_changed or "cost" in update_payload:
        visibility = await resolve_row_visibility(db, user, api_key)
        all_updates, own_updates = Permission.ARCHIVES_UPDATE_ALL, Permission.ARCHIVES_UPDATE_OWN
        can_set_cost = visibility.can_access_owner(None, all_updates, own_updates)
        if not can_set_cost:
            if "cost" in update_payload:
                raise HTTPException(403, "Only users who can edit all archives can set the cost")
            owns_archive = visibility.can_access_owner(archive.created_by_id, all_updates, own_updates)
            if not owns_archive or previous_grams is not None or archive.file_path or archive.source_3mf_path:
                raise HTTPException(403, "Only users who can edit all archives can change this filament weight")
    to_mirror = {
        field: update_payload[field]
        for field in ("failure_reason", "status", "filament_used_grams")
        if field in update_payload
    }
    run = None
    if archive.status != "printing" and (to_mirror or "cost" in update_payload):
        run = (await projected_print_runs(db, auth_result, archive_id)).get(archive_id)
    for field, value in update_payload.items():
        setattr(archive, field, value)

    repriced = bool(
        update_payload.get("filament_used_grams")
        and "cost" not in update_payload
        and weight_changed
        and (can_set_cost or archive.cost is None)
    )
    if repriced:
        archive.cost = await one_print_cost(db, archive, previous_grams=previous_grams)

    if run is not None:
        if "cost" in update_payload or repriced:
            mirror_inherited_cost(run, previous_cost, archive.cost)
        if "filament_used_grams" in to_mirror and run.filament_used_grams != previous_grams:
            del to_mirror["filament_used_grams"]
        for field, value in to_mirror.items():
            setattr(run, field, value)

    await db.commit()

    # Re-fetch with relationships loaded after commit
    result = await db.execute(
        select(PrintArchive)
        .options(selectinload(PrintArchive.project), selectinload(PrintArchive.created_by))
        .where(PrintArchive.id == archive_id)
    )
    archive = result.scalar_one_or_none()

    # Load run aggregate so the time/accuracy badge stays consistent with
    # the list / detail endpoints when the frontend re-renders the card
    # after a PATCH (#1608).
    run_aggregates = await _load_run_aggregates(db, [archive.id]) if archive else {}
    return archive_to_response(archive, run_aggregate=run_aggregates.get(archive.id) if archive else None)


@router.post("/{archive_id}/favorite", response_model=ArchiveResponse)
async def toggle_favorite(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_UPDATE_ALL, Permission.ARCHIVES_UPDATE_OWN, include_api_key=True
        )
    ),
):
    """Toggle favorite status for an archive."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), access)
    await ensure_whole_archive_visible(db, archive, access)

    archive.is_favorite = not archive.is_favorite
    await db.commit()
    await db.refresh(archive)
    return archive


@router.post("/{archive_id}/rescan", response_model=ArchiveResponse)
async def rescan_archive(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Rescan the 3MF file and update metadata."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = result.scalar_one_or_none()
    if not archive:
        raise HTTPException(404, "Archive not found")
    _ensure_archive_visible(archive, access)
    await ensure_whole_archive_visible(db, archive, access)

    try:
        _rescan_archive_metadata(archive)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Archive file not found") from exc

    archive.cost = await one_print_cost(db, archive)

    await db.commit()
    await db.refresh(archive)
    return archive


@router.post("/recalculate-costs")
async def recalculate_all_costs(
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Recalculate archived estimates and measured usage using current prices."""
    return await recalculate_archive_costs(db, access)


@router.post("/rescan-all")
async def rescan_all_archives(
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Rescan all archives and update their metadata."""
    result = await db.execute(select(PrintArchive).where(*whole_archive_conditions(access)))
    archives = list(result.scalars().all())

    updated = 0
    errors = []

    for archive in archives:
        try:
            _rescan_archive_metadata(archive)
            updated += 1
        except FileNotFoundError:
            errors.append({"id": archive.id, "error": "File not found"})
        except Exception as e:
            logger.exception("Failed to rescan archive %s: %s", archive.id, e)
            errors.append({"id": archive.id, "error": "Failed to parse 3MF file"})

    await db.commit()
    return {"updated": updated, "errors": errors}


@router.get("/{archive_id}/duplicates")
async def get_archive_duplicates(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Get duplicates for a specific archive."""
    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)

    makerworld_id = archive.extra_data.get("makerworld_model_id") if archive.extra_data else None
    duplicates = await service.find_duplicates(
        archive_id=archive.id,
        content_hash=archive.content_hash,
        print_name=archive.print_name,
        makerworld_model_id=makerworld_id,
        visible=_archive_visibility_conditions(auth_result),
    )
    return {"duplicates": duplicates, "count": len(duplicates)}


@router.post("/backfill-hashes")
async def backfill_content_hashes(
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Compute and store content hashes for all archives missing them."""
    result = await db.execute(
        select(PrintArchive).where(PrintArchive.content_hash.is_(None), *whole_archive_conditions(access))
    )
    archives = list(result.scalars().all())

    updated = 0
    errors = []

    for archive in archives:
        try:
            file_path = settings.base_dir / archive.file_path
            if not file_path.is_file():
                errors.append({"id": archive.id, "error": "File not found"})
                continue

            archive.content_hash = ArchiveService.compute_file_hash(file_path)
            updated += 1
        except Exception as e:
            logger.exception("Failed to compute hash for archive %s: %s", archive.id, e)
            errors.append({"id": archive.id, "error": "Failed to compute hash"})

    await db.commit()
    return {"updated": updated, "errors": errors}


@router.delete("/{archive_id}")
async def delete_archive(
    archive_id: int,
    purge_stats: bool = Query(
        False,
        description=(
            "When false (default) the archive is soft-deleted — files removed "
            "from disk, row hidden from listings, but its filament / energy / "
            "time / cost contribution stays in Quick Stats. Set true to also "
            "drop the row from statistics (#1343)."
        ),
    ),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_DELETE_ALL,
            Permission.ARCHIVES_DELETE_OWN,
            include_api_key=True,
        )
    ),
):
    """Delete an archive (soft by default; ``?purge_stats=true`` to hard-delete).

    Both paths return 409 while an active print or an unfinished ordered
    batch step still depends on the archive.
    """
    user, can_modify_all, api_key = auth_result

    # Get archive first to check ownership
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = result.scalar_one_or_none()
    if not archive:
        raise HTTPException(404, "Archive not found")

    if not user_can_access_printer(user, archive.printer_id):
        raise HTTPException(404, "Archive not found")
    if api_key is not None:
        check_printer_access(api_key, archive.printer_id)

    # Ownership check
    if not can_modify_all:
        if archive.created_by_id != user.id:
            raise HTTPException(403, "You can only delete your own archives")

    await ensure_whole_archive_visible(db, archive, auth_result)

    service = ArchiveService(db)
    try:
        if purge_stats:
            removed = await service.delete_archive(archive_id, purge_stats=True)
        else:
            removed = await service.soft_delete_archive(archive_id)
    except ArchiveDeletionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if not removed:
        raise HTTPException(404, "Archive not found")
    return {"status": "deleted", "purged_from_stats": purge_stats}


@router.get("/{archive_id}/download")
async def download_archive(
    archive_id: int,
    inline: bool = False,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Download the 3MF file."""
    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "File not found")

    # Use inline disposition to let browser/OS handle file association
    content_disposition = "inline" if inline else "attachment"

    return FileResponse(
        path=file_path,
        filename=archive.filename,
        media_type="application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
        content_disposition_type=content_disposition,
    )


@router.get("/{archive_id}/file/{filename}")
async def download_archive_with_filename(
    archive_id: int,
    filename: str,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Download the 3MF file with filename in URL."""
    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "File not found")

    return FileResponse(
        path=file_path,
        filename=archive.filename,
        media_type="application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
    )


@router.post("/{archive_id}/slicer-token")
async def create_archive_slicer_token(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Create a short-lived download token for opening files in slicer applications.

    Slicer protocol handlers (bambustudioopen://, orcaslicer://) cannot send
    auth headers, so they use this token in the URL path instead.
    """
    from backend.app.core.auth import create_slicer_download_token

    service = ArchiveService(db)
    _ensure_archive_visible(await service.get_archive(archive_id), auth_result)

    token = await create_slicer_download_token("archive", archive_id)
    return {"token": token}


@router.get("/{archive_id}/dl/{token}/{filename}")
async def download_archive_for_slicer(
    archive_id: int,
    token: str,
    filename: str,
    db: AsyncSession = DB_SESSION,
):
    """Download 3MF file using a slicer download token.

    Token-authenticated (no auth headers needed). The token is short-lived
    and reusable within its TTL, created by POST /{archive_id}/slicer-token.
    Filename is at the end of the URL so slicers can detect the file format.
    """
    from backend.app.core.auth import verify_slicer_download_token

    if not await verify_slicer_download_token(token, "archive", archive_id, single_use=False):
        raise HTTPException(403, "Invalid or expired download token")

    service = ArchiveService(db)
    archive = await service.get_archive(archive_id)
    if not archive or archive.deleted_at is not None:
        raise HTTPException(404, "Archive not found")

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "File not found")

    return FileResponse(
        path=file_path,
        filename=archive.filename,
        media_type="application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
    )


@router.get("/{archive_id}/thumbnail")
async def get_thumbnail(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_media_token_ownership(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Get the thumbnail image.

    Requires a media token query param (?token=xxx) when auth is enabled.
    """
    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)
    if not archive or not archive.thumbnail_path:
        raise HTTPException(404, "Thumbnail not found")

    thumb_path = settings.base_dir / archive.thumbnail_path
    if not thumb_path.exists():
        raise HTTPException(404, "Thumbnail file not found")

    # Use file modification time as ETag to bust cache
    mtime = int(thumb_path.stat().st_mtime)

    return FileResponse(
        path=thumb_path,
        media_type="image/png",
        headers={
            "Cache-Control": "no-cache, must-revalidate",
            "ETag": f'"{mtime}"',
        },
    )


async def _visible_archive_run(db, archive_id, run_id, access):
    from backend.app.models.print_log import INCLUDE_OPEN_RUNS
    from backend.app.services.print_log_run import run_visibility_conditions

    run = await db.scalar(
        select(PrintLogEntry)
        .where(PrintLogEntry.id == run_id, PrintLogEntry.archive_id == archive_id, *run_visibility_conditions(access))
        .execution_options(**{INCLUDE_OPEN_RUNS: True})
    )
    if run is None:
        raise HTTPException(404, "Print run not found")
    return run


@router.get("/{archive_id}/timelapse")
async def get_timelapse(
    archive_id: int,
    run_id: int | None = Query(None, gt=0),
    source: TimelapseSource | None = Query(None),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_media_token_ownership(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Get the timelapse video.

    Requires a media token query param (?token=xxx) when auth is enabled.
    """
    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)
    if run_id is None:
        await ensure_whole_archive_visible(db, archive, auth_result)
        recording = archive
    else:
        recording = await _visible_archive_run(db, archive_id, run_id, auth_result)
    return archive_video_response(settings.base_dir, recording, source, archive.print_name)


@router.delete("/{archive_id}/timelapse")
async def delete_timelapse(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_DELETE_ALL, Permission.ARCHIVES_DELETE_OWN, include_api_key=True
        )
    ),
):
    """Remove the timelapse video from an archive."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    if not archive.timelapse_path:
        raise HTTPException(404, "No timelapse attached to this archive")

    from sqlalchemy import update

    from backend.app.services.archive_timelapse import announce_timelapse, remove_unreferenced
    from backend.app.utils.archive_paths import archive_dir

    previous = archive.timelapse_path
    parent = archive_dir(archive, base_dir=settings.base_dir, archive_root=settings.archive_dir)
    archive.timelapse_path = None
    archive.timelapse_plate_id = None
    await db.execute(
        update(PrintLogEntry)
        .where(PrintLogEntry.archive_id == archive_id, PrintLogEntry.timelapse_path == previous)
        .values(timelapse_path=None)
    )
    await db.commit()
    await remove_unreferenced(db, previous, settings=settings, parent=parent)
    await announce_timelapse(archive_id, attached=False)

    return {"status": "deleted"}


@router.post("/{archive_id}/timelapse/scan")
async def scan_timelapse(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Scan printer for timelapse matching this archive and attach it."""
    from backend.app.services.bambu_ftp import (
        DownloadDeadlineExceeded,
        FtpsCooldownActive,
        download_file_bytes_async,
        get_ftp_retry_settings,
        list_files_async,
        with_ftp_retry,
    )

    service = ArchiveService(db)
    archive = await service.get_archive(archive_id)
    if not archive:
        raise HTTPException(404, "Archive not found")
    _ensure_archive_visible(archive, access)
    await ensure_whole_archive_visible(db, archive, access)

    run_started_at = archive.started_at
    if archive.timelapse_path:
        return {"status": "exists", "message": "Timelapse already attached"}

    if not archive.printer_id:
        raise HTTPException(400, "Archive has no associated printer")

    # Get printer
    result = await db.execute(select(Printer).where(Printer.id == archive.printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    # Get base name from archive filename (without .3mf extension)
    base_name = Path(archive.filename).stem

    # Scan timelapse directory on printer
    # Different printer models use different paths
    files = []
    for timelapse_path in ["/timelapse", "/timelapse/video", "/record", "/recording"]:
        try:
            files = await list_files_async(
                printer.ip_address, printer.access_code, timelapse_path, printer_model=printer.model
            )
            if files:
                break
        except Exception:
            continue
    if not files:
        raise HTTPException(500, "Failed to connect to printer or no timelapse directory found")

    # Look for matching timelapse
    matching_file = None
    video_files = [
        f for f in files if not f.get("is_directory") and f.get("name", "").lower().endswith((".mp4", ".avi"))
    ]

    from backend.app.services.timelapse_archive import _claimed_names, read_baseline_state

    offered = video_files
    claimed = await _claimed_names(db, archive.printer_id, archive_id)
    video_files = [row for row in video_files if Path(row.get("name", "")).stem not in claimed]
    persisted = read_baseline_state(getattr(archive, "timelapse_baseline", None))
    if persisted is not None:
        names, trusted = persisted
        candidates = [row for row in video_files if row.get("name") not in names]
        if trusted and len(candidates) == 1:
            matching_file = candidates[0]
        elif trusted and candidates:
            offered = candidates

    if persisted is None:
        # Strategy 1: Match by print name in filename
        for f in video_files:
            fname = f.get("name", "")
            if base_name.lower() in fname.lower():
                matching_file = f
                break

        # Strategy 2: Match by timestamp proximity against print START time.
        # Bambu timelapse filename embeds the print start time in printer-local clock.
        # See _match_timelapse_by_timestamp for the offset-search rationale and why we
        # intentionally don't try to match filename against end time here.
        if not matching_file and archive.started_at:
            candidate, diff = _match_timelapse_by_timestamp(video_files, archive.started_at)
            if candidate is not None:
                matching_file = candidate
                logger.info("Matched timelapse by timestamp: %s (diff: %s)", candidate.get("name"), diff)

        # Strategy 3: Use file modification time from FTP listing
        # This handles cases where printer's filename timestamp is wrong but file mtime is correct
        if not matching_file and (archive.started_at or archive.completed_at or archive.created_at):
            from datetime import datetime, timedelta

            _archive_start = archive.started_at
            archive_end = archive.completed_at or archive.created_at
            best_match = None
            best_diff = timedelta(hours=24)

            for f in video_files:
                mtime = f.get("mtime")
                if mtime:
                    # Timelapse file should be modified during or shortly after the print
                    # The mtime should be close to completion time (video finishes when print ends)
                    if archive_end:
                        diff = abs(mtime - archive_end)
                        if diff < best_diff:
                            best_diff = diff
                            best_match = f
                            logger.debug(
                                f"Timelapse mtime match candidate: {f.get('name')}, mtime: {mtime}, diff from end: {diff}"
                            )

            if best_match and best_diff < timedelta(hours=2):
                matching_file = best_match
                logger.info("Matched timelapse by file mtime: %s (diff: %s)", best_match.get("name"), best_diff)

        # Strategy 4: If only one timelapse exists and archive was recently completed, use it
        # This handles cases where printer clock is wrong or timezone issues exist
        if not matching_file and len(video_files) == 1:
            from datetime import datetime, timedelta, timezone

            archive_completed = archive.completed_at or archive.created_at
            if archive_completed:
                if archive_completed.tzinfo is None:
                    archive_completed = archive_completed.replace(tzinfo=timezone.utc)
                time_since_completion = datetime.now(timezone.utc) - archive_completed
                # If archive was completed within the last hour, assume the single timelapse is for it
                if time_since_completion < timedelta(hours=1):
                    matching_file = video_files[0]
                    logger.info("Using single timelapse file as fallback: %s", video_files[0].get("name"))

    # Note: We intentionally don't use a "most recent file" fallback because
    # we can't verify if timelapse was actually enabled for this print.
    # Instead, return the list of available files for manual selection.

    if not matching_file:
        # Return available files for manual selection
        available_files = [
            {
                "name": f.get("name"),
                "path": f.get("path"),
                "size": f.get("size"),
                "mtime": f.get("mtime").isoformat() if f.get("mtime") else None,
            }
            for f in offered
        ]
        # Sort by mtime descending (most recent first)
        available_files.sort(key=lambda x: x.get("mtime") or "", reverse=True)
        return {
            "status": "not_found",
            "message": "No matching timelapse found - please select manually",
            "available_files": available_files,
        }

    # Download the timelapse - use the full path from the file listing
    remote_path = matching_file.get("path") or f"/timelapse/{matching_file['name']}"

    # Get FTP retry settings
    ftp_retry_enabled, ftp_retry_count, ftp_retry_delay, ftp_timeout = await get_ftp_retry_settings()

    await db.close()

    try:
        if ftp_retry_enabled:
            timelapse_data = await with_ftp_retry(
                download_file_bytes_async,
                printer.ip_address,
                printer.access_code,
                remote_path,
                socket_timeout=ftp_timeout,
                printer_model=printer.model,
                total_bytes=matching_file.get("size") or 0,
                max_retries=ftp_retry_count,
                retry_delay=ftp_retry_delay,
                operation_name=f"Download timelapse {matching_file['name']}",
            )
        else:
            timelapse_data = await download_file_bytes_async(
                printer.ip_address,
                printer.access_code,
                remote_path,
                socket_timeout=ftp_timeout,
                printer_model=printer.model,
                total_bytes=matching_file.get("size") or 0,
            )
    except DownloadDeadlineExceeded as e:
        raise HTTPException(504, "Timelapse download exceeded its transfer budget") from e
    except FtpsCooldownActive as e:
        raise HTTPException(503, str(e)) from e

    if not timelapse_data:
        raise HTTPException(502, "Failed to download timelapse")

    # Attach timelapse to archive
    success = await service.attach_timelapse(
        archive_id,
        timelapse_data,
        matching_file["name"],
        expected_started_at=run_started_at,
        replace=False,
    )

    if not success:
        raise HTTPException(500, "Failed to attach timelapse")

    return {
        "status": "attached",
        "message": f"Timelapse '{matching_file['name']}' attached successfully",
        "filename": matching_file["name"],
    }


@router.post("/{archive_id}/timelapse/select")
async def select_timelapse(
    archive_id: int,
    filename: str = Query(..., description="Timelapse filename to attach"),
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Manually select a timelapse from the printer to attach."""
    from backend.app.services.bambu_ftp import (
        DownloadDeadlineExceeded,
        FtpsCooldownActive,
        download_file_bytes_async,
        get_ftp_retry_settings,
        list_files_async,
        with_ftp_retry,
    )

    service = ArchiveService(db)
    archive = await service.get_archive(archive_id)
    if not archive:
        raise HTTPException(404, "Archive not found")
    _ensure_archive_visible(archive, access)
    await ensure_whole_archive_visible(db, archive, access)
    run_started_at = archive.started_at

    if not archive.printer_id:
        raise HTTPException(400, "Archive has no associated printer")

    result = await db.execute(select(Printer).where(Printer.id == archive.printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    # Find the file on the printer
    files = []
    remote_path = None
    selected_size = 0
    for timelapse_dir in ["/timelapse", "/timelapse/video", "/record", "/recording"]:
        try:
            files = await list_files_async(
                printer.ip_address, printer.access_code, timelapse_dir, printer_model=printer.model
            )
            for f in files:
                if f.get("name") == filename:
                    remote_path = f.get("path") or f"{timelapse_dir}/{filename}"
                    selected_size = f.get("size") or 0
                    break
            if remote_path:
                break
        except Exception:
            continue

    if not remote_path:
        raise HTTPException(404, f"Timelapse '{filename}' not found on printer")

    # Download and attach
    ftp_retry_enabled, ftp_retry_count, ftp_retry_delay, ftp_timeout = await get_ftp_retry_settings()

    await db.close()

    try:
        if ftp_retry_enabled:
            timelapse_data = await with_ftp_retry(
                download_file_bytes_async,
                printer.ip_address,
                printer.access_code,
                remote_path,
                socket_timeout=ftp_timeout,
                printer_model=printer.model,
                total_bytes=selected_size,
                max_retries=ftp_retry_count,
                retry_delay=ftp_retry_delay,
                operation_name=f"Download timelapse {filename}",
            )
        else:
            timelapse_data = await download_file_bytes_async(
                printer.ip_address,
                printer.access_code,
                remote_path,
                socket_timeout=ftp_timeout,
                printer_model=printer.model,
                total_bytes=selected_size,
            )
    except DownloadDeadlineExceeded as e:
        raise HTTPException(504, "Timelapse download exceeded its transfer budget") from e
    except FtpsCooldownActive as e:
        raise HTTPException(503, str(e)) from e

    if not timelapse_data:
        raise HTTPException(502, "Failed to download timelapse")

    success = await service.attach_timelapse(
        archive_id,
        timelapse_data,
        filename,
        expected_started_at=run_started_at,
    )
    if not success:
        raise HTTPException(500, "Failed to attach timelapse")

    return {
        "status": "attached",
        "message": f"Timelapse '{filename}' attached successfully",
        "filename": filename,
    }


@router.post("/{archive_id}/timelapse/upload")
async def upload_timelapse(
    archive_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Manually upload a timelapse video to an archive."""
    service = ArchiveService(db)
    archive = await service.get_archive(archive_id)
    if not archive:
        raise HTTPException(404, "Archive not found")
    _ensure_archive_visible(archive, access)
    await ensure_whole_archive_visible(db, archive, access)

    run_started_at = archive.started_at
    if not file.filename or not file.filename.endswith((".mp4", ".avi", ".mkv")):
        raise HTTPException(400, "File must be a video file (.mp4, .avi, .mkv)")

    try:
        content = await read_upload_limited(file, max_bytes=MAX_TIMELAPSE_UPLOAD_BYTES)
    except ArchiveBudgetError as exc:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)) from exc
    safe_filename = _safe_filename(file.filename)
    success = await service.attach_timelapse(
        archive_id,
        content,
        safe_filename,
        expected_started_at=run_started_at,
    )

    if not success:
        raise HTTPException(500, "Failed to attach timelapse")

    return {"status": "attached", "filename": safe_filename}


@router.get("/{archive_id}/timelapse/info")
async def get_timelapse_info(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Get timelapse video metadata for editor."""
    from backend.app.schemas.timelapse import TimelapseInfoResponse
    from backend.app.services.timelapse_jobs import source_version, timelapse_source
    from backend.app.services.timelapse_processor import TimelapseProcessor

    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)
    if not archive.timelapse_path:
        raise HTTPException(404, "Timelapse not found")

    try:
        timelapse_path = timelapse_source(archive.timelapse_path)
        revision = source_version(timelapse_path)
        info = await TimelapseProcessor(timelapse_path).get_info()
        if source_version(timelapse_path) != revision:
            raise HTTPException(409, "The timelapse changed. Reopen the editor and try again.")
        return TimelapseInfoResponse(source_version=revision, **info)
    except TimeoutError as exc:
        raise HTTPException(504, "Timelapse inspection timed out") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(404, "Timelapse file not found") from exc
    except RuntimeError as exc:
        raise HTTPException(500, "Failed to get video info") from exc


@router.get("/{archive_id}/timelapse/thumbnails")
async def get_timelapse_thumbnails(
    archive_id: int,
    count: int = Query(10, ge=1, le=30),
    width: int = Query(160, ge=80, le=320),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Generate timeline thumbnail frames for visual scrubbing."""
    import base64

    from backend.app.schemas.timelapse import ThumbnailResponse
    from backend.app.services.timelapse_processor import TimelapseProcessor

    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)
    if not archive.timelapse_path:
        raise HTTPException(404, "Timelapse not found")

    timelapse_path = settings.base_dir / archive.timelapse_path
    if not timelapse_path.exists():
        raise HTTPException(404, "Timelapse file not found")

    try:
        processor = TimelapseProcessor(timelapse_path)
        thumbnails = await processor.generate_thumbnails(count, width)

        return ThumbnailResponse(
            thumbnails=[base64.b64encode(data).decode() for _, data in thumbnails],
            timestamps=[ts for ts, _ in thumbnails],
        )
    except Exception as e:
        logger.error("Failed to generate thumbnails: %s", e)
        raise HTTPException(500, f"Failed to generate thumbnails: {str(e)}")


def _timelapse_job_scope(access: OwnershipAccess) -> tuple[str, int]:
    if access.api_key is not None:
        return "key", access.api_key.id
    if access.user is not None:
        return "user", access.user.id
    return "appliance", 0


async def _timelapse_edit_archive(db: AsyncSession, archive_id: int, access: OwnershipAccess) -> PrintArchive:
    archive = _ensure_archive_visible(await ArchiveService(db).get_archive(archive_id), access)
    await ensure_whole_archive_visible(db, archive, access)
    return archive


@router.post("/{archive_id}/timelapse/process")
async def process_timelapse(
    archive_id: int,
    response: Response,
    trim_start: float = Form(0),
    trim_end: float | None = Form(None),
    speed: float = Form(1.0),
    save_mode: str = Form("new"),
    output_filename: str | None = Form(None),
    expected_version: str | None = Form(None, alias="source_version"),
    audio: UploadFile | None = File(None),
    background: bool = Query(False),
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Process a timelapse or return a cancellable background job."""
    from backend.app.services import timelapse_jobs
    from backend.app.services.archive_merge import finish_archive_media_edit, start_archive_media_edit

    if not 0.25 <= speed <= 4.0:
        raise HTTPException(400, "Speed must be between 0.25 and 4.0")
    if (
        not math.isfinite(trim_start)
        or trim_start < 0
        or (trim_end is not None and (not math.isfinite(trim_end) or trim_end <= trim_start))
    ):
        raise HTTPException(400, "Invalid timelapse trim range")
    if save_mode not in ("replace", "new"):
        raise HTTPException(400, "save_mode must be 'replace' or 'new'")
    if background and expected_version is None:
        raise HTTPException(400, "A source version is required for background edits")

    archive = await _timelapse_edit_archive(db, archive_id, access)
    if not archive.timelapse_path:
        raise HTTPException(404, "Timelapse not found")
    try:
        source = timelapse_jobs.timelapse_source(archive.timelapse_path)
        version = timelapse_jobs.source_version(source)
    except (OSError, ValueError) as exc:
        raise HTTPException(404, "Timelapse file not found") from exc
    if expected_version is not None and expected_version != version:
        raise HTTPException(409, "The timelapse changed. Reopen the editor and try again.")

    destination = source
    if save_mode == "new":
        filename = output_filename or f"{archive.print_name or 'timelapse'}_edited"
        filename = "".join(c for c in filename if c.isalnum() or c in "._- ").strip()[:180]
        if ".." in filename or not filename or filename.startswith("."):
            filename = f"timelapse_{archive_id}_edited"
        if not filename.lower().endswith(".mp4"):
            filename += ".mp4"
        destination = safe_join_under(source.parent, filename)
        if destination.exists():
            raise HTTPException(409, "A timelapse with this filename already exists.")

    audio_suffix = Path(audio.filename).suffix.lower() if audio and audio.filename else None
    if audio and audio.filename and audio_suffix not in {".mp3", ".wav", ".m4a", ".aac", ".ogg"}:
        raise HTTPException(400, "Audio must be .mp3, .wav, .m4a, .aac, or .ogg")
    try:
        audio_data = await read_upload_limited(audio) if audio_suffix and audio is not None else None
    except ArchiveBudgetError as exc:
        raise HTTPException(413, str(exc)) from exc

    spec = timelapse_jobs.EditSpec(
        archive_id,
        archive.timelapse_path,
        source,
        version,
        trim_start,
        trim_end,
        speed,
        destination,
        save_mode == "replace",
        audio_suffix,
    )
    try:
        if background:
            job = timelapse_jobs.start_job(spec, audio_data, _timelapse_job_scope(access))
            response.status_code = 202
            return job.response()
        if not start_archive_media_edit(archive_id):
            raise timelapse_jobs.TimelapseConflict("Archive media is already being changed")
        try:
            return await timelapse_jobs.render_edit(spec, audio_data)
        finally:
            finish_archive_media_edit(archive_id)
    except timelapse_jobs.TimelapseConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(504, "Timelapse processing timed out") from exc
    except (RuntimeError, OSError) as exc:
        logger.exception("Timelapse processing failed for archive %s", archive_id)
        raise HTTPException(500, "Timelapse processing failed") from exc


@router.get("/{archive_id}/timelapse/job")
async def get_timelapse_job(
    archive_id: int,
    job_id: str | None = Query(None),
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    from backend.app.services.timelapse_jobs import get_job

    await _timelapse_edit_archive(db, archive_id, access)
    job = get_job(archive_id, _timelapse_job_scope(access), job_id)
    return job.response() if job else None


@router.delete("/{archive_id}/timelapse/job/{job_id}")
async def cancel_timelapse_job(
    archive_id: int,
    job_id: str,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    from backend.app.services.timelapse_jobs import cancel_job, get_job

    await _timelapse_edit_archive(db, archive_id, access)
    job = get_job(archive_id, _timelapse_job_scope(access), job_id)
    if job is None:
        raise HTTPException(404, "Timelapse job not found")
    await cancel_job(job)
    return job.response()


# Photo Endpoints


@router.post("/{archive_id}/photos")
async def upload_photo(
    archive_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_UPDATE_ALL, Permission.ARCHIVES_UPDATE_OWN, include_api_key=True
        )
    ),
):
    """Upload a photo of the printed result."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    if not file.filename or not file.filename.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        raise HTTPException(400, "File must be an image (.jpg, .jpeg, .png, .webp)")

    # Get archive directory
    archive_dir = settings.base_dir / Path(archive.file_path).parent
    photos_dir = archive_dir / "photos"
    photos_dir.mkdir(exist_ok=True)

    # Generate unique filename
    import uuid

    ext = Path(file.filename).suffix.lower()
    photo_filename = f"{uuid.uuid4().hex[:8]}{ext}"
    photo_path = photos_dir / photo_filename  # SEC-PATH-OK: photo_filename = uuid.uuid4().hex[:8] + ext

    # Save file
    try:
        content = await read_upload_limited(file)
    except ArchiveBudgetError as exc:
        raise HTTPException(413, str(exc)) from exc
    photo_path.write_bytes(content)

    # Update archive photos list (create new list to trigger SQLAlchemy change detection)
    photos = list(archive.photos or [])
    photos.append(photo_filename)
    archive.photos = photos

    await db.commit()
    await db.refresh(archive)

    return {"status": "uploaded", "filename": photo_filename, "photos": archive.photos}


@router.get("/{archive_id}/photos/{filename}")
async def get_photo(
    archive_id: int,
    filename: str,
    run_id: int | None = Query(None, gt=0),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_media_token_ownership(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Get a specific photo.

    Requires a media token query param (?token=xxx) when auth is enabled.
    """
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = await _ensure_archive_history_visible(db, result.scalar_one_or_none(), auth_result)
    if run_id is None:
        await ensure_whole_archive_visible(db, archive, auth_result)
        photos = archive.photos
    else:
        run = await _visible_archive_run(db, archive_id, run_id, auth_result)
        photos = run.photos
    if not photos or filename not in photos:
        raise HTTPException(404, "Photo not found")

    from backend.app.utils.archive_paths import archive_dir

    directory = archive_dir(archive, base_dir=settings.base_dir, archive_root=settings.archive_dir)
    photos_dir = assert_under(settings.base_dir, directory / "photos")
    photo_path = safe_join_under(photos_dir, filename)

    if not photo_path.exists():
        raise HTTPException(404, "Photo not found")

    # Determine media type
    ext = Path(filename).suffix.lower()
    media_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }
    media_type = media_types.get(ext, "image/jpeg")

    return FileResponse(path=photo_path, media_type=media_type, headers={"Cache-Control": "no-cache"})


@router.delete("/{archive_id}/photos/{filename}")
async def delete_photo(
    archive_id: int,
    filename: str,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_DELETE_ALL, Permission.ARCHIVES_DELETE_OWN, include_api_key=True
        )
    ),
):
    """Delete a photo."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    if not archive.photos or filename not in archive.photos:
        raise HTTPException(404, "Photo not found")

    from backend.app.utils.archive_paths import archive_dir

    directory = archive_dir(archive, base_dir=settings.base_dir, archive_root=settings.archive_dir)
    photos_dir = assert_under(settings.base_dir, directory / "photos")
    photo_path = safe_join_under(photos_dir, filename)
    runs = await db.scalars(
        select(PrintLogEntry).where(PrintLogEntry.archive_id == archive_id, PrintLogEntry.photos.is_not(None))
    )
    for run in runs:
        if filename in run.photos:
            run.photos = [photo for photo in run.photos if photo != filename]

    # Update archive photos list
    photos = [p for p in archive.photos if p != filename]
    archive.photos = photos if photos else None

    await db.commit()
    photo_path.unlink(missing_ok=True)

    return {"status": "deleted", "photos": archive.photos}


# QR Code Endpoint


@router.get("/{archive_id}/qrcode")
async def get_qrcode(
    archive_id: int,
    request: Request,
    size: int = 200,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_media_token_ownership(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Generate a QR code that links to this archive.

    Requires a media token query param (?token=xxx) when auth is enabled.
    """
    try:
        import qrcode
        from PIL import Image as PILImage
    except ImportError:
        raise HTTPException(500, "QR code generation not available - qrcode package not installed")

    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    if not archive:
        raise HTTPException(404, "Archive not found")

    # Build URL to archive download
    base_url = str(request.base_url).rstrip("/")
    archive_url = f"{base_url}/api/v1/archives/{archive_id}/download"

    # Generate QR code
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(archive_url)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")

    # Convert to PIL Image for resizing
    pil_img = img.get_image()

    # Resize if needed
    if size != 200:
        pil_img = pil_img.resize((size, size), PILImage.Resampling.LANCZOS)

    # Convert to bytes
    buffer = io.BytesIO()
    pil_img.save(buffer, format="PNG")
    buffer.seek(0)

    qr_filename = f"qr_{archive.print_name or archive_id}.png"
    return Response(
        content=buffer.getvalue(),
        media_type="image/png",
        headers={"Content-Disposition": build_content_disposition(qr_filename, disposition="inline")},
    )


@router.get("/{archive_id}/capabilities")
async def get_archive_capabilities(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Check what viewing capabilities are available for this 3MF file."""
    import defusedxml.ElementTree as ET

    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "File not found")

    has_model = False
    has_gcode = False
    has_source = False
    build_volume = {"x": 256, "y": 256, "z": 256}  # Default to X1/P1 size
    filament_colors: list[str] = []

    # Check if source 3MF exists - this is where actual mesh data typically lives
    source_path = None
    if archive.source_3mf_path:
        source_path = settings.base_dir / archive.source_3mf_path
        if source_path.exists():
            has_source = True

    # Helper function to check for mesh data and extract colors from a 3MF file
    def extract_3mf_info(zf_path: Path) -> tuple[bool, list[str], dict]:
        """Extract mesh presence, colors, and build volume from a 3MF file."""
        found_mesh = False
        colors: list[str] = []
        volume = {"x": 256, "y": 256, "z": 256}

        try:
            with zipfile.ZipFile(zf_path, "r") as zf:
                names = zf.namelist()

                # Check for 3D model - look for actual mesh data
                for name in names:
                    if name.endswith(".model"):
                        try:
                            content = zf.read(name).decode("utf-8")
                            if "<vertex" in content or "<mesh" in content:
                                found_mesh = True
                                break
                        except Exception:
                            pass  # Skip unreadable .model entries in archive

                # Extract filament colors from project_settings.config
                if "Metadata/project_settings.config" in names:
                    try:
                        config_data = read_json_member(zf, "Metadata/project_settings.config")

                        volume = preview_build_volume(config_data) or volume

                        # Extract filament colors
                        raw_colors = config_data.get("filament_colour", [])
                        if raw_colors:
                            for color in raw_colors:
                                if color and isinstance(color, str):
                                    colors.append(color)
                    except Exception:
                        pass  # Skip malformed project_settings.config
        except zipfile.BadZipFile:
            pass  # File is not a valid zip/3MF archive

        return found_mesh, colors, volume

    # First check source 3MF for mesh data and colors (preferred for 3D model viewing)
    if has_source and source_path:
        source_has_mesh, source_colors, source_volume = extract_3mf_info(source_path)
        if source_has_mesh:
            has_model = True
        if source_colors:
            filament_colors = source_colors
        if source_volume["x"] != 256 or source_volume["y"] != 256 or source_volume["z"] != 256:
            build_volume = source_volume

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()

            has_gcode = names_carry_gcode(names)

            # Check for 3D model in sliced file (fallback if no source)
            if not has_model:
                for name in names:
                    if name.endswith(".model"):
                        try:
                            content = zf.read(name).decode("utf-8")
                            if "<vertex" in content or "<mesh" in content:
                                has_model = True
                                break
                        except Exception:
                            pass  # Skip unreadable .model entries in archive

            # Extract filament colors from slice_info.config (for gcode preview)
            # These are the actual filaments used in the print, indexed by tool/extruder
            slice_colors: list[str] = []
            if "Metadata/slice_info.config" in names:
                try:
                    slice_content = zf.read("Metadata/slice_info.config").decode("utf-8")
                    root = ET.fromstring(slice_content)

                    filaments = root.findall(".//filament")
                    filament_map: dict[int, str] = {}
                    for f in filaments:
                        fid = f.get("id")
                        fcolor = f.get("color")
                        used_g = f.get("used_g", "0")
                        try:
                            used_amount = float(used_g)
                        except (ValueError, TypeError):
                            used_amount = 0

                        if fid is not None and fcolor:
                            try:
                                tool_id = int(fid) - 1
                                if tool_id >= 0 and used_amount > 0:
                                    filament_map[tool_id] = fcolor
                            except ValueError:
                                pass  # Skip filament entry with non-numeric ID

                    if filament_map:
                        max_tool = max(filament_map.keys())
                        for i in range(max_tool + 1):
                            slice_colors.append(filament_map.get(i, "#00AE42"))
                except Exception:
                    pass  # Skip malformed slice_info.config XML

            # Use slice_info colors if we don't have colors from source yet
            if not filament_colors and slice_colors:
                filament_colors = slice_colors

            # Extract build volume from sliced file if not already set from source
            if build_volume["x"] == 256 and build_volume["y"] == 256:
                if "Metadata/project_settings.config" in names:
                    try:
                        config_data = read_json_member(zf, "Metadata/project_settings.config")

                        build_volume = preview_build_volume(config_data) or build_volume

                        # Fallback colors from project_settings if still empty
                        if not filament_colors:
                            raw_colors = config_data.get("filament_colour", [])
                            if raw_colors:
                                for color in raw_colors:
                                    if color and isinstance(color, str):
                                        filament_colors.append(color)
                    except Exception:
                        pass  # Skip malformed project_settings.config

    except zipfile.BadZipFile:
        raise HTTPException(400, "Invalid 3MF file")

    return {
        "has_model": has_model,
        "has_gcode": has_gcode,
        "has_source": has_source,
        "build_volume": build_volume,
        "filament_colors": filament_colors,
    }


@router.get("/{archive_id}/gcode")
async def get_gcode(
    archive_id: int,
    plate: int | None = None,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Extract and return G-code from the 3MF file.

    When *plate* is provided, returns the G-code for that specific plate
    (e.g. ``?plate=2`` returns ``Metadata/plate_2.gcode``). If omitted, falls
    back to the lowest numbered plate, independent of ZIP member order.
    """
    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "File not found")

    return gcode_preview_response(file_path, zipped=True, plate=plate)


@router.get("/{archive_id}/plate-preview")
async def get_plate_preview(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_media_token_ownership(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Get the plate preview image from the 3MF file.

    Returns the slicer-generated plate thumbnail which shows the model
    with correct colors and positioning.

    Requires a media token query param (?token=xxx) when auth is enabled.
    """
    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)
    if not archive:
        raise HTTPException(404, "Archive not found")

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "File not found")

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()

            # Try to find plate preview images in order of preference
            # First look for the specific plate being printed (check slice_info for plate index)
            plate_num = 1
            if "Metadata/slice_info.config" in names:
                try:
                    import defusedxml.ElementTree as ET

                    slice_content = zf.read("Metadata/slice_info.config").decode("utf-8")
                    root = ET.fromstring(slice_content)
                    plate_elem = root.find(".//plate/metadata[@key='index']")
                    if plate_elem is not None:
                        plate_num = int(plate_elem.get("value", "1"))
                except Exception:
                    pass  # Default plate_num=1 if slice_info is missing or malformed

            # Try plate-specific image first, then fall back to plate_1
            preview_paths = [
                f"Metadata/plate_{plate_num}.png",
                "Metadata/plate_1.png",
                "Metadata/thumbnail.png",
            ]

            for preview_path in preview_paths:
                if preview_path in names:
                    image_data = zf.read(preview_path)
                    return Response(content=image_data, media_type="image/png")

            # If no plate image, try any PNG in Metadata
            for name in names:
                if name.startswith("Metadata/plate_") and name.endswith(".png") and "_small" not in name:
                    image_data = zf.read(name)
                    return Response(content=image_data, media_type="image/png")

            raise HTTPException(404, "No plate preview found in 3MF file")

    except zipfile.BadZipFile:
        raise HTTPException(400, "Invalid 3MF file")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Error extracting plate preview: {str(e)}")


@router.post("/upload")
async def upload_archive(
    file: UploadFile = File(...),
    printer_id: int | None = None,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_CREATE)),
):
    """Manually upload a 3MF file to archive."""
    await _validate_archive_printer_target(db, printer_id, access)
    if not file.filename or not file.filename.endswith(".3mf"):
        raise HTTPException(400, "File must be a .3mf file")

    # Save uploaded file temporarily — strip directory components to prevent path traversal
    safe_filename = _safe_filename(file.filename)
    temp_path = (
        settings.archive_dir / "temp" / safe_filename
    )  # SEC-PATH-OK: safe_filename = _safe_filename(...) basename-stripped above
    temp_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        try:
            content = await read_upload_limited(file)
        except ArchiveBudgetError as exc:
            raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)) from exc
        # #1401: same content validation as library upload — catches
        # raw-gcode-renamed-to-.3mf and other unprintable shapes before
        # archiving them and offering them up for print.
        from backend.app.api.routes.library import validate_print_file_upload

        validate_print_file_upload(file.filename, content)
        temp_path.write_bytes(content)

        service = ArchiveService(db)
        archive = await service.archive_print(
            printer_id=printer_id,
            source_file=temp_path,
            created_by_id=access.user.id if access.user else None,
        )

        if not archive:
            raise HTTPException(400, "Failed to archive file")

        return ArchiveResponse.model_validate(archive)
    finally:
        if temp_path.exists():
            temp_path.unlink()


@router.post("/upload-bulk")
async def upload_archives_bulk(
    files: list[UploadFile] = File(...),
    printer_id: int | None = None,
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_CREATE)),
):
    """Bulk upload multiple 3MF files to archive."""
    await _validate_archive_printer_target(db, printer_id, access)
    from backend.app.api.routes.library import validate_print_file_upload

    results = []
    errors = []
    created_by_id = access.user.id if access.user else None
    temp_root = settings.archive_dir / "temp"

    for index, file in enumerate(files):
        outcome = {"index": index, "filename": file.filename or "unknown"}
        if not file.filename or not file.filename.endswith(".3mf"):
            errors.append({**outcome, "error": "Not a .3mf file"})
            continue

        try:
            content = await read_upload_limited(file)
            validate_print_file_upload(file.filename, content)
            temp_root.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="bulk-upload-", dir=temp_root) as work_dir:
                temp_path = safe_join_under(Path(work_dir), _safe_filename(file.filename), http=False)
                temp_path.write_bytes(content)
                archive = await ArchiveService(db).archive_print(
                    printer_id=printer_id,
                    source_file=temp_path,
                    created_by_id=created_by_id,
                )
            if archive is None:
                await db.rollback()
                errors.append({**outcome, "error": "Failed to process"})
            else:
                results.append({**outcome, "id": archive.id, "status": "success"})
        except ArchiveBudgetError as exc:
            errors.append({**outcome, "error": str(exc)})
        except HTTPException as exc:
            detail = exc.detail
            message = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
            errors.append({**outcome, "error": message})
        except Exception:
            await db.rollback()
            logger.exception("Failed to upload archive %s", file.filename)
            errors.append({**outcome, "error": "Failed to process file"})

    return {
        "uploaded": len(results),
        "failed": len(errors),
        "results": results,
        "errors": errors,
    }


@router.get("/{archive_id}/plates")
async def get_archive_plates(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
    for_slice: bool = False,
):
    """Get available plates from a multi-plate 3MF archive.

    Returns a list of plates with their index, name, thumbnail availability,
    and filament requirements. For single-plate exports, returns a single plate.
    """
    import re

    import defusedxml.ElementTree as ET

    if for_slice:
        visibility = await resolve_row_visibility(db, auth_result.user, auth_result.api_key)
        archive = await require_archive_source(db, archive_id, visibility)
        file_path = safe_join_under(settings.base_dir, archive.source_3mf_path or archive.file_path)
    else:
        service = ArchiveService(db)
        archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)
        file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "Archive file not found")

    plates = []
    # Initialize so the `has_gcode = bool(gcode_files)` after the try/except
    # never raises NameError when the archive isn't a valid zip (e.g. plain
    # .gcode file from a sliced-archive flow that didn't request 3MF output).
    gcode_files: list[str] = []
    # Printer / process preset names the 3MF was prepared with — used by the
    # SliceModal to default its dropdowns (#1325).
    embedded_presets: dict[str, str | None] = {"printer": None, "process": None}
    recipe_metadata = {}

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            namelist = zf.namelist()
            embedded_presets = extract_embedded_presets_from_3mf(zf)
            if for_slice:
                recipe_metadata = mixed_recipe_metadata(zf)

            # Find all plate gcode files to determine available plates
            gcode_files = [n for n in namelist if n.startswith("Metadata/plate_") and n.endswith(".gcode")]

            # If no gcode is present (source-only or unsliced), fall back to plate JSON/PNG
            plate_indices: list[int] = []
            if gcode_files:
                # Extract plate indices from gcode filenames
                for gf in gcode_files:
                    # "Metadata/plate_5.gcode" -> 5
                    try:
                        # Remove "Metadata/plate_" and ".gcode"
                        plate_str = gf[15:-6]
                        plate_indices.append(int(plate_str))
                    except ValueError:
                        pass  # Skip gcode file with non-numeric plate index
            else:
                plate_json_files = [n for n in namelist if n.startswith("Metadata/plate_") and n.endswith(".json")]
                plate_png_files = [
                    n
                    for n in namelist
                    if n.startswith("Metadata/plate_")
                    and n.endswith(".png")
                    and "_small" not in n
                    and "no_light" not in n
                ]
                plate_name_candidates = plate_json_files + plate_png_files
                plate_re = re.compile(r"^Metadata/plate_(\d+)\.(json|png)$")
                seen_indices: set[int] = set()
                for name in plate_name_candidates:
                    match = plate_re.match(name)
                    if match:
                        try:
                            index = int(match.group(1))
                        except ValueError:
                            continue
                        if index in seen_indices:
                            continue
                        seen_indices.add(index)
                        plate_indices.append(index)

            if not plate_indices:
                return {
                    "archive_id": archive_id,
                    "filename": archive.filename,
                    "plates": [],
                    "is_multi_plate": False,
                    **recipe_metadata,
                }

            plate_indices.sort()

            # Parse model_settings.config for plate names + object assignments
            # Plate names are stored with plater_id and plater_name keys
            plate_names = {}  # plater_id -> name
            plate_object_ids: dict[int, list[str]] = {}
            object_names_by_id: dict[str, str] = {}
            if "Metadata/model_settings.config" in namelist:
                try:
                    model_content = zf.read("Metadata/model_settings.config").decode()
                    model_root = ET.fromstring(model_content)
                    plate_names, plate_object_ids, object_names_by_id = model_plate_names_and_objects(model_root)
                except Exception:
                    pass  # model_settings.config parsing is optional

            # Parse slice_info.config for plate metadata
            plate_metadata = {}  # plate_index -> {filaments, prediction, weight, name, objects}
            if "Metadata/slice_info.config" in namelist:
                content = zf.read("Metadata/slice_info.config").decode()
                root = ET.fromstring(content)

                for plate_elem in root.findall(".//plate"):
                    plate_info = {
                        "filaments": [],
                        "prediction": None,
                        "weight": None,
                        "name": None,
                        "objects": [],
                        "bed_type": None,
                    }

                    # Get plate index from metadata
                    plate_index = None
                    for meta in plate_elem.findall("metadata"):
                        key = meta.get("key")
                        value = meta.get("value")
                        if key == "index" and value:
                            try:
                                plate_index = int(value)
                            except ValueError:
                                pass  # Skip plate with non-numeric index
                        elif key == "prediction" and value:
                            try:
                                plate_info["prediction"] = int(value)
                            except ValueError:
                                pass  # Skip non-numeric print time prediction
                        elif key == "weight" and value:
                            try:
                                plate_info["weight"] = float(value)
                            except ValueError:
                                pass  # Skip non-numeric filament weight
                        elif key == "curr_bed_type" and value:
                            # Per-plate bed type so the PrintModal can show the
                            # right plate alongside each option (#1281).
                            plate_info["bed_type"] = value.strip()

                    # Get filaments used in this plate
                    for filament_elem in plate_elem.findall("filament"):
                        filament_id = filament_elem.get("id")
                        filament_type = filament_elem.get("type", "")
                        filament_color = filament_elem.get("color", "")
                        used_g = filament_elem.get("used_g", "0")
                        used_m = filament_elem.get("used_m", "0")

                        try:
                            used_grams = float(used_g)
                        except (ValueError, TypeError):
                            used_grams = 0

                        if slice_filament_is_used(filament_elem, used_grams) and filament_id:
                            plate_info["filaments"].append(
                                {
                                    "slot_id": int(filament_id),
                                    "type": filament_type,
                                    "color": filament_color,
                                    "used_grams": round(used_grams, 1),
                                    "tray_info_idx": filament_elem.get("tray_info_idx") or "",
                                    "used_meters": float(used_m) if used_m else 0,
                                }
                            )

                    # Sort filaments by slot ID
                    plate_info["filaments"].sort(key=lambda x: x["slot_id"])

                    # Collect all object names on this plate
                    for obj_elem in plate_elem.findall("object"):
                        obj_name = obj_elem.get("name")
                        if obj_name and obj_name not in plate_info["objects"]:
                            plate_info["objects"].append(obj_name)

                    # Set plate name: prefer custom name from model_settings.config,
                    # fall back to first object name if no custom name was set
                    if plate_index is not None:
                        custom_name = plate_names.get(plate_index)
                        if custom_name:
                            plate_info["name"] = custom_name
                        else:
                            # Fall back to first object name as hint
                            if plate_info["objects"]:
                                plate_info["name"] = plate_info["objects"][0]

                        plate_metadata[plate_index] = plate_info

            # Parse plate_*.json for object lists when slice_info is missing
            plate_json_objects: dict[int, list[str]] = {}
            for name in namelist:
                match = re.match(r"^Metadata/plate_(\d+)\.json$", name)
                if not match:
                    continue
                try:
                    plate_index = int(match.group(1))
                except ValueError:
                    continue
                try:
                    payload = json.loads(zf.read(name).decode())
                    bbox_objects = payload.get("bbox_objects", [])
                    names = []
                    for obj in bbox_objects:
                        obj_name = obj.get("name") if isinstance(obj, dict) else None
                        if obj_name and obj_name not in names:
                            names.append(obj_name)
                    if names:
                        plate_json_objects[plate_index] = names
                except Exception:
                    continue

            # Build plate list
            for idx in plate_indices:
                meta = plate_metadata.get(idx, {})
                has_thumbnail = f"Metadata/plate_{idx}.png" in namelist
                objects = meta.get("objects", [])
                if not objects:
                    objects = plate_json_objects.get(idx, [])
                if not objects and plate_object_ids.get(idx):
                    objects = [
                        object_names_by_id.get(obj_id, f"Object {obj_id}") for obj_id in plate_object_ids.get(idx, [])
                    ]

                plate_name = meta.get("name")
                if not plate_name:
                    plate_name = plate_names.get(idx)
                if not plate_name and objects:
                    plate_name = objects[0]

                plates.append(
                    {
                        "index": idx,
                        "name": plate_name,
                        "objects": objects,
                        "object_count": len(objects),
                        "has_thumbnail": has_thumbnail,
                        "thumbnail_url": f"/api/v1/archives/{archive_id}/plate-thumbnail/{idx}"
                        if has_thumbnail
                        else None,
                        "print_time_seconds": meta.get("prediction"),
                        "filament_used_grams": meta.get("weight"),
                        "filaments": meta.get("filaments", []),
                        "bed_type": meta.get("bed_type"),
                    }
                )

    except Exception as e:
        logger.warning("Failed to parse plates from archive %s: %s", archive_id, e)

    # Has gcode iff the plate list was built from .gcode filenames (as opposed
    # to the JSON/PNG fallback for source-only 3MF projects). Callers that need
    # to preview gcode — the viewer, skip-objects — can gate on this instead of
    # 404-ing on every plate request.
    has_gcode = bool(gcode_files)
    return {
        "archive_id": archive_id,
        "filename": archive.filename,
        "plates": plates,
        "is_multi_plate": len(plates) > 1,
        "has_gcode": has_gcode,
        "embedded_printer": embedded_presets["printer"],
        "embedded_process": embedded_presets["process"],
        **recipe_metadata,
    }


@router.get("/{archive_id}/plate-thumbnail/{plate_index}")
async def get_plate_thumbnail(
    archive_id: int,
    plate_index: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_media_token_ownership(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Get the thumbnail image for a specific plate.

    Requires a media token query param (?token=xxx) when auth is enabled.
    """
    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)
    if not archive:
        raise HTTPException(404, "Archive not found")

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "Archive file not found")

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            thumb_path = f"Metadata/plate_{plate_index}.png"
            if thumb_path in zf.namelist():
                data = zf.read(thumb_path)
                return Response(content=data, media_type="image/png")
    except Exception:
        pass  # Fall through to 404 if archive is unreadable or thumbnail missing

    raise HTTPException(404, f"Thumbnail for plate {plate_index} not found")


async def _try_preview_slice_filaments(
    db: AsyncSession,
    *,
    kind: str,
    source_id: int,
    plate_id: int,
    file_path: Path,
    request_id: str | None = None,
) -> list[dict] | None:
    """Run a preview slice via the user's configured sidecar so the filament
    list endpoint can return real per-plate filaments for unsliced project
    files. Returns ``None`` on any failure — the caller falls back to the
    painted-face heuristic. ``request_id`` flows through to the sidecar
    for live progress on the SliceModal's inline spinner + toast.
    """
    from backend.app.api.routes.settings import get_setting
    from backend.app.services.slice_preview import get_preview_filaments

    preferred = (await get_setting(db, "preferred_slicer")) or "bambu_studio"
    if preferred == "orcaslicer":
        configured = await get_setting(db, "orcaslicer_api_url")
        api_url = (configured or settings.slicer_api_url).strip()
    elif preferred == "bambu_studio":
        configured = await get_setting(db, "bambu_studio_api_url")
        api_url = (configured or settings.bambu_studio_api_url).strip()
    else:
        return None
    if not api_url:
        return None

    try:
        file_bytes = file_path.read_bytes()
    except OSError:
        return None
    return await get_preview_filaments(
        kind=kind,
        source_id=source_id,
        plate_id=plate_id,
        file_bytes=file_bytes,
        file_name=file_path.name,
        api_url=api_url,
        request_id=request_id,
    )


@router.get("/{archive_id}/filament-requirements")
async def get_filament_requirements(
    archive_id: int,
    plate_id: int | None = None,
    request_id: str | None = None,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Get filament requirements from the archived 3MF file.

    Returns the filaments used in this print with their slot IDs, types, colors,
    and usage amounts. This can be compared with current AMS state before reprinting.

    Args:
        archive_id: The archive ID
        plate_id: Optional plate index to filter filaments for (for multi-plate files)
    """
    import defusedxml.ElementTree as ET

    service = ArchiveService(db)
    archive = await _ensure_archive_history_visible(db, await service.get_archive(archive_id), auth_result)

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "Archive file not found")

    filaments = []

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            # Parse slice_info.config for filament requirements
            if "Metadata/slice_info.config" in zf.namelist():
                content = zf.read("Metadata/slice_info.config").decode()
                root = ET.fromstring(content)

                # If plate_id is specified, find filaments for that specific plate
                if plate_id is not None:
                    # Find the plate element with matching index
                    for plate_elem in root.findall(".//plate"):
                        plate_index = None
                        for meta in plate_elem.findall("metadata"):
                            if meta.get("key") == "index":
                                try:
                                    plate_index = int(meta.get("value", "0"))
                                except ValueError:
                                    pass  # Skip plate with non-numeric index metadata
                                break

                        if plate_index == plate_id:
                            # Extract filaments from this plate element
                            for filament_elem in plate_elem.findall("filament"):
                                filament_id = filament_elem.get("id")
                                filament_type = filament_elem.get("type", "")
                                filament_color = filament_elem.get("color", "")
                                used_g = filament_elem.get("used_g", "0")
                                used_m = filament_elem.get("used_m", "0")

                                tray_info_idx = filament_elem.get("tray_info_idx", "")

                                try:
                                    used_grams = float(used_g)
                                except (ValueError, TypeError):
                                    used_grams = 0

                                if slice_filament_is_used(filament_elem, used_grams) and filament_id:
                                    filaments.append(
                                        {
                                            "slot_id": int(filament_id),
                                            "type": filament_type,
                                            "color": filament_color,
                                            "used_grams": round(used_grams, 1),
                                            "used_meters": float(used_m) if used_m else 0,
                                            "tray_info_idx": tray_info_idx,
                                            "used_in_plate": True,
                                        }
                                    )
                            break
                else:
                    # Single-plate files may not have a plate ID.
                    for filament_elem in root.findall(".//filament"):
                        filament_id = filament_elem.get("id")
                        filament_type = filament_elem.get("type", "")
                        filament_color = filament_elem.get("color", "")
                        used_g = filament_elem.get("used_g", "0")
                        used_m = filament_elem.get("used_m", "0")

                        tray_info_idx = filament_elem.get("tray_info_idx", "")

                        # Only include filaments that are actually used
                        try:
                            used_grams = float(used_g)
                        except (ValueError, TypeError):
                            used_grams = 0

                        if slice_filament_is_used(filament_elem, used_grams) and filament_id:
                            filaments.append(
                                {
                                    "slot_id": int(filament_id),
                                    "type": filament_type,
                                    "color": filament_color,
                                    "used_grams": round(used_grams, 1),
                                    "used_meters": float(used_m) if used_m else 0,
                                    "tray_info_idx": tray_info_idx,
                                    "used_in_plate": True,
                                }
                            )

            # Keep all project slots for CLI defaults. Mark the ones
            # used by the source plate, falling back to the preview.
            if not filaments:
                project_filaments = extract_project_filaments_from_3mf(zf)
                used_slot_ids: set[int] = set()
                if project_filaments and plate_id is not None:
                    used_slot_ids = extract_source_filament_slots(zf, plate_id)
                    if not used_slot_ids:
                        preview = await _try_preview_slice_filaments(
                            db,
                            kind="archive",
                            source_id=archive_id,
                            plate_id=plate_id,
                            file_path=file_path,
                            request_id=request_id,
                        )
                        if preview:
                            used_slot_ids = {f["slot_id"] for f in preview} | extract_support_filament_slots_from_3mf(
                                zf
                            )
                fallback_all_used = not used_slot_ids
                for f in project_filaments:
                    f["used_in_plate"] = fallback_all_used or f["slot_id"] in used_slot_ids
                filaments = project_filaments

            filaments.sort(key=lambda x: x["slot_id"])
            nozzle_mapping = extract_nozzle_mapping_from_3mf(zf, plate_id=plate_id)
            if nozzle_mapping:
                for filament in filaments:
                    filament["nozzle_id"] = nozzle_mapping.get(filament["slot_id"])

    except Exception as e:
        logger.warning("Failed to parse filament requirements from archive %s: %s", archive_id, e)

    return {
        "archive_id": archive_id,
        "filename": archive.filename,
        "plate_id": plate_id,
        "filaments": filaments,
    }


@router.post("/{archive_id}/slice", status_code=202)
async def slice_archive(
    archive_id: int,
    request: SliceRequest,
    db: AsyncSession = DB_SESSION,
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.LIBRARY_UPLOAD),
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Enqueue a slice job for an archive's source. Returns 202 + job_id;
    the slice runs in the background, the caller polls `GET /slice-jobs/{id}`.

    Source preference: ``source_3mf_path`` (the un-sliced project file the
    user originally sent to slice) → ``file_path`` (the sliced 3MF/gcode that
    actually printed).
    """
    from backend.app.api.routes.library import guard_nozzle_class_reslice, slice_and_persist_as_archive
    from backend.app.core.database import async_session
    from backend.app.services.slice_dispatch import (
        http_exception_to_job_error,
        slice_dispatch,
    )

    visibility = await resolve_row_visibility(db, auth_result.user, auth_result.api_key)
    archive = await require_archive_source(db, archive_id, visibility)

    src_relative = archive.source_3mf_path or archive.file_path
    if not src_relative:
        raise HTTPException(
            status_code=400,
            detail="Archive has no source file to slice",
        )

    src_path = (
        Path(settings.base_dir) / src_relative
    )  # SEC-PATH-OK: src_relative is archive.source_3mf_path from DB, set by _resolve_source_3mf_path which already does resolve+relative_to containment
    if not src_path.exists():
        raise HTTPException(status_code=404, detail="Archive source file missing on disk")

    raw_filename = archive.filename or src_path.name
    if not is_server_sliceable_filename(raw_filename):
        raise HTTPException(
            status_code=400,
            detail=unsliceable_detail(raw_filename, subject="Archive's source file"),
        )

    # Match the library route: derive the sliced output's filename from
    # `print_name` when set, so the new archive row's display name lines
    # up with the source's display.
    src_ext = Path(raw_filename).suffix.lower() or ".3mf"
    src_filename = (
        f"{archive.print_name.strip()}{src_ext}" if archive.print_name and archive.print_name.strip() else raw_filename
    )

    model_bytes = src_path.read_bytes()
    archive_id_local = archive.id
    user_id = current_user.id if current_user else None

    # Block a cross-nozzle-class re-slice (single-nozzle <-> H2D) up front —
    # BambuStudio's multi-extruder validator would otherwise reject it with a
    # cryptic error. No-op for same-class or un-sliced sources.
    await guard_nozzle_class_reslice(db, current_user, request, archive.sliced_for_model)

    async def _run(job_id: int):
        async with async_session() as task_db:
            # Re-fetch the source archive on the background-task session.
            src_archive = await task_db.get(PrintArchive, archive_id_local)
            if src_archive is None:
                raise http_exception_to_job_error(
                    HTTPException(status_code=404, detail="Archive disappeared during slice")
                )
            try:
                response = await slice_and_persist_as_archive(
                    task_db,
                    model_bytes=model_bytes,
                    model_filename=src_filename,
                    request=request,
                    source_archive=src_archive,
                    current_user_id=user_id,
                    job_id=job_id,
                )
            except HTTPException as exc:
                raise http_exception_to_job_error(exc) from exc
        return response.model_dump()

    job = await slice_dispatch.enqueue(
        kind="archive",
        source_id=archive.id,
        source_name=archive.print_name or archive.filename or f"archive {archive.id}",
        owner_id=visibility.user.id if visibility.user is not None else None,
        run=_run,
    )
    return {
        "job_id": job.id,
        "status": job.status,
        "status_url": f"/api/v1/slice-jobs/{job.id}",
    }


@router.post("/{archive_id}/reprint")
async def reprint_archive(
    archive_id: int,
    printer_id: int,
    # SECURITY.md SEC-AUTH-1: every route either has an explicit auth dep or
    # is in the route-auth-coverage allowlist. Gating the deprecation stub on
    # QUEUE_CREATE matches the replacement route (POST /queue/) and means
    # anonymous callers bounce at auth instead of seeing the deprecation
    # message — leaking "this route exists" to unauthenticated callers is
    # exactly the shape the backstop guards against.
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    """Legacy direct reprint endpoint. Use POST /queue/ instead."""
    logger.warning(
        "Gone API used: POST /archives/%s/reprint?printer_id=%s; use POST /queue/ instead",
        archive_id,
        printer_id,
    )
    raise HTTPException(
        status_code=410,
        detail="Direct archive reprint has been removed. Create a print queue item with POST /queue/.",
    )


# Project Page API


@router.get("/{archive_id}/project-page")
async def get_project_page(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Get the project page data from the 3MF file."""
    from backend.app.schemas.archive import ProjectPageResponse
    from backend.app.services.archive import ProjectPageParser

    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "Archive file not found")

    parser = ProjectPageParser(file_path)
    data = parser.parse(archive_id)

    return ProjectPageResponse(**data)


@router.patch("/{archive_id}/project-page")
async def update_project_page(
    archive_id: int,
    update_data: dict,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_UPDATE_ALL, Permission.ARCHIVES_UPDATE_OWN, include_api_key=True
        )
    ),
):
    """Update project page metadata in the 3MF file."""
    from backend.app.services.archive import ProjectPageParser

    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "Archive file not found")

    parser = ProjectPageParser(file_path)
    success = parser.update_metadata(update_data)

    if not success:
        raise HTTPException(500, "Failed to update project page")

    # Return updated data
    data = parser.parse(archive_id)
    return data


@router.get("/{archive_id}/project-image/{image_path:path}")
async def get_project_image(
    archive_id: int,
    image_path: str,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_media_token_ownership(Permission.ARCHIVES_READ_ALL, Permission.ARCHIVES_READ_OWN, include_api_key=True)
    ),
):
    """Get an image from the 3MF project page.

    Requires a media token query param (?token=xxx) when auth is enabled.
    """
    from backend.app.services.archive import ProjectPageParser

    service = ArchiveService(db)
    archive = _ensure_archive_visible(await service.get_archive(archive_id), auth_result)
    if not archive:
        raise HTTPException(404, "Archive not found")

    file_path = settings.base_dir / archive.file_path
    if not file_path.is_file():
        raise HTTPException(404, "Archive file not found")

    parser = ProjectPageParser(file_path)
    result = parser.get_image(image_path)

    if not result:
        raise HTTPException(404, "Image not found in 3MF file")

    image_data, content_type = result
    return Response(
        content=image_data,
        media_type=content_type,
        headers={"Cache-Control": "max-age=3600"},
    )


# Source 3MF API (Original Project Files)


def _resolve_source_3mf_path(archive: PrintArchive, source_filename: str) -> Path:
    """Resolve where to write a source 3MF for ``archive``.

    Normal archives nest the source under ``<archive_file_dir>/source/``.
    "Fallback" archives (created in main.py when MQTT reports a print start
    but PrintOps never saw the source 3MF — cloud / Handy / pre-existing
    SD-card prints) carry ``file_path=""``. Joining that with ``base_dir``
    via the ``/`` operator silently yields ``base_dir`` itself, whose parent
    is ``base_dir.parent`` — which sent the upload to ``/app/source/`` and
    raised a 500 on the final ``relative_to`` (#1531). Fallback archives
    now land under ``<base_dir>/archive/no_source/<archive_id>/`` instead,
    which stays inside the data volume and remains addressable by every
    read site that does ``base_dir / archive.source_3mf_path``.

    The resolved directory is asserted to be inside ``base_dir`` even when
    ``archive.file_path`` is populated, so a row corrupted by an old import
    or manual SQL edit fails with a clear 500 instead of writing outside
    the data volume.
    """
    if archive.file_path:
        archive_file = settings.base_dir / archive.file_path
        source_dir = archive_file.parent / "source"
    else:
        source_dir = settings.base_dir / "archive" / "no_source" / str(archive.id)

    # Containment check via resolve() — catches absolute file_path, `..`
    # traversal, and any other shape that escapes the data volume — but we
    # return the *literal* source_dir below. Resolving the returned path
    # would canonicalise away a symlinked DATA_DIR (legitimate on TrueNAS /
    # QNAP / Synology storage pools, and any `-v /symlink:/app/data`
    # mount), which would then make the caller's
    # ``source_path.relative_to(settings.base_dir)`` raise because the
    # left side is canonical and the right is the symlink path.
    try:
        source_dir.resolve().relative_to(settings.base_dir.resolve())
    except ValueError as exc:
        raise HTTPException(
            500,
            f"Archive {archive.id} resolves to a path outside the data directory; cannot attach source.",
        ) from exc

    source_dir.mkdir(parents=True, exist_ok=True)
    return (
        source_dir / source_filename
    )  # SEC-PATH-OK: callers pass _safe_filename(...) basename-stripped; source_dir resolve+relative_to checked above


@router.post("/{archive_id}/source")
async def upload_source_3mf(
    archive_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_UPDATE_ALL, Permission.ARCHIVES_UPDATE_OWN, include_api_key=True
        )
    ),
):
    """Upload the original source 3MF project file for an archive."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    if not file.filename or not file.filename.endswith(".3mf"):
        raise HTTPException(400, "File must be a .3mf file")

    # Save the source 3MF file - preserve original filename, strip directory components
    source_filename = _safe_filename(file.filename)
    source_path = _resolve_source_3mf_path(archive, source_filename)

    try:
        content = await read_upload_limited(file)
    except ArchiveBudgetError as exc:
        raise HTTPException(413, str(exc)) from exc
    # #1401: validate zip header on source 3MF uploads too — source files
    # are uploaded for reprint and slicing, so an invalid one breaks the
    # same downstream paths as a bad sliced file.
    from backend.app.api.routes.library import validate_print_file_upload

    validate_print_file_upload(file.filename, content)
    if archive.source_3mf_path:
        old_source_path = settings.base_dir / archive.source_3mf_path
        if old_source_path.exists():
            old_source_path.unlink()
    source_path.write_bytes(content)

    # Update archive with source path (relative to base_dir)
    archive.source_3mf_path = source_path.relative_to(settings.base_dir).as_posix()

    await db.commit()
    await db.refresh(archive)

    return {
        "status": "uploaded",
        "source_3mf_path": archive.source_3mf_path,
        "filename": source_filename,
    }


@router.get("/{archive_id}/source")
async def download_source_3mf(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Download the source 3MF project file."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)

    if not archive.source_3mf_path:
        raise HTTPException(404, "No source 3MF attached to this archive")

    source_path = settings.base_dir / archive.source_3mf_path
    if not source_path.exists():
        raise HTTPException(404, "Source 3MF file not found on disk")

    # Use the actual filename from the path
    filename = source_path.name

    return FileResponse(
        path=source_path,
        filename=filename,
        media_type="application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
    )


@router.get("/{archive_id}/source/{filename}")
async def download_source_3mf_for_slicer(
    archive_id: int,
    filename: str,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Download source 3MF with filename in URL."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)

    if not archive.source_3mf_path:
        raise HTTPException(404, "No source 3MF attached to this archive")

    source_path = settings.base_dir / archive.source_3mf_path
    if not source_path.exists():
        raise HTTPException(404, "Source 3MF file not found on disk")

    return FileResponse(
        path=source_path,
        filename=filename if filename.endswith(".3mf") else f"{filename}.3mf",
        media_type="application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
    )


@router.post("/{archive_id}/source-slicer-token")
async def create_source_slicer_token(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Create a short-lived download token for opening source 3MF in slicer."""
    from backend.app.core.auth import create_slicer_download_token

    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    if not archive.source_3mf_path:
        raise HTTPException(404, "No source 3MF attached to this archive")

    token = await create_slicer_download_token("source", archive_id)
    return {"token": token}


@router.get("/{archive_id}/source-dl/{token}/{filename}")
async def download_source_3mf_for_slicer_with_token(
    archive_id: int,
    token: str,
    filename: str,
    db: AsyncSession = DB_SESSION,
):
    """Download source 3MF using a slicer download token.

    Token-authenticated (no auth headers needed). The token is short-lived
    and reusable within its TTL, created by POST /{archive_id}/source-slicer-token.
    """
    from backend.app.core.auth import verify_slicer_download_token

    if not await verify_slicer_download_token(token, "source", archive_id, single_use=False):
        raise HTTPException(403, "Invalid or expired download token")

    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = result.scalar_one_or_none()
    if not archive or archive.deleted_at is not None:
        raise HTTPException(404, "Archive not found")

    if not archive.source_3mf_path:
        raise HTTPException(404, "No source 3MF attached to this archive")

    source_path = settings.base_dir / archive.source_3mf_path
    if not source_path.exists():
        raise HTTPException(404, "Source 3MF file not found on disk")

    return FileResponse(
        path=source_path,
        filename=filename if filename.endswith(".3mf") else f"{filename}.3mf",
        media_type="application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
    )


@router.post("/upload-source")
async def upload_source_3mf_by_name(
    file: UploadFile = File(...),
    print_name: str = Query(None, description="Match archive by print name"),
    db: AsyncSession = DB_SESSION,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.ARCHIVES_UPDATE_ALL)),
):
    """Upload source 3MF and match to archive by print name.

    This endpoint is designed for slicer post-processing scripts.
    It finds the most recent archive matching the print name and attaches the source.
    """
    if not file.filename or not file.filename.endswith(".3mf"):
        raise HTTPException(400, "File must be a .3mf file")

    safe_filename = _safe_filename(file.filename)

    # Derive print name from filename if not provided
    if not print_name:
        # Remove .3mf extension and common suffixes
        print_name = safe_filename.rsplit(".3mf", 1)[0]
        # Remove _source suffix if present
        if print_name.endswith("_source"):
            print_name = print_name[:-7]

    # Match the newest visible row at each level, from exact name to partial.
    query = (
        select(PrintArchive)
        .where(PrintArchive.deleted_at.is_(None), *whole_archive_conditions(access))
        .order_by(PrintArchive.created_at.desc())
        .limit(1)
    )
    archive = None
    for match in (
        PrintArchive.print_name == print_name,
        PrintArchive.filename.like(f"{print_name}%"),
        PrintArchive.print_name.ilike(f"%{print_name}%"),
    ):
        archive = await db.scalar(query.where(match))
        if archive is not None:
            break

    if not archive:
        raise HTTPException(404, f"No archive found matching '{print_name}'")

    # Save the source 3MF file - preserve original filename, strip directory components
    source_filename = safe_filename
    source_path = _resolve_source_3mf_path(archive, source_filename)

    try:
        content = await read_upload_limited(file)
    except ArchiveBudgetError as exc:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)) from exc
    # #1401: same zip-header check as the other upload routes — the
    # match-by-name endpoint is used by slicer post-processing scripts,
    # so a misconfigured script is exactly how a bad 3MF would slip in.
    from backend.app.api.routes.library import validate_print_file_upload

    validate_print_file_upload(file.filename, content)

    # Replace the old source only after the new payload passed all checks.
    if archive.source_3mf_path:
        old_source_path = settings.base_dir / archive.source_3mf_path
        if old_source_path.exists() and old_source_path != source_path:
            old_source_path.unlink()
    source_path.write_bytes(content)

    # Update archive with source path
    archive.source_3mf_path = source_path.relative_to(settings.base_dir).as_posix()
    await db.commit()
    await db.refresh(archive)

    return {
        "status": "uploaded",
        "archive_id": archive.id,
        "archive_name": archive.print_name or archive.filename,
        "source_3mf_path": archive.source_3mf_path,
        "filename": source_filename,
    }


@router.delete("/{archive_id}/source")
async def delete_source_3mf(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_DELETE_ALL, Permission.ARCHIVES_DELETE_OWN, include_api_key=True
        )
    ),
):
    """Delete the source 3MF project file from an archive."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    if not archive.source_3mf_path:
        raise HTTPException(404, "No source 3MF attached to this archive")

    # Delete the file
    source_path = settings.base_dir / archive.source_3mf_path
    if source_path.exists():
        source_path.unlink()

    # Clear the path in database
    archive.source_3mf_path = None
    await db.commit()

    return {"status": "deleted"}


# F3D API (Fusion 360 Design Files)


@router.post("/{archive_id}/f3d")
async def upload_f3d(
    archive_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_UPDATE_ALL, Permission.ARCHIVES_UPDATE_OWN, include_api_key=True
        )
    ),
):
    """Upload a Fusion 360 design file for an archive."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    if not file.filename or not file.filename.endswith(".f3d"):
        raise HTTPException(400, "File must be a .f3d file")

    # Get archive directory and create f3d subdirectory
    file_path = settings.base_dir / archive.file_path
    archive_dir = file_path.parent
    f3d_dir = archive_dir / "f3d"
    f3d_dir.mkdir(exist_ok=True)

    # Delete old F3D file if exists
    if archive.f3d_path:
        old_f3d_path = settings.base_dir / archive.f3d_path
        if old_f3d_path.exists():
            old_f3d_path.unlink()

    # Save the F3D file - preserve original filename, strip directory components
    f3d_filename = _safe_filename(file.filename)
    f3d_path = f3d_dir / f3d_filename  # SEC-PATH-OK: f3d_filename = _safe_filename(...) basename-stripped above

    try:
        content = await read_upload_limited(file)
    except ArchiveBudgetError as exc:
        raise HTTPException(413, str(exc)) from exc
    f3d_path.write_bytes(content)

    # Update archive with F3D path (relative to base_dir)
    archive.f3d_path = str(f3d_path.relative_to(settings.base_dir))

    await db.commit()
    await db.refresh(archive)

    return {
        "status": "uploaded",
        "f3d_path": archive.f3d_path,
        "filename": f3d_filename,
    }


@router.get("/{archive_id}/f3d")
async def download_f3d(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_READ_ALL,
            Permission.ARCHIVES_READ_OWN,
            include_api_key=True,
        )
    ),
):
    """Download the Fusion 360 design file."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)

    if not archive.f3d_path:
        raise HTTPException(404, "No F3D file attached to this archive")

    f3d_path = settings.base_dir / archive.f3d_path
    if not f3d_path.exists():
        raise HTTPException(404, "F3D file not found on disk")

    # Use the actual filename from the path
    filename = f3d_path.name

    return FileResponse(
        path=f3d_path,
        filename=filename,
        media_type="application/octet-stream",
    )


@router.delete("/{archive_id}/f3d")
async def delete_f3d(
    archive_id: int,
    db: AsyncSession = DB_SESSION,
    auth_result: OwnershipAccess = Depends(
        require_ownership_permission(
            Permission.ARCHIVES_DELETE_ALL, Permission.ARCHIVES_DELETE_OWN, include_api_key=True
        )
    ),
):
    """Delete the Fusion 360 design file from an archive."""
    result = await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))
    archive = _ensure_archive_visible(result.scalar_one_or_none(), auth_result)
    await ensure_whole_archive_visible(db, archive, auth_result)

    if not archive.f3d_path:
        raise HTTPException(404, "No F3D file attached to this archive")

    # Delete the file
    f3d_path = settings.base_dir / archive.f3d_path
    if f3d_path.exists():
        f3d_path.unlink()

    # Clear the path in database
    archive.f3d_path = None
    await db.commit()

    return {"status": "deleted"}
