"""A spool's own preset wins over a Bambu tag's profile (#3514).

When the AMS reads a Bambu Lab tag, the firmware sets the slot to the profile
on the tag ("Bambu PLA Basic"). A spool the user gave its own preset in the
inventory (a tuned copy, another brand's profile) lost that preset on every
load: the tag auto-assign and the re-read of a slot that kept its assignment
only sent the K-profile, so the user had to assign the spool by hand again.

Now, when such a spool's preset resolves to a different filament id than the
slot reports, the preset is sent the way a manual assign sends it. A spool
without a preset of its own, or with the tag's own profile, is left alone, so
its slot keeps the tag-detected state (the eye icon in Bambu Studio); a slot
that gets the spool's preset shows the pen icon, as after a manual assign.

When to decide: on a new load (a tag auto-assign, linking a tag to a spool),
and on a slot that kept its assignment whenever the filament id it reports
changes -- the tag read again after a reload, a Re-read RFID or a printer power
cycle puts the tag's profile back. Not on every AMS push: the printer may
report another id than the one resolved (a printer-side calibration entry is
sent instead), so after a send its answer is taken as the new baseline rather
than decided on, which would loop. Nor on the first report after Bambuddy
starts: the slot was configured before, and a filament picked for it since in
the slicer or on the printer must not be overwritten by a restart. A slot that
reports empty clears its id (``forget_empty_slots``), so loading it again is a
change.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


@dataclass
class _Seen:
    spool_key: str
    tray_info_idx: str | None  # None: decide on the next report, whatever it says
    awaiting_answer: bool = False  # a preset was sent; the next id is the printer's answer


# (printer_id, ams_id, tray_id) -> what the slot last reported, for one spool.
_seen: dict[tuple[int, int, int], _Seen] = {}


def forget_empty_slots(printer_id: int, ams_data: list) -> None:
    """A slot this AMS report shows empty has no filament id: loading it again is a change."""
    for unit in ams_data or []:
        if not isinstance(unit, dict):
            continue
        try:
            ams_id = int(unit.get("id", 0))
        except (TypeError, ValueError):
            continue
        for tray in unit.get("tray") or []:
            if not isinstance(tray, dict) or tray.get("tray_type"):
                continue
            try:
                key = (printer_id, ams_id, int(tray.get("id", 0)))
            except (TypeError, ValueError):
                continue
            seen = _seen.get(key)
            if seen is None:
                # Empty since Bambuddy started: whatever is loaded next is a load,
                # also a spool whose assignment outlived the restart (unlink grace).
                _seen[key] = _Seen("", "")
            else:
                seen.tray_info_idx = ""
                seen.awaiting_answer = False


def _should_decide(key: tuple[int, int, int], spool_key: str, tray_info_idx: str, new_load: bool) -> bool:
    """Record what the slot reports; True when the spool's preset is to be weighed now."""
    seen = _seen.get(key)
    if seen is None or seen.spool_key != spool_key:
        loaded_after_empty = seen is not None and seen.tray_info_idx == ""
        _seen[key] = _Seen(spool_key, tray_info_idx)
        return new_load or loaded_after_empty
    if seen.awaiting_answer:
        seen.tray_info_idx = tray_info_idx
        seen.awaiting_answer = False
        return False
    if seen.tray_info_idx == tray_info_idx:
        return False
    seen.tray_info_idx = tray_info_idx
    return True


def _sent(key: tuple[int, int, int], ok: bool) -> None:
    seen = _seen.get(key)
    if seen is None:
        return
    if ok:
        seen.awaiting_answer = True
    else:
        # Nothing reached the printer: the next report decides again.
        seen.tray_info_idx = None


async def _lookup_user(db: AsyncSession, user_id: int | None, user=None):
    """Whose cloud sign-in resolves the preset: the signed-in user when a route
    has one, else the user who assigned the slot when login is on (#3519);
    otherwise the shared sign-in, as before."""
    if user is not None:
        return user
    if user_id is None:
        return None
    from backend.app.api.routes.inventory import load_preset_lookup_user
    from backend.app.core.auth import is_auth_enabled

    if not await is_auth_enabled(db):
        return None
    return await load_preset_lookup_user(db, user_id)


async def _differs(
    db: AsyncSession,
    *,
    user,
    preset: tuple[str | None, str | None],
    material: str | None,
    current_tray_info_idx: str,
) -> bool:
    """Whether the spool's own preset is not what the tag set.

    Either another filament than the slot reports, or the same filament under
    another preset than Bambu's own for it: a tuned copy of Bambu PLA Matte
    ("PFUS…") keeps the filament id GFA01 that the tag sets with GFSA01. The
    printer reports no setting id for a slot, so the preset is told apart by
    its own id. Only asked on a load or a tag read again, never per report.
    """
    from backend.app.services.slicer_filament_resolver import resolve_slicer_filament

    slicer_filament, slicer_filament_name = preset
    if not slicer_filament:
        return False  # no preset of its own: the tag's profile stays
    tray_info_idx, setting_id, _sub_brand, _type = await resolve_slicer_filament(
        db=db,
        current_user=user,
        slicer_filament=slicer_filament,
        slicer_filament_name=slicer_filament_name,
        material=material,
    )
    # Unresolved (no sign-in for a cloud preset, say): sending would only put a
    # generic profile over the tag's real one, so the tag's stays.
    if not tray_info_idx:
        return False
    if tray_info_idx.strip().upper() != current_tray_info_idx.strip().upper():
        return True
    # Same filament: only a user's own preset is another profile. Bambu's
    # official ones do not all follow the GFxxx -> GFSxxx naming ("Bambu PLA
    # Basic @BBL P1P" is GFSA04_10 for GFA00, #3387), so the id's form is no
    # test; the PFUS / PFCN prefix of a user's or shared preset is.
    return setting_id.upper().startswith(("PFUS", "PFCN"))


def _slot_nozzle(printer_id: int, ams_id: int, tray_id: int):
    from backend.app.services.printer_manager import printer_manager
    from backend.app.services.slot_nozzle import resolve_slot_nozzle

    return resolve_slot_nozzle(
        printer_manager.get_status(printer_id), ams_id, tray_id, printer_manager.get_model(printer_id)
    )


async def _announce(db: AsyncSession, printer_id: int, ams_id: int, tray_id: int) -> None:
    """Commit the slot's new preset row and tell the pages to read it again.

    The slot card names the slot's preset from its row. An auto-assign already
    announced the slot before the preset was sent, and a page that read the
    row then, before this commit, kept the tag's preset name; a slot that kept
    its assignment announces nothing at all. Never raises.
    """
    try:
        await db.commit()
        from backend.app.core.websocket import ws_manager

        await ws_manager.broadcast(
            {"type": "spool_assignment_changed", "printer_id": printer_id, "ams_id": ams_id, "tray_id": tray_id}
        )
    except Exception as exc:
        logger.warning("Slot AMS%d-T%d preset change not announced: %s", ams_id, tray_id, exc)


async def apply_internal_spool_preset(
    db: AsyncSession,
    *,
    printer_id: int,
    ams_id: int,
    tray_id: int,
    spool,
    current_tray: dict,
    new_load: bool,
    assigned_by_user_id: int | None = None,
    user=None,
) -> bool:
    """Send an inventory spool's own preset over the tag's profile (see the module docstring).

    ``new_load``: the spool was just assigned to the slot from its tag. Returns
    True when the preset was sent. Never raises.
    """
    current_idx = str(current_tray.get("tray_info_idx") or "")
    key = (printer_id, ams_id, tray_id)
    if spool is None or not current_idx or not _should_decide(key, f"inventory:{spool.id}", current_idx, new_load):
        return False
    try:
        from backend.app.api.routes.inventory import apply_spool_to_slot_via_mqtt
        from backend.app.services.printer_manager import printer_manager
        from backend.app.services.spool_filament_preset import resolve_spool_preset

        lookup_user = await _lookup_user(db, assigned_by_user_id, user)
        preset = await resolve_spool_preset(
            db,
            spool_id=spool.id,
            printer_model=printer_manager.get_model(printer_id),
            nozzle_diameter=_slot_nozzle(printer_id, ams_id, tray_id).diameter,
            fallback_filament=spool.slicer_filament,
            fallback_name=spool.slicer_filament_name,
        )
        if not await _differs(
            db, user=lookup_user, preset=preset, material=spool.material, current_tray_info_idx=current_idx
        ):
            return False
        sent = await apply_spool_to_slot_via_mqtt(
            db=db,
            current_user=lookup_user,
            spool=spool,
            printer_id=printer_id,
            ams_id=ams_id,
            tray_id=tray_id,
            current_tray_info_idx=current_idx,
            current_tray_type=str(current_tray.get("tray_type") or ""),
            current_tray_sub_brands=str(current_tray.get("tray_sub_brands") or ""),
        )
    except Exception as exc:
        logger.warning("Spool %s preset not applied over the tag on AMS%d-T%d: %s", spool.id, ams_id, tray_id, exc)
        return False
    _sent(key, bool(sent))
    if sent:
        await _announce(db, printer_id, ams_id, tray_id)
        logger.info(
            "Spool %d: its own preset %s applied over the tag's profile on printer %d AMS%d-T%d",
            spool.id,
            preset[0],
            printer_id,
            ams_id,
            tray_id,
        )
    return bool(sent)


async def apply_spoolman_spool_preset(
    db: AsyncSession,
    *,
    printer_id: int,
    ams_id: int,
    tray_id: int,
    spoolman_spool: dict,
    current_tray_info_idx: str,
    new_load: bool,
    assigned_by_user_id: int | None = None,
) -> bool:
    """``apply_internal_spool_preset`` for a Spoolman spool. Never raises."""
    spool_id = spoolman_spool.get("id") if isinstance(spoolman_spool, dict) else None
    if spool_id is None or not current_tray_info_idx:
        return False
    key = (printer_id, ams_id, tray_id)
    if not _should_decide(key, f"spoolman:{spool_id}", current_tray_info_idx, new_load):
        return False
    try:
        from backend.app.api.routes._spoolman_helpers import _map_spoolman_spool
        from backend.app.api.routes.spoolman_inventory import apply_spoolman_spool_to_slot
        from backend.app.services.printer_manager import printer_manager
        from backend.app.services.spool_filament_preset import resolve_spoolman_preset

        mapped = _map_spoolman_spool(spoolman_spool)
        lookup_user = await _lookup_user(db, assigned_by_user_id)
        preset = await resolve_spoolman_preset(
            db,
            spoolman_spool_id=int(spool_id),
            printer_model=printer_manager.get_model(printer_id),
            nozzle_diameter=_slot_nozzle(printer_id, ams_id, tray_id).diameter,
            fallback_filament=mapped.get("slicer_filament"),
            fallback_name=mapped.get("slicer_filament_name"),
        )
        if not await _differs(
            db,
            user=lookup_user,
            preset=preset,
            material=mapped.get("material"),
            current_tray_info_idx=current_tray_info_idx,
        ):
            return False
        sent = await apply_spoolman_spool_to_slot(
            db,
            current_user=lookup_user,
            mapped=mapped,
            spoolman_spool_id=int(spool_id),
            printer_id=printer_id,
            ams_id=ams_id,
            tray_id=tray_id,
        )
    except Exception as exc:
        logger.warning(
            "Spoolman spool %s preset not applied over the tag on AMS%d-T%d: %s", spool_id, ams_id, tray_id, exc
        )
        return False
    _sent(key, bool(sent))
    if sent:
        await _announce(db, printer_id, ams_id, tray_id)
        logger.info(
            "Spoolman spool %s: its own preset %s applied over the tag's profile on printer %d AMS%d-T%d",
            spool_id,
            preset[0],
            printer_id,
            ams_id,
            tray_id,
        )
    return bool(sent)
