"""The filaments loaded on the active printers of one model.

Read by the ``/printers/available-filaments`` route and by the slicer's
filament map, so the map does not have to call a route handler and resolve
its dependencies by hand.
"""

from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.printer import Printer
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services.external_spool import matchable_trays
from backend.app.services.inventory_mode import spoolman_owns_assignments
from backend.app.services.printer_manager import printer_manager
from backend.app.services.slot_nozzle import reports_two_nozzles
from backend.app.utils.tray_ids import EXTERNAL_AMS_ID, external_slot_index


async def _assigned_color_names(db: AsyncSession, printer_ids: list[int]) -> dict[tuple[int, int, int], str]:
    """``(printer_id, ams_id, tray_id)`` -> colour name of the inventory spool assigned there (#4093).

    Built-in inventory only: with Spoolman the names are in Spoolman, and
    reading them would need a call to it on every list request.
    """
    if await spoolman_owns_assignments(db):
        return {}
    rows = await db.execute(
        select(SpoolAssignment.printer_id, SpoolAssignment.ams_id, SpoolAssignment.tray_id, Spool.color_name)
        .join(Spool, SpoolAssignment.spool_id == Spool.id)
        .where(SpoolAssignment.printer_id.in_(printer_ids))
    )
    return {(printer_id, ams_id, tray_id): name.strip() for printer_id, ams_id, tray_id, name in rows if name}


async def loaded_filaments(
    db: AsyncSession,
    model: str,
    *,
    allows: Callable[[int], bool],
    location: str | None = None,
    external_only: bool = False,
) -> list[dict]:
    """Deduplicated filaments loaded across the active printers of ``model``.

    ``allows`` limits the printers to the ones the caller may use, usually
    ``PrinterScope.allows``. It is required so that no caller reads every
    printer of the model by leaving it out. ``external_only`` leaves out what is
    in an AMS, and rack printers, as the scheduler does for a job that prints
    from the external spool only (#4128).

    ``color_name`` is the colour name of the inventory spool assigned to the
    tray, None without one. Trays merged into one entry take the first name.
    """
    from backend.app.utils.printer_models import normalize_printer_model, normalize_printer_model_id

    # Normalize model name
    normalized_model = normalize_printer_model(model) or normalize_printer_model_id(model) or model

    query = (
        select(Printer).where(func.lower(Printer.model) == normalized_model.lower()).where(Printer.is_active == True)  # noqa: E712
    )
    if location:
        query = query.where(Printer.location == location)

    result = await db.execute(query)
    printers_list = [p for p in result.scalars().all() if allows(p.id)]

    if not printers_list:
        return []

    # Collect filaments from all matching printers
    # Dedup key includes extruder_id and tray_sub_brands so "PLA Basic" and "PLA Matte" appear separately
    # (type_upper, color_normalized, sub_brands_upper, extruder_id) -> entry
    seen: dict[tuple[str, str, str, int | None], dict] = {}
    color_names = await _assigned_color_names(db, [p.id for p in printers_list])

    for printer in printers_list:
        status = printer_manager.get_status(printer.id)
        if not status:
            continue
        trays = matchable_trays(status.raw_data, external_only)

        # Get ams_extruder_map for dual-nozzle printers
        ams_extruder_map = status.raw_data.get("ams_extruder_map", {})
        # Same signal the scheduler matches with (#2771): without an AMS the map
        # is empty on a dual-nozzle printer too.
        is_dual_nozzle = reports_two_nozzles(status)

        # AMS trays
        for ams_unit in trays.get("ams", []):
            ams_id = str(ams_unit.get("id", 0))
            extruder_id = ams_extruder_map.get(ams_id)
            for index, tray in enumerate(ams_unit.get("tray", [])):
                tray_type = tray.get("tray_type")
                if not tray_type:
                    continue
                tray_color = tray.get("tray_color", "") or "808080"
                # Preserve the full RRGGBBAA so transparent filament (alpha=00)
                # reaches the frontend instead of collapsing to #000000 → black
                # (#1545). Opaque colours still round-trip as #RRGGBB. The
                # dedup key uses the 6-char RGB so two slots that share an RGB
                # but differ only in alpha still merge.
                stripped = tray_color.replace("#", "")
                rgb = stripped[:6].lower() or "808080"
                color = f"#{stripped}"
                tray_info_idx = tray.get("tray_info_idx", "")
                tray_sub_brands = tray.get("tray_sub_brands", "") or ""

                color_name = color_names.get((printer.id, int(ams_id), int(tray.get("id", index))))

                key = (tray_type.upper(), rgb, tray_sub_brands.upper(), extruder_id)
                entry = seen.setdefault(
                    key,
                    {
                        "type": tray_type,
                        "color": color,
                        "tray_info_idx": tray_info_idx,
                        "tray_sub_brands": tray_sub_brands,
                        "extruder_id": extruder_id,
                        "color_name": color_name,
                    },
                )
                entry["color_name"] = entry["color_name"] or color_name

        # External spools (vt_tray)
        for vt in trays.get("vt_tray") or []:
            vt_type = vt.get("tray_type")
            if not vt_type:
                continue
            vt_color = vt.get("tray_color", "") or "808080"
            # Same alpha-preserving handling as the AMS branch — see #1545.
            stripped = vt_color.replace("#", "")
            rgb = stripped[:6].lower() or "808080"
            color = f"#{stripped}"
            tray_info_idx = vt.get("tray_info_idx", "")
            tray_sub_brands = vt.get("tray_sub_brands", "") or ""
            vt_id = int(vt.get("id", 254))
            extruder_id = (255 - vt_id) if is_dual_nozzle else None

            color_name = color_names.get((printer.id, EXTERNAL_AMS_ID, external_slot_index(vt_id)))

            key = (vt_type.upper(), rgb, tray_sub_brands.upper(), extruder_id)
            entry = seen.setdefault(
                key,
                {
                    "type": vt_type,
                    "color": color,
                    "tray_info_idx": tray_info_idx,
                    "tray_sub_brands": tray_sub_brands,
                    "extruder_id": extruder_id,
                    "color_name": color_name,
                },
            )
            entry["color_name"] = entry["color_name"] or color_name

    return list(seen.values())
