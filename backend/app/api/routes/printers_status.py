import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes.cloud import get_stored_token
from backend.app.core.auth import (
    OwnershipAccess,
    RequireOverlayTokenIfAuthEnabled,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
    is_auth_enabled,
    require_permission_with_key,
)
from backend.app.core.auth_camera import create_overlay_stream_grant
from backend.app.core.auth_media import require_overlay_token_if_auth_enabled
from backend.app.core.database import DB_SESSION
from backend.app.core.permissions import Permission
from backend.app.core.row_visibility import RowVisibility, resolve_printer_visibility
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.schemas.printer import (
    DiagnosticRequest,
    FilaSwitchResponse,
    NozzleInfoResponse,
    NozzleRackSlot,
    PrinterControlConnection,
    PrinterDiagnosticResult,
    PrinterStatus,
    PrintOptionsResponse,
    hms_error_responses,
)
from backend.app.services.pause_eta import next_pause
from backend.app.services.preheat_display import preheat_for_printer
from backend.app.services.printer_diagnostic import run_connection_diagnostic
from backend.app.services.printer_manager import (
    drying_screen_only,
    get_derived_status_name,
    resolve_expected_tray,
    resolve_plate_id,
    supports_chamber_heater,
    supports_chamber_temp,
    supports_drying,
    supports_drying_while_printing,
)
from backend.app.services.printer_status_ams import build_ams_units, build_virtual_trays
from backend.app.services.printer_status_slots import backup_trays, extruder_slots
from backend.app.services.runout_tray import nozzle_wiring
from backend.app.services.wled import wled_manager
from backend.app.utils.tray_ids import TrayLayout

logger = logging.getLogger(__name__)
router = APIRouter(tags=["printers"])


class _PrinterManagerProxy:
    def __getattr__(self, name: str):
        from backend.app.api.routes import printers as printers_routes

        return getattr(printers_routes.printer_manager, name)


printer_manager = _PrinterManagerProxy()


@router.get("/{printer_id}/status", response_model=PrinterStatus)
async def get_printer_status(
    printer_id: int,
    access: OwnershipAccess = Depends(require_permission_with_key(Permission.PRINTERS_READ)),
    db: AsyncSession = DB_SESSION,
):
    """Get real-time status of a printer."""
    visibility = await resolve_printer_visibility(db, access, Permission.PRINTERS_READ, printer_id)

    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    return await build_printer_status(db, printer, await printer_cloud_configured(db, visibility))


async def printer_cloud_configured(db: AsyncSession, visibility: RowVisibility) -> bool:
    if visibility.api_key is not None and not visibility.api_key.can_access_cloud:
        return False
    cloud_user = visibility.user
    if cloud_user is None and await is_auth_enabled(db):
        return False
    cloud_token, _cloud_email, _cloud_region = await get_stored_token(db, cloud_user)
    return bool(cloud_token)


async def build_printer_status(db: AsyncSession, printer: Printer, cloud_configured: bool) -> PrinterStatus:
    printer_id = printer.id
    state = printer_manager.get_status(printer_id)
    if not state:
        return PrinterStatus(
            id=printer_id,
            name=printer.name,
            connected=False,
            control_connection=PrinterControlConnection(
                local_status_available=False,
                local_control_available=False,
                developer_lan=None,
                cloud_configured=cloud_configured,
                cloud_device_id=printer.serial_number,
                active_control_path="cloud" if cloud_configured else "none",
            ),
        )

    # Determine cover URL if there's an active print (including paused)
    cover_url = None
    if state.state in ("RUNNING", "PAUSE") and state.gcode_file:
        cover_url = f"/api/v1/printers/{printer_id}/cover"

    # Convert HMS errors to response format
    hms_errors = hms_error_responses(state.hms_errors)

    # Parse AMS data from raw_data
    ams_units = []
    vt_tray = []
    ams_exists = False
    raw_data = state.raw_data or {}

    # Cached active-cycle drying params (filament + target temp) we sent
    # last; Bambu doesn't echo them on the per-tick AMS push, so the badge
    # needs the cache to render "<filament> @ <temp>°C".
    drying_targets = printer_manager.get_drying_targets(printer_id) or {}
    ams_units, ams_exists = build_ams_units(raw_data, state, drying_targets, printer.model)
    vt_tray = build_virtual_trays(raw_data, state, printer.model)
    tray_layout = TrayLayout.from_units(ams_units, vt_tray)

    # Convert nozzle info to response format
    nozzles = [
        NozzleInfoResponse(
            nozzle_type=n.nozzle_type,
            nozzle_diameter=n.nozzle_diameter,
        )
        for n in (state.nozzles or [])
    ]

    # H2C nozzle rack (tool-changer dock positions)
    nozzle_rack = [
        NozzleRackSlot(
            id=n.get("id", 0),
            nozzle_type=n.get("type", ""),
            nozzle_diameter=n.get("diameter", ""),
            wear=n.get("wear"),
            print_time_s=n.get("print_time_s"),
            stat=n.get("stat"),
            max_temp=n.get("max_temp", 0),
            serial_number=n.get("serial_number", ""),
            filament_color=n.get("filament_color", ""),
            filament_id=n.get("filament_id", ""),
            filament_type=n.get("filament_type", ""),
            addr_id=n.get("addr_id"),
        )
        for n in (state.nozzle_rack or [])
    ]

    # Convert print options to response format
    print_options = PrintOptionsResponse(
        spaghetti_detector=state.print_options.spaghetti_detector,
        print_halt=state.print_options.print_halt,
        halt_print_sensitivity=state.print_options.halt_print_sensitivity,
        first_layer_inspector=state.print_options.first_layer_inspector,
        printing_monitor=state.print_options.printing_monitor,
        buildplate_marker_detector=state.print_options.buildplate_marker_detector,
        allow_skip_parts=state.print_options.allow_skip_parts,
        nozzle_clumping_detector=state.print_options.nozzle_clumping_detector,
        nozzle_clumping_sensitivity=state.print_options.nozzle_clumping_sensitivity,
        pileup_detector=state.print_options.pileup_detector,
        pileup_sensitivity=state.print_options.pileup_sensitivity,
        airprint_detector=state.print_options.airprint_detector,
        airprint_sensitivity=state.print_options.airprint_sensitivity,
        auto_recovery_step_loss=state.print_options.auto_recovery_step_loss,
        filament_tangle_detect=state.print_options.filament_tangle_detect,
    )

    # Get AMS mapping from raw_data (which AMS is connected to which nozzle)
    ams_mapping = raw_data.get("ams_mapping", [])
    # Get per-AMS extruder map from state attribute (not raw_data, to avoid race condition
    # where raw_data gets replaced during MQTT updates and ams_extruder_map is temporarily missing)
    ams_extruder_map = state.ams_extruder_map or {}
    logger.debug("API returning ams_mapping: %s, ams_extruder_map: %s", ams_mapping, ams_extruder_map)

    # tray_now from MQTT is already a global tray ID: (ams_id * 4) + slot_id
    # Per OpenBambuAPI docs: 254 = external spool, 255 = no filament, otherwise global tray ID
    # No conversion needed - just use the raw value directly
    tray_now = state.tray_now
    logger.debug("Using tray_now directly as global ID: %s", tray_now)

    # Filter out chamber temp for models that don't have a real sensor
    # P1P, P1S, A1, A1Mini report meaningless chamber_temper values
    temperatures = state.temperatures
    if not supports_chamber_temp(printer.model):
        temperatures = {
            k: v for k, v in temperatures.items() if k not in ("chamber", "chamber_target", "chamber_heating")
        }

    # Resolve the active print's archive + plate (#881 follow-up): lets the
    # printer card show the actual plate name for multi-plate 3MFs instead of
    # just the 3MF filename. Only attempted for active prints, since subtask_id
    # is only meaningful then.
    current_archive_id: int | None = None
    current_run_id: int | None = None
    current_plate_id: int | None = None
    current_backup_trays: dict[int, int] = {}
    if state.state in ("RUNNING", "PAUSE"):
        current_plate_id = resolve_plate_id(state)
        from backend.app.main import _active_prints
        from backend.app.services.running_print_archive import find_running_print

        archive, run = await find_running_print(
            db,
            printer_id,
            state,
            bindings=_active_prints,
            printing_only=False,
            by_name=True,
        )
        current_archive_id = archive.id if archive is not None else None
        if run is not None:
            current_run_id = run.id
            if run.plate_id is not None:
                current_plate_id = run.plate_id
            changes = getattr(state, "tray_change_log", None)
            if run.queue_item_id is not None and state.connected and isinstance(changes, list) and len(changes) > 1:
                raw_mapping = await db.scalar(
                    select(PrintQueueItem.ams_mapping).where(
                        PrintQueueItem.id == run.queue_item_id,
                        PrintQueueItem.printer_id == printer_id,
                        PrintQueueItem.status == "printing",
                        PrintQueueItem.use_ams.is_(True),
                    )
                )
                try:
                    mapping = json.loads(raw_mapping) if raw_mapping else None
                except (TypeError, ValueError):
                    mapping = None
                if isinstance(mapping, list):
                    current_backup_trays = backup_trays(
                        mapping, changes, second_external_holder=any(tray.id == 255 for tray in vt_tray)
                    )

    local_control_available = state.connected and state.developer_mode is not False
    control_connection = PrinterControlConnection(
        local_status_available=state.connected,
        local_control_available=local_control_available,
        developer_lan=state.developer_mode if state else None,
        cloud_configured=cloud_configured,
        cloud_device_id=printer.serial_number,
        active_control_path="local" if local_control_available else "cloud" if cloud_configured else "none",
    )

    return PrinterStatus(
        id=printer_id,
        name=printer.name,
        connected=state.connected,
        state=state.state,
        current_print=state.current_print,
        subtask_name=state.subtask_name,
        gcode_file=state.gcode_file,
        progress=state.progress,
        remaining_time=state.remaining_time,
        next_pause=next_pause(state),
        queue_preheat=preheat_for_printer(printer_id),
        plate_detection_paused=state.state == "PAUSE" and state.plate_detection_paused,
        layer_num=state.layer_num,
        total_layers=state.total_layers,
        temperatures=temperatures,
        cover_url=cover_url,
        hms_errors=hms_errors,
        ams=ams_units,
        ams_exists=ams_exists,
        vt_tray=vt_tray,
        sdcard=state.sdcard,
        store_to_sdcard=state.store_to_sdcard,
        timelapse=state.timelapse,
        ipcam=state.ipcam,
        wifi_signal=state.wifi_signal,
        wired_network=state.wired_network,
        door_open=state.door_open,
        nozzles=nozzles,
        nozzle_rack=nozzle_rack,
        print_options=print_options,
        stg_cur=state.stg_cur,
        stg_cur_name=get_derived_status_name(state, printer.model),
        stg=state.stg,
        airduct_mode=state.airduct_mode,
        speed_level=state.speed_level,
        chamber_light=state.chamber_light,
        active_extruder=state.active_extruder,
        ams_mapping=ams_mapping,
        print_ams_mapping=state.print_ams_mapping,
        ams_extruder_map=ams_extruder_map,
        tray_now=tray_now,
        current_backup_trays=current_backup_trays,
        extruder_slots=extruder_slots(state),
        expected_tray=(
            resolve_expected_tray(
                state.tray_tar,
                [(unit.id, unit.is_ams_ht) for unit in ams_units],
                raw_data.get("mapping"),
                active_extruder=state.active_extruder,
                ams_extruder_map=nozzle_wiring(state),
                tray_layout=tray_layout,
            )
            if state.state == "PAUSE"
            else None
        ),
        previous_tray=(
            resolve_expected_tray(
                state.tray_pre,
                [(unit.id, unit.is_ams_ht) for unit in ams_units],
                raw_data.get("mapping"),
                active_extruder=state.active_extruder,
                ams_extruder_map=nozzle_wiring(state),
                tray_layout=tray_layout,
            )
            if state.state == "PAUSE"
            else None
        ),
        ams_status_main=state.ams_status_main,
        ams_status_sub=state.ams_status_sub,
        mc_print_sub_stage=state.mc_print_sub_stage,
        last_ams_update=state.last_ams_update,
        printable_objects_count=len(state.printable_objects),
        cooling_fan_speed=state.cooling_fan_speed,
        big_fan1_speed=state.big_fan1_speed,
        big_fan2_speed=state.big_fan2_speed,
        heatbreak_fan_speed=state.heatbreak_fan_speed,
        left_aux_fan_speed=getattr(state, "left_aux_fan_speed", None),
        exhaust_fan_present=getattr(state, "exhaust_fan_present", None),
        firmware_version=state.firmware_version,
        developer_mode=state.developer_mode if state else None,
        control_connection=control_connection,
        ams_filament_backup=state.ams_filament_backup if state else None,
        awaiting_plate_clear=printer_manager.is_awaiting_plate_clear(printer_id),
        supports_drying=supports_drying(printer.model, state.firmware_version),
        supports_drying_while_printing=supports_drying_while_printing(printer.model, state.firmware_version),
        drying_screen_only=drying_screen_only(printer.model),
        supports_chamber_heater=supports_chamber_heater(printer.model),
        current_archive_id=current_archive_id,
        current_run_id=current_run_id,
        current_plate_id=current_plate_id,
        fila_switch=(
            FilaSwitchResponse(
                installed=state.fila_switch.installed,
                in_slots=list(state.fila_switch.in_slots),
                out_extruders=list(state.fila_switch.out_extruders),
                stat=state.fila_switch.stat,
                info=state.fila_switch.info,
            )
            if state.fila_switch and state.fila_switch.installed
            else None
        ),
    )


def overlay_temperatures(temperatures: dict | None, chamber_sensor: bool) -> dict[str, float]:
    """Expose actual sensors and only active heating targets; never private MQTT state."""
    import math

    readings = temperatures or {}
    result = {}
    sensors = ("bed", "nozzle", "nozzle_2", "chamber") if chamber_sensor else ("bed", "nozzle", "nozzle_2")
    for sensor in sensors:
        actual = readings.get(sensor)
        if isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(actual):
            continue
        result[sensor] = actual
        target = readings.get(f"{sensor}_target")
        if (
            isinstance(target, (int, float))
            and not isinstance(target, bool)
            and math.isfinite(target)
            and target > actual + 1
            and readings.get(f"{sensor}_heating") is not False
        ):
            result[f"{sensor}_target"] = target
    return result


_overlay_stream_share = Depends(require_overlay_token_if_auth_enabled(allow_legacy_query=False))


@router.post("/{printer_id}/overlay-stream-grant")
async def issue_overlay_stream_grant(
    printer_id: int, response: Response, share_id: int | None = _overlay_stream_share
) -> dict[str, str | None]:
    response.headers["Cache-Control"] = "no-store"
    return {"token": await create_overlay_stream_grant(printer_id, share_id)}


@router.get("/{printer_id}/overlay-status")
async def get_overlay_status(
    printer_id: int,
    _: int | None = RequireOverlayTokenIfAuthEnabled,
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Minimal single-printer status for unauthenticated OBS overlay embeds."""
    from backend.app.api.routes.settings import get_setting

    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    time_format = await get_setting(db, "time_format") or "system"
    state = printer_manager.get_status(printer_id)
    if not state:
        return {
            "id": printer_id,
            "name": printer.name,
            "camera_rotation": printer.camera_rotation or 0,
            "model": printer.model,
            "supports_chamber_sensor": supports_chamber_temp(printer.model),
            "temperatures": {},
            "connected": False,
            "state": None,
            "current_print": None,
            "gcode_file": None,
            "progress": None,
            "remaining_time": None,
            "layer_num": None,
            "total_layers": None,
            "stg_cur_name": None,
            "time_format": time_format,
        }

    return {
        "id": printer_id,
        "name": printer.name,
        "camera_rotation": printer.camera_rotation or 0,
        "model": printer.model,
        "supports_chamber_sensor": supports_chamber_temp(printer.model),
        "temperatures": overlay_temperatures(state.temperatures, supports_chamber_temp(printer.model)),
        "connected": state.connected,
        "state": state.state,
        "current_print": state.current_print,
        "gcode_file": state.gcode_file,
        "progress": state.progress,
        "remaining_time": state.remaining_time,
        "layer_num": state.layer_num,
        "total_layers": state.total_layers,
        "stg_cur_name": get_derived_status_name(state, printer.model),
        "time_format": time_format,
    }


@router.get("/{printer_id}/current-print-user")
async def get_current_print_user(
    printer_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_READ),
    db: AsyncSession = DB_SESSION,
):
    """Get the user who started the current print (for reprint tracking).

    Returns user info if available, empty object otherwise.
    This tracks users for reprints (which bypass the queue).
    For queue-based prints, use the queue item's created_by field instead.
    """
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    user_info = printer_manager.get_current_print_user(printer_id)
    return {"user_id": user_info["user_id"], "username": user_info["username"]} if user_info else {}


@router.post("/{printer_id}/refresh-status")
async def refresh_printer_status(
    printer_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_READ),
    db: AsyncSession = DB_SESSION,
):
    """Request a full status refresh from the printer (sends pushall command)."""
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    success = printer_manager.request_status_update(printer_id)
    if not success:
        raise HTTPException(400, "Printer not connected")

    return {"status": "refresh_requested"}


@router.post("/{printer_id}/connect")
async def connect_printer(
    printer_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    db: AsyncSession = DB_SESSION,
):
    """Manually connect to a printer."""
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    success = await printer_manager.connect_printer(printer)
    return {"connected": success}


@router.post("/{printer_id}/disconnect")
async def disconnect_printer(
    printer_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    db: AsyncSession = DB_SESSION,
):
    """Manually disconnect from a printer."""
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")

    printer_manager.disconnect_printer(printer_id)
    wled_manager.handle_offline(printer_id)
    return {"connected": False}


@router.post("/test")
async def test_printer_connection(
    ip_address: str,
    serial_number: str,
    access_code: str,
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CREATE),
):
    """Test connection to a printer without saving."""
    result = await printer_manager.test_connection(
        ip_address=ip_address,
        serial_number=serial_number,
        access_code=access_code,
    )
    return result


@router.post("/diagnostic", response_model=PrinterDiagnosticResult)
async def diagnose_connection(
    req: DiagnosticRequest,
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CREATE),
):
    """Run connection diagnostics for the Add-Printer flow (printer not yet saved).

    When serial_number + access_code are supplied the MQTT credential check
    also runs; otherwise only the network-level checks are performed.
    """
    return await run_connection_diagnostic(
        req.ip_address,
        serial_number=req.serial_number or None,
        access_code=req.access_code or None,
    )


@router.get("/{printer_id}/diagnostic", response_model=PrinterDiagnosticResult)
async def diagnose_printer(
    printer_id: int,
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_READ),
    db: AsyncSession = DB_SESSION,
):
    """Run connection diagnostics for an existing saved printer.

    On-demand run from the UI: wait up to PUBLISH_WAIT_DEFAULT seconds for the
    printer to publish a status report so a fresh reconnect (counter reset to
    0) isn't reported as `printer_publishing: fail` prematurely. The support
    package code path calls run_connection_diagnostic without the wait so
    bundling stays fast.
    """
    from backend.app.services.printer_diagnostic import PUBLISH_WAIT_DEFAULT

    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(404, "Printer not found")
    # Auth and printer lookup are complete; no DB connection during probes.
    await db.close()
    return await run_connection_diagnostic(
        printer.ip_address,
        printer=printer,
        wait_for_publish_seconds=PUBLISH_WAIT_DEFAULT,
    )
