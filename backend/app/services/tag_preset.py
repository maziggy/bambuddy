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
and on a slot that kept its assignment when the tag is read again -- a reload,
a Re-read RFID or a printer power cycle puts the tag's profile back. The id the
tag set at the load is kept, and a later change only counts as a tag read when
it brings that id back: a filament picked for the slot in the slicer or on the
printer is left alone. Before any load was seen (Bambuddy restarted since),
the tag's id is unknown: a change to one of Bambu's own ids (GF...) counts, as
a tag only sets those; a custom filament picked for the slot does not. Not on every AMS push:
the printer may report another id than the one resolved (a printer-side
calibration entry is sent instead), so after a send its answer is taken as the
new baseline rather than decided on, which would loop. Nor on the first report
after Bambuddy starts: the slot was configured before, and a filament picked
for it since must not be overwritten by a restart. A slot that reports empty
clears its id (``forget_empty_slots``), so loading it again is a change.

Bambuddy's own Re-read RFID, and the queue's read before a job, decide too when
the id stays the same (``tag_read``): the spool may have been given its preset
while the slot was already on the tag's profile, and the re-read is the obvious
way to apply it (#3514).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


@dataclass
class _Seen:
    spool_key: str
    tray_info_idx: str | None  # None: decide on the next report, whatever it says
    awaiting_answer: bool = False  # a preset was sent; the next id is the printer's answer
    tag_idx: str = ""  # the id the tag set at the load; "" when no load was seen
    sent_idx: str = ""  # the filament id of the preset last sent here
    retried: bool = False  # the send was refused or never applied and was sent again (#4037)
    waiting: bool = False  # a send waits for the AMS to finish a load (#4037)
    settled: bool = False  # that wait is over: the next send goes whatever the AMS reports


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


def _same_id(a: str | None, b: str | None) -> bool:
    return (a or "").strip().upper() == (b or "").strip().upper()


def _can_be_tags(tray_info_idx: str) -> bool:
    """A Bambu tag sets one of Bambu's own filament ids (GFA00, GFL99...)."""
    return tray_info_idx.strip().upper().startswith("GF")


def _is_tag_read(seen: _Seen, tray_info_idx: str) -> bool:
    """Whether ``tray_info_idx`` can be the tag's profile, read again."""
    if seen.tag_idx:
        return _same_id(tray_info_idx, seen.tag_idx)
    # No load seen since Bambuddy started, so the tag's id is not known: any of
    # Bambu's own ids may be it, a custom filament picked for the slot is not.
    return _can_be_tags(tray_info_idx)


def _should_decide(
    key: tuple[int, int, int], spool_key: str, tray_info_idx: str, new_load: bool, tag_read: bool = False
) -> bool:
    """Record what the slot reports; True when the spool's preset is to be weighed now.

    ``tag_read``: Bambuddy read the tag again (Re-read RFID, the queue's read
    before a job), so a slot on the tag's profile is decided on although its
    id did not change.
    """
    seen = _seen.get(key)
    if seen is None or seen.spool_key != spool_key:
        loaded_after_empty = seen is not None and seen.tray_info_idx == ""
        load = new_load or loaded_after_empty
        _seen[key] = _Seen(spool_key, tray_info_idx, tag_idx=tray_info_idx if load else "")
        return load or (tag_read and _can_be_tags(tray_info_idx))
    if seen.tray_info_idx == "":
        # The same spool loaded again after the slot reported empty.
        seen.tray_info_idx = tray_info_idx
        seen.tag_idx = tray_info_idx
        seen.retried = False
        return True
    if tag_read:
        # Not on the tag's profile (the re-read still running, say): the report
        # that brings it back decides instead.
        if not _is_tag_read(seen, tray_info_idx):
            return False
        seen.tray_info_idx = tray_info_idx
        seen.awaiting_answer = False
        return True
    if seen.awaiting_answer:
        if _same_id(tray_info_idx, seen.tray_info_idx):
            return False  # a report from before the printer applied the send
        seen.tray_info_idx = tray_info_idx
        seen.awaiting_answer = False
        # The printer's answer is another id than the tag's (a calibration entry,
        # P...); the tag's own id is the tag read again before the answer came.
        return not _same_id(tray_info_idx, seen.sent_idx) and _is_tag_read(seen, tray_info_idx)
    if _same_id(seen.tray_info_idx, tray_info_idx):
        return False
    seen.tray_info_idx = tray_info_idx
    # Only the tag's profile back is the tag read again: another filament was
    # picked for the slot on purpose and stays.
    return _is_tag_read(seen, tray_info_idx)


def _sent(key: tuple[int, int, int], ok: bool, sent_idx: str = "") -> None:
    seen = _seen.get(key)
    if seen is None:
        return
    if ok:
        seen.awaiting_answer = True
        seen.sent_idx = sent_idx
    else:
        # Nothing reached the printer: the next report decides again.
        seen.tray_info_idx = None


def claim_retry(printer_id: int, ams_id: int, tray_id: int, expected_idx: str) -> bool:
    """True once per load when the preset sent over the tag did not take and is to be sent again (#4037).

    Called when the read-back after a send times out. A printer can refuse the
    send right after it read the tag (a P3C answered result=fail with no reason),
    and the slot then reports the tag's id, which the wait for the printer's
    answer takes for a report from before the send: nothing tried again. Sent
    once more after the read-back window, when the slot has settled. Only for
    this module's own send while it still waits for the printer's answer (a
    report with another id ends the wait), and once per load, so a printer that
    keeps refusing is not sent it again and again. The send itself goes only
    while the slot reports the tag's profile, as after a Re-read RFID.
    """
    seen = _seen.get((printer_id, ams_id, tray_id))
    if (
        seen is None
        or seen.retried
        or not seen.awaiting_answer
        or not seen.sent_idx
        or not _same_id(seen.sent_idx, expected_idx)
    ):
        return False
    seen.retried = True
    return True


# How long a send waits for the AMS to go idle before it goes anyway (#4037).
AMS_SETTLE_TIMEOUT = 300.0
AMS_SETTLE_POLL = 2.0


def _ams_busy(printer_id: int) -> bool:
    """The AMS reports activity: loading, unloading, purging or reading a tag.

    A P3C refuses ``ams_filament_setting`` while it loads (#4037), and keeps
    ``ams_status`` non-zero from the start of a load to the end of the purge
    (#4051).
    """
    from backend.app.services.printer_manager import printer_manager

    main = getattr(printer_manager.get_status(printer_id), "ams_status_main", 0)
    return isinstance(main, int) and not isinstance(main, bool) and main != 0


async def wait_until_ams_settled(printer_id: int) -> None:
    """Return once the AMS is idle, or after ``AMS_SETTLE_TIMEOUT``, so a stuck status holds nothing for ever."""
    deadline = time.monotonic() + AMS_SETTLE_TIMEOUT
    while _ams_busy(printer_id) and time.monotonic() < deadline:
        await asyncio.sleep(AMS_SETTLE_POLL)


async def send_when_ams_settled(printer_id: int, ams_id: int, tray_id: int, user_id: int | None) -> None:
    """Send the spool's preset once the AMS has finished its load (#4037).

    Sent the way a Re-read RFID sends it, so it goes only while the slot still
    reports the tag's profile. Never raises.
    """
    key = (printer_id, ams_id, tray_id)
    try:
        await wait_until_ams_settled(printer_id)
        seen = _seen.get(key)
        if seen is not None:
            seen.waiting = False
            seen.settled = True
        from backend.app.api.routes.printers import _apply_tag_preset_after_refresh

        await _apply_tag_preset_after_refresh(printer_id, ams_id, tray_id, user_id)
    except Exception as exc:
        logger.warning("Spool preset not sent after the load on AMS%d-T%d: %s", ams_id, tray_id, exc)
    finally:
        seen = _seen.get(key)
        if seen is not None:
            seen.waiting = False
            seen.settled = False


# Slots a spool was loaded into while they fed a running print (#4037).
_held_for_print: set[tuple[int, int, int]] = set()


def hold_for_print(printer_id: int, ams_id: int, tray_id: int) -> None:
    """A spool was loaded into the slot feeding a running print: its preset goes when the print is over (#4037).

    The printer refuses the setting for the slot in use (#3434). The slot is
    marked as freshly loaded, so the decision after the print is a load's.
    """
    key = (printer_id, ams_id, tray_id)
    _seen[key] = _Seen("", "")
    if key not in _held_for_print:
        _held_for_print.add(key)
        logger.info(
            "Spool preset for printer %d AMS%d-T%d waits until the print is over: the slot is in use",
            printer_id,
            ams_id,
            tray_id,
        )


def send_held_after_print(printer_id: int) -> None:
    """The printer's print is over: send the presets held while it ran, once the AMS is idle (#4037)."""
    keys = sorted(key for key in _held_for_print if key[0] == printer_id)
    if not keys:
        return
    _held_for_print.difference_update(keys)
    from backend.app.core.tasks import spawn_background_task

    spawn_background_task(_send_after_print(keys), name=f"tag-preset-after-print-{printer_id}")


def _feeds_running_print(printer_id: int, ams_id: int, tray_id: int) -> bool:
    from backend.app.main import _slot_feeds_print
    from backend.app.services.printer_manager import printer_manager

    state = (getattr(printer_manager.get_status(printer_id), "state", "") or "").upper()
    return state in ("RUNNING", "PAUSE") and _slot_feeds_print(printer_id, ams_id, tray_id)


def _still_held(key: tuple[int, int, int]) -> bool:
    """Asked under the printer's assignment lock, so an AMS report cannot decide the slot in between."""
    seen = _seen.get(key)
    # An AMS report after the print decided it already.
    if seen is None or seen.spool_key:
        return False
    if _feeds_running_print(*key):
        # The next print started from the slot: it waits for that one's end.
        _held_for_print.add(key)
        return False
    return True


async def _send_after_print(keys: list[tuple[int, int, int]]) -> None:
    for key in keys:
        printer_id, ams_id, tray_id = key
        try:
            await wait_until_ams_settled(printer_id)
            from backend.app.api.routes.printers import _apply_tag_preset_after_refresh

            await _apply_tag_preset_after_refresh(
                printer_id, ams_id, tray_id, None, still_wanted=lambda key=key: _still_held(key)
            )
        except Exception as exc:
            logger.warning("Spool preset not sent after the print on AMS%d-T%d: %s", ams_id, tray_id, exc)


def _held_for_load(key: tuple[int, int, int], user_id: int | None) -> bool:
    """True when the send is to wait for the AMS to finish a load; the wait is then started (#4037).

    A slot whose wait is over sends at once, also when the AMS still reports
    activity after the timeout. A slot already waiting starts no second wait.
    """
    seen = _seen.get(key)
    if seen is None or seen.settled:
        return False
    if seen.waiting:
        return True
    printer_id, ams_id, tray_id = key
    if not _ams_busy(printer_id):
        return False
    seen.waiting = True
    logger.info(
        "Spool preset for printer %d AMS%d-T%d waits until the AMS has finished loading",
        printer_id,
        ams_id,
        tray_id,
    )
    from backend.app.core.tasks import spawn_background_task

    spawn_background_task(send_when_ams_settled(printer_id, ams_id, tray_id, user_id), name=f"tag-preset-{key}")
    return True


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
) -> str:
    """The filament id of the spool's own preset when it is not what the tag set, else "".

    Either another filament than the slot reports, or the same filament under
    another preset than Bambu's own for it: a tuned copy of Bambu PLA Matte
    ("PFUS…") keeps the filament id GFA01 that the tag sets with GFSA01. The
    printer reports no setting id for a slot, so the preset is told apart by
    its own id. Only asked on a load or a tag read again, never per report.
    """
    from backend.app.services.slicer_filament_resolver import resolve_slicer_filament

    slicer_filament, slicer_filament_name = preset
    if not slicer_filament:
        return ""  # no preset of its own: the tag's profile stays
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
        return ""
    if not _same_id(tray_info_idx, current_tray_info_idx):
        return tray_info_idx
    # Same filament: only a user's own preset is another profile. Bambu's
    # official ones do not all follow the GFxxx -> GFSxxx naming ("Bambu PLA
    # Basic @BBL P1P" is GFSA04_10 for GFA00, #3387), so the id's form is no
    # test; the PFUS / PFCN prefix of a user's or shared preset is.
    return tray_info_idx if setting_id.upper().startswith(("PFUS", "PFCN")) else ""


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
    tag_read: bool = False,
) -> bool:
    """Send an inventory spool's own preset over the tag's profile (see the module docstring).

    ``new_load``: the spool was just assigned to the slot from its tag.
    ``tag_read``: Bambuddy's Re-read RFID was used on the slot. Returns True
    when the preset was sent. Never raises.
    """
    current_idx = str(current_tray.get("tray_info_idx") or "")
    key = (printer_id, ams_id, tray_id)
    if (
        spool is None
        or not current_idx
        or not _should_decide(key, f"inventory:{spool.id}", current_idx, new_load, tag_read)
    ):
        return False
    if _held_for_load(key, assigned_by_user_id):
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
        sent_idx = await _differs(
            db, user=lookup_user, preset=preset, material=spool.material, current_tray_info_idx=current_idx
        )
        if not sent_idx:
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
    _sent(key, bool(sent), sent_idx)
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
    tag_read: bool = False,
) -> bool:
    """``apply_internal_spool_preset`` for a Spoolman spool. Never raises."""
    spool_id = spoolman_spool.get("id") if isinstance(spoolman_spool, dict) else None
    if spool_id is None or not current_tray_info_idx:
        return False
    key = (printer_id, ams_id, tray_id)
    if not _should_decide(key, f"spoolman:{spool_id}", current_tray_info_idx, new_load, tag_read):
        return False
    if _held_for_load(key, assigned_by_user_id):
        return False
    try:
        from backend.app.api.routes._spoolman_helpers import _map_spoolman_spool
        from backend.app.api.routes.spoolman_inventory import apply_spoolman_spool_to_slot
        from backend.app.services.printer_manager import printer_manager
        from backend.app.services.spool_filament_preset import resolve_spoolman_preset
        from backend.app.services.spoolman import get_spoolman_client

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
        sent_idx = await _differs(
            db,
            user=lookup_user,
            preset=preset,
            material=mapped.get("material"),
            current_tray_info_idx=current_tray_info_idx,
        )
        if not sent_idx:
            return False
        sent = await apply_spoolman_spool_to_slot(
            db,
            current_user=lookup_user,
            mapped=mapped,
            spoolman_spool_id=int(spool_id),
            printer_id=printer_id,
            ams_id=ams_id,
            tray_id=tray_id,
            # As an assign sends it: the slot gets the spool's weight with the
            # setting (#3585).
            spool=spoolman_spool,
            client=await get_spoolman_client(),
        )
    except Exception as exc:
        logger.warning(
            "Spoolman spool %s preset not applied over the tag on AMS%d-T%d: %s", spool_id, ams_id, tray_id, exc
        )
        return False
    _sent(key, bool(sent), sent_idx)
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
