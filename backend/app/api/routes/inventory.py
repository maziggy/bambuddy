import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import date, datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.core.auth import (
    ApiKeyActor,
    RequestActor,
    RequestPrinterScope,
    RequireAnyPermissionIfAuthEnabled,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
    require_auth_if_enabled,
)
from backend.app.core.catalog_defaults import (
    COLOR_CATALOG_SEEDED_KEY,
    DEFAULT_SPOOL_CATALOG,
    color_key,
    default_colors,
)
from backend.app.core.database import get_db, is_sqlite
from backend.app.core.db_dialect import upsert_setting
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.core.websocket import ws_manager
from backend.app.models.ams_label import AmsLabel
from backend.app.models.color_catalog import ColorCatalogEntry
from backend.app.models.filament_profile_default import FilamentProfileDefault
from backend.app.models.location import Location
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spool_catalog import SpoolCatalogEntry
from backend.app.models.spool_filament_preset import SpoolFilamentPreset
from backend.app.models.spool_k_profile import SpoolKProfile
from backend.app.models.supplier import SpoolmanSpoolSupplier, SpoolSupplier, Supplier, supplier_name_key
from backend.app.models.user import User
from backend.app.schemas.filament_profile_default import (
    FilamentProfileDefaultResponse,
    FilamentProfileDefaultWrite,
    ProfileDefaultApplyResult,
    ResolvedProfileDefault,
)
from backend.app.schemas.location import LocationCreate, LocationResponse, LocationUpdate
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.schemas.spool import (
    MaterialNumberStats,
    PresetNozzleRangeResponse,
    SpoolAssignmentCreate,
    SpoolAssignmentResponse,
    SpoolBulkCreate,
    SpoolCreate,
    SpoolFilamentPresetBase,
    SpoolFilamentPresetResponse,
    SpoolKProfileBase,
    SpoolKProfileResponse,
    SpoolResponse,
    SpoolUpdate,
    normalize_effect_type,
    normalize_extra_colors,
)
from backend.app.schemas.spool_usage import SpoolUsageHistoryResponse
from backend.app.schemas.supplier import (
    SpoolSupplierLinkInput,
    SpoolSupplierResponse,
    SupplierCreate,
    SupplierResponse,
    SupplierStats,
    SupplierUpdate,
)
from backend.app.services import filament_profile_default as profile_defaults
from backend.app.services.ams_assignment_lock import get_ams_assignment_lock
from backend.app.services.location_service import (
    DUPLICATE_LOCATION_NAME,
    assign_location_name,
    count_internal_spools_at_location,
    get_location_by_id,
    get_location_by_name,
    location_name_key,
    prepare_internal_spool_payload,
    rename_location as rename_location_record,
)
from backend.app.services.material_number import apply_material_number_inheritance
from backend.app.services.preset_nozzle_range import resolve_preset_nozzle_range
from backend.app.services.slicer_filament_resolver import resolve_slicer_filament, reusable_slot_filament_id
from backend.app.services.slot_assignment import assign_local_spool
from backend.app.services.slot_filament_weight import (
    INVENTORY,
    inventory_weight,
    is_rfid_tray,
    reads_as,
    tray_tags,
    weight_handled,
)
from backend.app.services.slot_nozzle import resolve_slot_nozzle
from backend.app.services.spool_csv import (
    MAX_CSV_IMPORT_BYTES,
    ImportPreview,
    ImportResult,
    ImportRowResult,
    parse_and_validate,
    serialize,
)
from backend.app.services.spool_filament_preset import resolve_spool_preset
from backend.app.services.spool_identity import spool_tray_type
from backend.app.services.spoolman import SpoolmanClient, get_spoolman_client, init_spoolman_client
from backend.app.services.supplier_links import apply_supplier_inheritance, apply_supplier_inheritance_to_batch
from backend.app.services.tag_conflict import TagField, tag_already_linked
from backend.app.utils.ams_slot_colors import live_tag_colors, slot_colors
from backend.app.utils.filament_finish import finish_generic_id
from backend.app.utils.filament_ids import (
    GENERIC_FILAMENT_IDS,
    filament_id_to_setting_id,
    normalize_slicer_filament,
)
from backend.app.utils.filament_types import nozzle_temp_range
from backend.app.utils.local_time import day_zone, local_date_end, local_date_start
from backend.app.utils.natural_sort import natural_sort_key
from backend.app.utils.tag_normalization import normalize_hex, normalize_tag_uid, normalize_tray_uuid

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/inventory", tags=["inventory"])


def spool_response_loads():
    """Loader options for every query that answers with a ``SpoolResponse``.

    Both relationships the schema reads carry the default loader, so the ~50
    other ``select(Spool)`` call sites across the usage tracker, AMS sync,
    labels and backup pay nothing for them (#2988).
    """
    return (
        selectinload(Spool.k_profiles),
        selectinload(Spool.supplier_links).selectinload(SpoolSupplier.supplier),
    )


async def load_preset_lookup_user(db: AsyncSession, user_id: int | None) -> User | None:
    """The user whose cloud sign-in resolves a spool's preset, by id (#3519).

    For callers that have no signed-in user of their own: an API key (its
    owner) and the replay on insert (whoever made the assignment). Without
    one, a custom cloud preset (PFUS/PFCN) can't be looked up when each user
    signs in to the cloud separately, and the slot gets a generic filament.
    None for no id or a deactivated user. Groups are loaded because the
    resolver asks the user for permissions.
    """
    if user_id is None:
        return None
    result = await db.execute(select(User).where(User.id == user_id).options(selectinload(User.groups)))
    user = result.scalar_one_or_none()
    return user if user is not None and user.is_active else None


# Bounded read size for the CSV import body so a chunked upload with no
# Content-Length can't stream past the cap into memory before we notice.
_CSV_UPLOAD_CHUNK_BYTES = 64 * 1024

# FilamentColors.xyz API
FILAMENT_COLORS_API = "https://filamentcolors.xyz/api"


async def apply_spool_to_slot_via_mqtt(
    *,
    db: AsyncSession,
    current_user: User | None,
    spool: Spool,
    printer_id: int,
    ams_id: int,
    tray_id: int,
    current_tray_info_idx: str = "",
    current_tray_type: str = "",
    current_tray_sub_brands: str = "",
) -> bool:
    """Publish ams_filament_setting + extrusion_cali_sel for a spool on a slot.

    Shared by `assign_spool` (initial assign for a loaded slot) and
    `on_ams_change` (re-fire when a SpoolBuddy-pre-assigned slot transitions
    empty → loaded). Returns True when MQTT commands were published, False if
    no client was available or the printer is not connected (#3771).

    `current_tray_info_idx` / `current_tray_type` describe the live tray state
    used as fallback hints when the spool's slicer_filament can't be resolved.
    Caller should not pass these for the empty-slot re-fire path (they'll be
    the freshly-loaded values, which is the intended fallback).
    """
    from backend.app.services.printer_manager import printer_manager

    client = printer_manager.get_client(printer_id)
    if client is None:
        return False

    state = printer_manager.get_status(printer_id)

    # The slot's type (material reduced to the printer's name) comes from
    # spool_tray_type below; the product line the material column may hold
    # ("PLA+", "HTPLA") stays in tray_sub_brands, which is where Bambu puts it
    # too (issue #2902).
    # Join only the parts that exist. The previous shape interpolated
    # `spool.subtype` into the branded string without checking it, so a spool
    # with a brand and no subtype went to the printer as
    # "Sunlu PLA Matte None" -- the string "None", on the wire (#2987). The
    # unbranded branch guarded subtype; the branded one did not.
    tray_sub_brands = " ".join(p for p in (spool.brand, spool.material, spool.subtype) if p) or spool.material
    tray_color = spool.rgba or "FFFFFFFF"

    # Which nozzle this slot feeds, and how wide it is. One resolution shared
    # with every other path that configures a slot (see services.slot_nozzle),
    # and used twice below -- for the spool's per-model preset override and for
    # its K profile -- so the two lookups cannot answer for different nozzles.
    slot_nozzle = resolve_slot_nozzle(state, ams_id, tray_id, printer_manager.get_model(printer_id))
    nozzle_diameter = slot_nozzle.diameter

    # A cloud or Orca preset is bound to a printer MODEL ("@BBL X1C"), so the
    # spool's single slicer_filament stops being right the moment the same
    # spool is used on a second model. resolve_spool_preset returns the
    # spool's own value unless the user has set an override for this model,
    # so a spool nobody has configured behaves exactly as it did before.
    slot_slicer_filament, slot_slicer_filament_name = await resolve_spool_preset(
        db,
        spool_id=spool.id,
        printer_model=printer_manager.get_model(printer_id),
        nozzle_diameter=nozzle_diameter,
        fallback_filament=spool.slicer_filament,
        fallback_name=spool.slicer_filament_name,
    )

    # slicer_filament → (tray_info_idx, setting_id) resolution is shared with
    # the Spoolman-mode route via this helper (#1713). The helper handles
    # GFS/PFUS/PFCN cloud lookup, GF normalize, integer LocalPreset id,
    # the builtin-name realignment, AND the defensive PFUS/PFCN/material-name
    # sanitization. When it returns an empty tray_info_idx the local
    # current-tray-state + generic-material fallback below rescues the slot.
    tray_info_idx, setting_id, sub_brand_override, type_override = await resolve_slicer_filament(
        db=db,
        current_user=current_user,
        slicer_filament=slot_slicer_filament,
        slicer_filament_name=slot_slicer_filament_name,
        material=spool.material,
    )
    if sub_brand_override:
        tray_sub_brands = sub_brand_override
    # Shared with the filament override identity (#3590): the material column
    # reduced to the printer's name, a preset's own type winning (#2902), and
    # the support suffix (#3559).
    tray_type = spool_tray_type(
        spool.material,
        type_override=type_override,
        tray_info_idx=tray_info_idx,
        name_hint=f"{slot_slicer_filament_name or ''} {tray_sub_brands}",
    )

    if not tray_info_idx:
        reused = reusable_slot_filament_id(
            current_tray_info_idx,
            current_tray_type,
            current_tray_sub_brands,
            tray_type,
            f"{spool.material or ''} {spool.subtype or ''}",
        )
        if reused:
            tray_info_idx = reused
        elif tray_type:
            # The spool's own wording is tried first and the reduced type only
            # as a further fallback, so a material that already resolves keeps
            # resolving to the same id: "PETG HF" has its own generic preset
            # (GFG96) that reducing it to "PETG" would trade away for GFG99.
            material = (spool.material or "").upper().strip()
            generic = (
                finish_generic_id(tray_type, f"{spool.material or ''} {spool.subtype or ''}")
                or GENERIC_FILAMENT_IDS.get(material)
                or GENERIC_FILAMENT_IDS.get(material.split("-")[0].split(" ")[0])
                or GENERIC_FILAMENT_IDS.get(tray_type.upper())
                or ""
            )
            if generic:
                tray_info_idx = generic

    # Ensure setting_id is always derivable from tray_info_idx. The local-preset
    # path above sets tray_info_idx to a generic ID (e.g. "GFL99") but leaves
    # setting_id empty — without this fallback the slicer gets a half-configured
    # slot (filament id without setting id) and shows empty fields in the slot
    # detail modal.
    if tray_info_idx and not setting_id:
        setting_id = filament_id_to_setting_id(tray_info_idx)

    # Same order as the generic-id lookup above: the spool's own wording wins,
    # the reduced type rescues what it does not cover. Without the second
    # lookup a PLA+ spool took the 200/240 catch-all instead of PLA's 190/230.
    temp_min, temp_max = nozzle_temp_range(spool.material, tray_type)
    if spool.nozzle_temp_min is not None:
        temp_min = spool.nozzle_temp_min
    if spool.nozzle_temp_max is not None:
        temp_max = spool.nozzle_temp_max

    slot_extruder = slot_nozzle.extruder

    # Prefer exact extruder match, fall back to extruder-agnostic kp for the
    # same nozzle. Hard-skipping on mismatch silently drops valid stored
    # profiles when the AMS-extruder mapping has shifted.
    exact_kp = None
    fallback_kp = None
    for kp in spool.k_profiles:
        if kp.printer_id != printer_id or kp.nozzle_diameter != nozzle_diameter:
            continue
        # A profile measured on a high-flow nozzle is not a fact about a
        # standard one. Rows with no stored flow -- everything saved before
        # this, and everything from a printer whose table declares none --
        # still match, see SlotNozzle.flow_matches.
        if not slot_nozzle.applies(kp):
            continue
        if slot_extruder is not None and kp.extruder is not None and kp.extruder == slot_extruder:
            exact_kp = kp
            break
        if fallback_kp is None:
            fallback_kp = kp
    matching_kp = exact_kp or fallback_kp

    # Resolve the printer-side calibration entry by looking up the cali_idx
    # in state.kprofiles. The printer keys its calibration table by
    # (filament_id, cali_idx) — for the cali_idx to stick, the slot's
    # filament_id must match the kp's. PFUS-prefix cloud user presets are
    # rejected by the slicer in tray_info_idx; the printer-reported
    # filament_id is typically a P-prefix local preset which is valid.
    printer_kp = None
    if matching_kp and matching_kp.cali_idx is not None and state and getattr(state, "kprofiles", None):
        for pkp in state.kprofiles:
            if pkp.slot_id == matching_kp.cali_idx and pkp.nozzle_diameter == nozzle_diameter:
                printer_kp = pkp
                break

    effective_tray_info_idx = tray_info_idx
    effective_setting_id = setting_id
    if printer_kp and printer_kp.filament_id:
        effective_tray_info_idx = printer_kp.filament_id
    target_setting_id = (printer_kp.setting_id if printer_kp else None) or (
        matching_kp.setting_id if matching_kp else None
    )
    if target_setting_id:
        effective_setting_id = target_setting_id
    if effective_tray_info_idx != tray_info_idx or effective_setting_id != setting_id:
        logger.info(
            "Spool assign: realigning tray_info_idx %r → %r, setting_id %r → %r (source=%s)",
            tray_info_idx,
            effective_tray_info_idx,
            setting_id,
            effective_setting_id,
            "printer" if printer_kp else "stored",
        )

    # The spool's weight follows the setting, so the printer shows the
    # inventory's remaining amount instead of none. A Bambu Lab spool's
    # remaining weight is capped at 1000 g, as in Bambu Studio.
    live_tray = None
    raw = getattr(state, "raw_data", None) if state is not None else None
    if isinstance(raw, dict) and ams_id != 255:
        units = raw.get("ams", [])
        live_tray = _find_tray_in_ams_data(units.get("ams", []) if isinstance(units, dict) else units, ams_id, tray_id)
    then_weight = inventory_weight(spool.label_weight, spool.weight_used, rfid=is_rfid_tray(live_tray))
    # Not to a tray whose tag says another spool is in it: those grams are not
    # this spool's. A tag the inventory doesn't know yet is no such sign, and
    # this assignment says which spool it is.
    if then_weight is not None and live_tray and tray_tags(live_tray):
        from backend.app.services.spool_tag_matcher import get_spool_by_tag as find_spool_by_tag

        holder = await find_spool_by_tag(db, live_tray.get("tag_uid") or "", live_tray.get("tray_uuid") or "")
        if holder is not None and holder.id != spool.id:
            logger.info(
                "Not sending spool %d's weight to printer %d AMS%d-T%d: the tag in the tray is spool %d's",
                spool.id,
                printer_id,
                ams_id,
                tray_id,
                holder.id,
            )
            then_weight = None

    # Its colours for a printer that reads them from cols/ctype (#3767). A
    # slot holding the spool's own RFID tag keeps the colours the tag gave it.
    tray_colors, tray_ctype = slot_colors(
        spool.rgba, spool.extra_colors, subtype=spool.subtype, effect_type=spool.effect_type
    )
    if (tag_colors := live_tag_colors(state, ams_id, tray_id, spool.tray_uuid, spool.tag_uid)) is not None:
        tray_colors, tray_ctype = tag_colors
    sent = client.ams_set_filament_setting(
        ams_id=ams_id,
        tray_id=tray_id,
        tray_info_idx=effective_tray_info_idx,
        tray_type=tray_type,
        tray_sub_brands=tray_sub_brands,
        tray_color=tray_color,
        nozzle_temp_min=temp_min,
        nozzle_temp_max=temp_max,
        setting_id=effective_setting_id,
        tray_colors=tray_colors,
        tray_ctype=tray_ctype,
        then_weight=then_weight,
    )
    # A client exists for a printer that is switched off too, and refuses the
    # publish. Reporting that as configured told the caller the slot was set
    # and kept the replay from trying again on reconnect (#3771).
    if not sent:
        logger.warning(
            "AMS slot ams=%d tray=%d not configured for spool %d: printer %d refused the publish (not connected)",
            ams_id,
            tray_id,
            spool.id,
            printer_id,
        )
        return False
    # This fill has its weight; the reinsertion pass doesn't send it again.
    weight_handled((printer_id, ams_id, tray_id), (INVENTORY, spool.id), then_weight)

    if matching_kp and matching_kp.cali_idx is not None:
        # filament_id for cali_sel must match the preset under which the kp
        # was registered. Priority: live printer kp > stored kp.setting_id >
        # spool.slicer_filament > realigned tray_info_idx.
        if printer_kp and printer_kp.filament_id:
            cali_filament_id = printer_kp.filament_id
        elif matching_kp.setting_id:
            cali_filament_id = normalize_slicer_filament(matching_kp.setting_id)[0] or matching_kp.setting_id
        else:
            cali_filament_id = spool.slicer_filament or effective_tray_info_idx
        client.extrusion_cali_sel(
            ams_id=ams_id,
            tray_id=tray_id,
            cali_idx=matching_kp.cali_idx,
            filament_id=cali_filament_id,
            nozzle_diameter=nozzle_diameter,
        )
    else:
        # No stored K-profile for this spool — always reset the slot to Default
        # K (cali_idx=-1). The live cali_idx on the slot belongs to whatever
        # filament was there before, so preserving it would apply the wrong
        # filament's calibration to the new spool. Default K is the firmware's
        # documented "no specific profile" value (see BambuClient.extrusion_cali_sel
        # docstring).
        cali_filament_id = spool.slicer_filament or effective_tray_info_idx
        client.extrusion_cali_sel(
            ams_id=ams_id,
            tray_id=tray_id,
            cali_idx=-1,
            filament_id=cali_filament_id,
            nozzle_diameter=nozzle_diameter,
        )
        logger.info(
            "No stored K-profile for spool %d — reset slot to Default K (cali_idx=-1)",
            spool.id,
        )

    # Register a read-back verification so the next AMS pushes can confirm the
    # tray actually accepted this assignment (#2582). We record the same
    # effective filament id we pushed plus the cali_idx we selected (or -1 for
    # the Default-K reset above), and the client fires on_assignment_verified
    # on match/timeout. Colour is informational only — the match keys on the
    # filament id the slicer echoes back.
    verify_cali_idx = matching_kp.cali_idx if (matching_kp and matching_kp.cali_idx is not None) else -1
    client.register_assignment_verification(
        ams_id=ams_id,
        tray_id=tray_id,
        tray_info_idx=effective_tray_info_idx,
        tray_color=tray_color,
        cali_idx=verify_cali_idx,
    )

    # Persist slot preset mapping for UI display (preset_name on hover card).
    # Shared with the RFID auto-assign path — both must keep this row in sync
    # with the currently-assigned spool, otherwise the slot card surfaces the
    # previous spool's preset name (the PrintersPage display chain consults
    # slot_preset_mappings.preset_name first).
    from backend.app.services.slot_preset_writer import upsert_slot_preset_for_spool

    await upsert_slot_preset_for_spool(
        db=db,
        spool=spool,
        printer_id=printer_id,
        ams_id=ams_id,
        tray_id=tray_id,
        tray_info_idx=tray_info_idx,
        tray_sub_brands=tray_sub_brands,
        tray_type=tray_type,
        setting_id=setting_id,
        configured_tray_info_idx=effective_tray_info_idx,
        # The preset sent, which a per-model one makes other than the spool's.
        slicer_filament=slot_slicer_filament,
        slicer_filament_name=slot_slicer_filament_name,
    )

    logger.info(
        "Auto-configured AMS slot ams=%d tray=%d for spool %d on printer %d",
        ams_id,
        tray_id,
        spool.id,
        printer_id,
    )
    return True


# ── Spool Catalog Schemas ──────────────────────────────────────────────────


class CatalogEntryResponse(BaseModel):
    id: int
    name: str
    weight: int
    is_default: bool

    class Config:
        from_attributes = True


class CatalogEntryCreate(BaseModel):
    name: str
    weight: int


class CatalogEntryUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "spool_catalog"
    name: str
    weight: int


class BulkDeleteIdsRequest(BaseModel):
    ids: list[int]


# ── Color Catalog Schemas ──────────────────────────────────────────────────


class ColorEntryResponse(BaseModel):
    id: int
    manufacturer: str
    color_name: str
    hex_color: str
    material: str | None
    is_default: bool
    extra_colors: str | None = None
    effect_type: str | None = None

    class Config:
        from_attributes = True


_HEX_COLOR_PATTERN = r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$"


class ColorEntryCreate(BaseModel):
    manufacturer: str
    color_name: str
    hex_color: str = Field(..., pattern=_HEX_COLOR_PATTERN)
    material: str | None = None
    extra_colors: str | None = None
    effect_type: str | None = None

    @field_validator("extra_colors")
    @classmethod
    def _validate_extra_colors(cls, v: str | None) -> str | None:
        return normalize_extra_colors(v)

    @field_validator("effect_type")
    @classmethod
    def _validate_effect_type(cls, v: str | None) -> str | None:
        return normalize_effect_type(v)


class ColorEntryUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "color_catalog"
    manufacturer: str
    color_name: str
    hex_color: str = Field(..., pattern=_HEX_COLOR_PATTERN)
    material: str | None = None
    extra_colors: str | None = None
    effect_type: str | None = None

    @field_validator("extra_colors")
    @classmethod
    def _validate_extra_colors(cls, v: str | None) -> str | None:
        return normalize_extra_colors(v)

    @field_validator("effect_type")
    @classmethod
    def _validate_effect_type(cls, v: str | None) -> str | None:
        return normalize_effect_type(v)


class ColorLookupResult(BaseModel):
    found: bool
    hex_color: str | None = None
    material: str | None = None


class ColorByMaterialResult(BaseModel):
    color_name: str | None = None


# ── Spool Catalog CRUD ─────────────────────────────────────────────────────


@router.get("/catalog", response_model=list[CatalogEntryResponse])
async def get_spool_catalog(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Get all spool catalog entries."""
    result = await db.execute(select(SpoolCatalogEntry).order_by(SpoolCatalogEntry.name))
    return list(result.scalars().all())


@router.post("/catalog", response_model=CatalogEntryResponse)
async def add_catalog_entry(
    entry: CatalogEntryCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Add a new spool catalog entry."""
    row = SpoolCatalogEntry(name=entry.name, weight=entry.weight, is_default=False)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@router.put("/catalog/{entry_id}", response_model=CatalogEntryResponse)
async def update_catalog_entry(
    entry_id: int,
    entry: CatalogEntryUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Update a spool catalog entry."""
    result = await db.execute(select(SpoolCatalogEntry).where(SpoolCatalogEntry.id == entry_id))
    row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(404, "Entry not found")
    row.name = entry.name
    row.weight = entry.weight
    await db.commit()
    await db.refresh(row)
    return row


@router.delete("/catalog/{entry_id}")
async def delete_catalog_entry(
    entry_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Delete a spool catalog entry."""
    result = await db.execute(select(SpoolCatalogEntry).where(SpoolCatalogEntry.id == entry_id))
    row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(404, "Entry not found")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted"}


@router.post("/catalog/bulk-delete")
async def bulk_delete_catalog_entries(
    data: BulkDeleteIdsRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Delete multiple spool catalog entries by ID."""
    if not data.ids:
        return {"deleted": 0}
    result = await db.execute(select(SpoolCatalogEntry).where(SpoolCatalogEntry.id.in_(data.ids)))
    rows = result.scalars().all()
    for row in rows:
        await db.delete(row)
    await db.commit()
    return {"deleted": len(rows)}


@router.post("/catalog/reset")
async def reset_spool_catalog(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Reset spool catalog to defaults."""
    await db.execute(select(SpoolCatalogEntry))  # ensure table loaded
    # Delete all
    result = await db.execute(select(SpoolCatalogEntry))
    for row in result.scalars().all():
        await db.delete(row)
    # Re-seed defaults
    for name, weight in DEFAULT_SPOOL_CATALOG:
        db.add(SpoolCatalogEntry(name=name, weight=weight, is_default=True))
    await db.commit()
    return {"status": "reset"}


# ── Storage Locations (#1004) ───────────────────────────────────────────────


async def _load_settings_map(db: AsyncSession) -> dict[str, str]:
    result = await db.execute(select(Settings))
    return {s.key: s.value for s in result.scalars().all()}


def _spoolman_is_enabled(settings: dict[str, str]) -> bool:
    return settings.get("spoolman_enabled", "false").lower() == "true"


async def _ensure_spoolman_client(settings: dict[str, str]) -> SpoolmanClient | None:
    if not _spoolman_is_enabled(settings):
        return None
    url = settings.get("spoolman_url", "").strip()
    if not url:
        return None
    from backend.app.api.routes._spoolman_helpers import assert_safe_spoolman_url

    try:
        assert_safe_spoolman_url(url)
    except ValueError:
        return None
    client = await get_spoolman_client()
    if not client or client.base_url != url.rstrip("/"):
        client = await init_spoolman_client(url)
    return client


async def _spool_counts_for_locations(
    db: AsyncSession,
    locations: list[Location],
    settings: dict[str, str],
    *,
    strict: bool = False,
) -> dict[int, int]:
    """Spools at each location. In Spoolman mode they are Spoolman's; when it
    can't be read the built-in counts are shown instead, which ``strict``
    refuses with a 503 (SM-C13): the built-in table holds no Spoolman spools,
    so a location still in use would count as empty and could be deleted."""
    if _spoolman_is_enabled(settings):
        client = await _ensure_spoolman_client(settings)
        if not client and strict:
            raise HTTPException(status_code=503, detail="Spoolman is unavailable")
        if client:
            try:
                spools = await client.get_all_spools(allow_archived=False)
            except Exception as exc:
                logger.warning("Failed to fetch Spoolman spools for location counts", exc_info=True)
                if strict:
                    raise HTTPException(status_code=503, detail="Spoolman is unavailable") from exc
            else:
                # Use the canonical key helper so this matches what the
                # migration backfill, Location.name_key, and every other
                # codepath store as the case-insensitive lookup key. Plain
                # str.lower() drifts for non-ASCII (Turkish ı/İ, German ß)
                # and caused mismatched delete-block counts in Spoolman mode.
                by_key: dict[str, int] = {}
                for spool in spools:
                    raw = spool.get("location")
                    if not raw or not isinstance(raw, str) or not raw.strip():
                        continue
                    try:
                        key = location_name_key(raw)
                    except ValueError:
                        continue
                    by_key[key] = by_key.get(key, 0) + 1
                return {loc.id: by_key.get(loc.name_key, 0) for loc in locations}

    counts: dict[int, int] = {}
    for loc in locations:
        counts[loc.id] = await count_internal_spools_at_location(db, loc.id)
    return counts


def _location_to_response(location: Location, spool_count: int) -> LocationResponse:
    return LocationResponse(
        id=location.id,
        name=location.name,
        identifier=location.identifier,
        spool_count=spool_count,
        created_at=location.created_at,
        updated_at=location.updated_at,
    )


@router.get("/locations", response_model=list[LocationResponse])
async def list_locations(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """List all storage locations with spool counts."""
    settings = await _load_settings_map(db)
    result = await db.execute(select(Location))
    # Sorted in Python, not SQL: "Drybox 2" belongs before "Drybox 10", and
    # ORDER BY name gives the opposite (plain lexicographic) order.
    locations = sorted(result.scalars().all(), key=lambda loc: natural_sort_key(loc.name))
    counts = await _spool_counts_for_locations(db, locations, settings)
    return [_location_to_response(loc, counts.get(loc.id, 0)) for loc in locations]


@router.post("/locations", response_model=LocationResponse, status_code=201)
async def create_location(
    data: LocationCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Create a storage location."""
    existing = await get_location_by_name(db, data.name)
    if existing:
        raise HTTPException(status_code=409, detail=DUPLICATE_LOCATION_NAME)
    location = Location(identifier=data.identifier)
    assign_location_name(location, data.name)
    db.add(location)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=DUPLICATE_LOCATION_NAME) from exc
    await db.refresh(location)
    await ws_manager.broadcast({"type": "inventory_changed"})
    return _location_to_response(location, 0)


@router.patch("/locations/{location_id}", response_model=LocationResponse)
async def update_location(
    location_id: int,
    data: LocationUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Update a storage location (rename propagates to assigned spools)."""
    location = await get_location_by_id(db, location_id)
    if not location:
        raise HTTPException(status_code=404, detail="Location not found")

    old_name = location.name
    if data.identifier is not None:
        location.identifier = data.identifier or None

    if data.name is not None and data.name != old_name:
        try:
            await rename_location_record(db, location, data.name)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        # Cascade to Spoolman BEFORE the local commit so a Spoolman failure
        # rolls back the local rename instead of leaving the catalog and
        # Spoolman's per-spool `location` field permanently diverged. Without
        # this ordering, a partial failure makes the next location-sync recreate
        # the old name as a duplicate catalog row (#1505 review blocker).
        settings = await _load_settings_map(db)
        client = await _ensure_spoolman_client(settings)
        if client:
            try:
                await client.rename_location(old_name, location.name)
            except Exception as exc:
                logger.warning(
                    "Spoolman location rename failed for %s -> %s: %s",
                    old_name,
                    location.name,
                    exc,
                )
                await db.rollback()
                raise HTTPException(
                    status_code=502,
                    detail="Spoolman rename failed; local rename rolled back",
                ) from exc

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=DUPLICATE_LOCATION_NAME) from exc
    await db.refresh(location)
    settings = await _load_settings_map(db)
    counts = await _spool_counts_for_locations(db, [location], settings)
    await ws_manager.broadcast({"type": "inventory_changed"})
    return _location_to_response(location, counts.get(location.id, 0))


@router.delete("/locations/{location_id}")
async def delete_location(
    location_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Delete a storage location when no spools are assigned."""
    location = await get_location_by_id(db, location_id)
    if not location:
        raise HTTPException(status_code=404, detail="Location not found")

    settings = await _load_settings_map(db)
    counts = await _spool_counts_for_locations(db, [location], settings, strict=True)
    if counts.get(location.id, 0) > 0:
        raise HTTPException(status_code=409, detail="Location has spools assigned and cannot be deleted")

    await db.delete(location)
    await db.commit()
    await ws_manager.broadcast({"type": "inventory_changed"})
    return {"status": "deleted"}


# ── Supplier master list (#2988) ───────────────────────────────────────────
#
# Inventory master data that spools reference, exactly like Locations — so it
# lives here, gated by the inventory permissions, not behind its own
# permission set or a Settings page. Suppliers are *where filament is bought*,
# distinct from ``Spool.brand`` (who made it).


DUPLICATE_SUPPLIER_NAME = "A supplier with this name already exists"


async def _supplier_by_name(db: AsyncSession, name: str, *, exclude_id: int | None = None) -> Supplier | None:
    """Case-insensitive name lookup behind the duplicate guard (#2988).

    Matches on the stored ``name_key``, so the comparison is the Python fold
    the CSV import also uses — ``func.lower()`` would have folded ASCII only
    on SQLite and let an umlaut'd case variant past the check.
    """
    query = select(Supplier).where(Supplier.name_key == supplier_name_key(name))
    if exclude_id is not None:
        query = query.where(Supplier.id != exclude_id)
    return (await db.execute(query)).scalars().first()


async def _supplier_reference_counts(db: AsyncSession) -> dict[int, int]:
    """Spools referencing each supplier, across BOTH inventories.

    The delete guard has to see Spoolman-mode assignments too — a supplier
    used only by Spoolman spools must not be deletable just because the
    built-in inventory has no reference to it.
    """
    counts: dict[int, int] = {}
    for model in (SpoolSupplier, SpoolmanSpoolSupplier):
        result = await db.execute(select(model.supplier_id, func.count(model.id)).group_by(model.supplier_id))
        for supplier_id, count in result.all():
            counts[supplier_id] = counts.get(supplier_id, 0) + count
    return counts


async def _prune_orphaned_spoolman_supplier_rows(db: AsyncSession) -> int:
    """Drop twin rows whose Spoolman spool no longer exists (#2988).

    ``_purge_local_rows_for_spool`` covers the deletes Bambuddy performs, but
    Spoolman is a separate application with its own UI: a spool deleted there
    — or a Spoolman instance that was rebuilt or replaced — leaves
    ``spoolman_spool_suppliers`` rows behind that keep the supplier's
    reference count non-zero, and nothing in Bambuddy can show or remove the
    phantom reference. Without this, that 409 is permanent.

    Reconciled on the delete attempt rather than on every listing: it costs
    one Spoolman call, and only the route that is about to refuse needs the
    answer. Archived spools count as live — archiving is a soft delete and the
    assignment has to survive it. Returns the number of rows removed; 0 when
    Spoolman is off or unreachable, which leaves the 409 standing rather than
    dropping rows on the strength of a failed lookup.
    """
    settings = await _load_settings_map(db)
    if not _spoolman_is_enabled(settings):
        return 0
    local_ids = set((await db.execute(select(SpoolmanSpoolSupplier.spoolman_spool_id).distinct())).scalars().all())
    if not local_ids:
        return 0
    client = await _ensure_spoolman_client(settings)
    if not client:
        return 0
    try:
        spools = await client.get_all_spools(allow_archived=True)
    except Exception:
        logger.warning("Failed to fetch Spoolman spools to reconcile supplier assignments", exc_info=True)
        return 0
    stale = local_ids - {s.get("id") for s in spools if isinstance(s, dict)}
    if not stale:
        return 0
    await db.execute(delete(SpoolmanSpoolSupplier).where(SpoolmanSpoolSupplier.spoolman_spool_id.in_(stale)))
    await db.commit()
    logger.info("Dropped supplier assignments for %d Spoolman spool(s) that no longer exist", len(stale))
    return len(stale)


@router.get("/suppliers", response_model=list[SupplierResponse])
async def list_suppliers(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """List all suppliers with their spool-usage counts."""
    # name_key, not name: the list should read the way it looks, so "extrudr"
    # sorts next to "Extrudr" rather than after "Zultrat".
    result = await db.execute(select(Supplier).order_by(Supplier.name_key))
    suppliers = result.scalars().all()
    counts = await _supplier_reference_counts(db)
    responses = []
    for supplier in suppliers:
        response = SupplierResponse.model_validate(supplier)
        response.spool_count = counts.get(supplier.id, 0)
        responses.append(response)
    return responses


@router.post("/suppliers", response_model=SupplierResponse, status_code=201)
async def create_supplier(
    data: SupplierCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Create a supplier (mirrors create_location, duplicate name included)."""
    if await _supplier_by_name(db, data.name):
        raise HTTPException(status_code=409, detail=DUPLICATE_SUPPLIER_NAME)
    supplier = Supplier(**data.model_dump())
    db.add(supplier)
    try:
        await db.commit()
    except IntegrityError as exc:
        # The unique index behind the check above, for the concurrent case.
        await db.rollback()
        raise HTTPException(status_code=409, detail=DUPLICATE_SUPPLIER_NAME) from exc
    await db.refresh(supplier)
    await ws_manager.broadcast({"type": "inventory_changed"})
    return SupplierResponse.model_validate(supplier)


@router.patch("/suppliers/{supplier_id}", response_model=SupplierResponse)
async def update_supplier(
    supplier_id: int,
    data: SupplierUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Update a supplier."""
    result = await db.execute(select(Supplier).where(Supplier.id == supplier_id))
    supplier = result.scalar_one_or_none()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    fields = data.model_dump(exclude_unset=True)
    if "name" in fields and await _supplier_by_name(db, fields["name"], exclude_id=supplier_id):
        raise HTTPException(status_code=409, detail=DUPLICATE_SUPPLIER_NAME)
    for field, value in fields.items():
        setattr(supplier, field, value)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=DUPLICATE_SUPPLIER_NAME) from exc
    await db.refresh(supplier)
    await ws_manager.broadcast({"type": "inventory_changed"})

    response = SupplierResponse.model_validate(supplier)
    response.spool_count = (await _supplier_reference_counts(db)).get(supplier.id, 0)
    return response


@router.delete("/suppliers/{supplier_id}")
async def delete_supplier(
    supplier_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Delete a supplier when no spools reference it (mirrors delete_location)."""
    result = await db.execute(select(Supplier).where(Supplier.id == supplier_id))
    supplier = result.scalar_one_or_none()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    if (await _supplier_reference_counts(db)).get(supplier_id, 0) > 0:
        # Last chance before refusing: the reference may be a Spoolman spool
        # that was deleted in Spoolman itself, which Bambuddy never hears about.
        await _prune_orphaned_spoolman_supplier_rows(db)
        if (await _supplier_reference_counts(db)).get(supplier_id, 0) > 0:
            raise HTTPException(status_code=409, detail="Supplier has spools assigned and cannot be deleted")

    await db.delete(supplier)
    await db.commit()
    await ws_manager.broadcast({"type": "inventory_changed"})
    return {"status": "deleted"}


# ── Color Catalog CRUD ─────────────────────────────────────────────────────


@router.get("/colors", response_model=list[ColorEntryResponse])
async def get_color_catalog(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Get all color catalog entries."""
    result = await db.execute(
        select(ColorCatalogEntry).order_by(
            ColorCatalogEntry.manufacturer, ColorCatalogEntry.material, ColorCatalogEntry.color_name
        )
    )
    return list(result.scalars().all())


@router.get("/colors/map")
async def get_color_name_map(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = Depends(require_auth_if_enabled),
):
    """Compact {hex: name} map for frontend color-name resolution.

    Not gated on INVENTORY_READ — every page that renders a spool color needs
    this, including read-only views available to users without inventory access.
    Normalized to lowercase 6-char hex without '#'. When multiple catalog entries
    share the same hex (different materials or manufacturers), Bambu Lab wins,
    then default entries, then the first encountered.

    ``by_material`` carries the names that collapsing loses. A hex is not one
    colour in Bambu's range: #FFFFFF is Jade White in PLA Basic, Ivory White in
    PLA Matte and plain White in six more, and #000000 is Black except in PLA
    Matte where it is Charcoal. A caller that knows the material — an AMS slot
    knows it as ``tray_sub_brands`` — looks up ``"<material>|<hex>"`` there
    first and falls back to ``colors`` (#2875).

    An entry is included only when it recovers a name the *same manufacturer's*
    own range lost. Two conditions, both load-bearing: a name equal to the
    collapsed one is pure weight, and a name from a different manufacturer is
    not a recovery at all — it would put Prusament's "Pristine White" on every
    generic white PLA slot in place of Bambu's "Jade White", trading one
    arbitrary answer for another. What survives is the handful of cases this
    exists for.

    ``bambu`` lists every Bambu Lab row as ``{hex, name, material}`` for naming
    a colour by its nearest Bambu entry (#3279). A colour picked on the
    printer's touchscreen is reported a step or two off the catalogue's hex
    (5A657B for Blue Grey 5B6579), which no exact lookup finds. Only Bambu's
    rows: that is the printer's palette, and another brand's name for a
    neighbouring hex would be a guess.

    A row with colour stops (a gradient or multi-colour roll) is left out of
    all three: its hex is only its first stop, and a plain red slot must not be
    named "Solar Breeze" after a gradient that starts there (#3850).

    ``preset_materials`` maps each Bambu preset id to its product line
    (``GFA00`` -> ``PLA Basic``). A slot without RFID reports the preset picked
    on the printer's screen but an empty ``tray_sub_brands``, and the product
    line is what the nearest search looks in first.
    """
    from backend.app.utils.filament_names import BUILTIN_FILAMENT_NAMES

    result = await db.execute(
        select(
            ColorCatalogEntry.hex_color,
            ColorCatalogEntry.color_name,
            ColorCatalogEntry.manufacturer,
            ColorCatalogEntry.is_default,
            ColorCatalogEntry.material,
        ).where(ColorCatalogEntry.extra_colors.is_(None) | (ColorCatalogEntry.extra_colors == ""))
    )
    # hex → (name, priority, manufacturer); higher priority wins, first on a tie
    mapping: dict[str, tuple[str, int, str]] = {}
    by_material: dict[str, tuple[str, int, str]] = {}  # "material|hex" → same
    bambu: list[dict[str, str]] = []
    for hex_color, color_name, manufacturer, is_default, material in result.all():
        if not hex_color or not color_name:
            continue
        key = hex_color.lstrip("#").lower()[:6]
        if len(key) != 6:
            continue
        brand = (manufacturer or "").strip().lower()
        if brand == "bambu lab":
            bambu.append({"hex": key, "name": color_name, "material": (material or "").strip()})
        priority = 0
        if brand == "bambu lab":
            priority += 2
        if is_default:
            priority += 1
        existing = mapping.get(key)
        if existing is None or priority > existing[1]:
            mapping[key] = (color_name, priority, brand)
        material_key = (material or "").strip().lower()
        if material_key:
            # Split on the LAST separator when reading these back: a material is
            # free text and may itself contain a '|'.
            qualified = f"{material_key}|{key}"
            existing = by_material.get(qualified)
            if existing is None or priority > existing[1]:
                by_material[qualified] = (color_name, priority, brand)

    colors = {k: v[0] for k, v in mapping.items()}
    qualified_colors = {}
    for qualified, (name, _, brand) in by_material.items():
        flat = mapping.get(qualified.rsplit("|", 1)[1])
        if flat and flat[0] != name and flat[2] == brand:
            qualified_colors[qualified] = name
    preset_materials = {
        preset: name.removeprefix("Bambu ").strip()
        for preset, name in BUILTIN_FILAMENT_NAMES.items()
        if name.startswith("Bambu ")
    }
    return {
        "colors": colors,
        "by_material": qualified_colors,
        "bambu": bambu,
        "preset_materials": preset_materials,
    }


@router.post("/colors", response_model=ColorEntryResponse)
async def add_color_entry(
    entry: ColorEntryCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Add a new color catalog entry."""
    row = ColorCatalogEntry(
        manufacturer=entry.manufacturer,
        color_name=entry.color_name,
        hex_color=entry.hex_color,
        material=entry.material,
        is_default=False,
        extra_colors=entry.extra_colors,
        effect_type=entry.effect_type,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@router.put("/colors/{entry_id}", response_model=ColorEntryResponse)
async def update_color_entry(
    entry_id: int,
    entry: ColorEntryUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Update a color catalog entry."""
    result = await db.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.id == entry_id))
    row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(404, "Entry not found")
    row.manufacturer = entry.manufacturer
    row.color_name = entry.color_name
    row.hex_color = entry.hex_color
    row.material = entry.material
    row.extra_colors = entry.extra_colors
    row.effect_type = entry.effect_type
    await db.commit()
    await db.refresh(row)
    return row


@router.delete("/colors/{entry_id}")
async def delete_color_entry(
    entry_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Delete a color catalog entry."""
    result = await db.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.id == entry_id))
    row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(404, "Entry not found")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted"}


@router.post("/colors/bulk-delete")
async def bulk_delete_color_entries(
    data: BulkDeleteIdsRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Delete multiple color catalog entries by ID."""
    if not data.ids:
        return {"deleted": 0}
    result = await db.execute(select(ColorCatalogEntry).where(ColorCatalogEntry.id.in_(data.ids)))
    rows = result.scalars().all()
    for row in rows:
        await db.delete(row)
    await db.commit()
    return {"deleted": len(rows)}


@router.post("/colors/reset")
async def reset_color_catalog(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Reset color catalog to defaults.

    Every default is seeded again, so the record of seeded colours (#3850)
    lists them all.
    """
    result = await db.execute(select(ColorCatalogEntry))
    for row in result.scalars().all():
        await db.delete(row)
    defaults = default_colors()
    for color in defaults:
        db.add(ColorCatalogEntry(**color._asdict(), is_default=True))
    seeded = json.dumps(sorted({color_key(c.manufacturer, c.material, c.color_name) for c in defaults}))
    await upsert_setting(db, Settings, COLOR_CATALOG_SEEDED_KEY, seeded)
    await db.commit()
    return {"status": "reset"}


@router.get("/colors/lookup", response_model=ColorLookupResult)
async def lookup_color(
    manufacturer: str,
    color_name: str,
    material: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Look up a color by manufacturer and color name."""
    query = select(ColorCatalogEntry).where(
        ColorCatalogEntry.manufacturer == manufacturer,
        ColorCatalogEntry.color_name == color_name,
    )
    if material:
        query = query.where(ColorCatalogEntry.material == material)
    query = query.limit(1)
    result = await db.execute(query)
    row = result.scalar_one_or_none()
    if row:
        return ColorLookupResult(found=True, hex_color=row.hex_color, material=row.material)
    return ColorLookupResult(found=False)


@router.get("/colors/by-material", response_model=ColorByMaterialResult)
async def get_color_by_material(
    hex: str,
    material: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = Depends(require_auth_if_enabled),
):
    """Disambiguated hex→name lookup that respects material context.

    ``/colors/map`` collapses every catalog entry sharing a hex to a single
    name with "Bambu Lab > is_default > first" priority — that loses, e.g.,
    "PLA Matte Charcoal" (#000000) behind "PLA Basic Black" (also #000000).
    This endpoint preserves the material context so the queue scheduler's
    Filament Override label can show the actually-sliced sub-brand colour
    instead of the generic bucket. #1718.

    Returns ``color_name=None`` when the hex isn't in the catalog at all.
    When the hex IS in the catalog but no entry matches the requested
    material (or none was supplied), falls back to the same priority order
    as ``/colors/map`` so callers without a material hint don't regress.

    Not gated on INVENTORY_READ for the same reason ``/colors/map`` isn't —
    every queue / archive view that renders a sliced filament colour needs
    this, including read-only roles.
    """
    key = hex.lstrip("#").lower()[:6]
    if len(key) != 6:
        return ColorByMaterialResult(color_name=None)

    material_norm = (material or "").strip().lower()

    # Catalog rows are stored as ``#RRGGBB`` (verified at write time and
    # against production); lookup uses lower-cased hex equality so mixed-case
    # writes from older imports still match.
    result = await db.execute(
        select(
            ColorCatalogEntry.color_name,
            ColorCatalogEntry.manufacturer,
            ColorCatalogEntry.material,
            ColorCatalogEntry.is_default,
        ).where(func.lower(ColorCatalogEntry.hex_color) == f"#{key}")
    )
    candidates = [(name, mfg, mat, is_default) for name, mfg, mat, is_default in result.all() if name]
    if not candidates:
        return ColorByMaterialResult(color_name=None)

    if material_norm:
        for name, _mfg, mat, _is_default in candidates:
            if mat and mat.strip().lower() == material_norm:
                return ColorByMaterialResult(color_name=name)

    # Same priority order as ``/colors/map`` so a caller passing no (or an
    # unrecognised) material gets the existing answer, not a degraded one.
    best_name: str | None = None
    best_priority = -1
    for name, mfg, _mat, is_default in candidates:
        priority = 0
        if mfg and mfg.strip().lower() == "bambu lab":
            priority += 2
        if is_default:
            priority += 1
        if priority > best_priority:
            best_name = name
            best_priority = priority
    return ColorByMaterialResult(color_name=best_name)


@router.get("/colors/search", response_model=list[ColorEntryResponse])
async def search_colors(
    manufacturer: str | None = None,
    material: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Search colors by manufacturer and/or material."""
    query = select(ColorCatalogEntry)
    if manufacturer:
        query = query.where(func.lower(ColorCatalogEntry.manufacturer).contains(manufacturer.lower()))
    if material:
        query = query.where(func.lower(ColorCatalogEntry.material).contains(material.lower()))
    query = query.order_by(ColorCatalogEntry.manufacturer, ColorCatalogEntry.color_name).limit(100)
    result = await db.execute(query)
    return list(result.scalars().all())


# ── FilamentColors.xyz sync ──────────────────────────────────────────────────

FILAMENT_COLORS_USER_AGENT = "Bambuddy/1.0 (+https://github.com/maziggy/bambuddy)"
# The swatch endpoint caps page_size at 100 (the default is 15, ~170 requests
# for the whole catalog); anonymous callers are throttled at 100 requests/min.
FILAMENT_COLORS_PAGE_SIZE = 100
FILAMENT_COLORS_MAX_RETRIES = 2
FILAMENT_COLORS_MAX_RETRY_WAIT = 65.0
# Everything a single sync (or manufacturer list load) may spend waiting out
# 429s; past that it ends with an error instead of hanging for many minutes.
FILAMENT_COLORS_TOTAL_RETRY_WAIT = 120.0
FILAMENT_COLORS_DEFAULT_RETRY_WAIT = 5.0
FILAMENT_COLORS_MANUFACTURERS_TTL = 3600.0
# The manufacturer list is a plain JSON response, so a reverse proxy (nginx
# defaults to a 60 s read timeout) would drop it during a long wait: keep the
# longest wait and all waits together below that.
FILAMENT_COLORS_LIST_MAX_RETRY_WAIT = 20.0
FILAMENT_COLORS_LIST_TOTAL_RETRY_WAIT = 40.0
# The sync stream sends a comment line this often while nothing else is sent
# (waiting out a 429, a slow page), so proxies do not time the connection out.
FILAMENT_COLORS_KEEPALIVE_INTERVAL = 15.0
# Each selected manufacturer costs at least one request, the whole catalog about 23
# pages. Up to this many are fetched one by one; a bigger selection takes the
# paged full sync and keeps the swatches of the selected manufacturers.
FILAMENT_COLORS_SELECTION_LIMIT = 20
# There are ~330 manufacturers; this only keeps absurd requests out.
FILAMENT_COLORS_MAX_SELECTION = 1000

# (fetched_at monotonic, [{"id": int, "name": str}]) — the manufacturer list
# changes rarely, so the dialog does not hit FilamentColors.xyz on every open.
_filamentcolors_manufacturers_cache: tuple[float, list[dict[str, Any]]] | None = None


class ColorSyncRequest(BaseModel):
    """Optional body of POST /colors/sync; no body (or no ids) syncs every manufacturer."""

    manufacturer_ids: list[int] | None = Field(default=None, max_length=FILAMENT_COLORS_MAX_SELECTION)


class FilamentColorsManufacturer(BaseModel):
    id: int
    name: str
    in_catalog: bool = False


def _retry_wait_seconds(response: httpx.Response, max_wait: float = FILAMENT_COLORS_MAX_RETRY_WAIT) -> float:
    """How long a 429 asks us to wait (Retry-After seconds), within sane bounds."""
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except ValueError:
        wait = FILAMENT_COLORS_DEFAULT_RETRY_WAIT
    return min(max(wait, 0.0), max_wait)


class FilamentColorsThrottled(httpx.HTTPError):
    """FilamentColors.xyz kept answering 429 for longer than a sync is willing to wait."""


class _RetryBudget:
    """The time one sync may still spend waiting out 429 answers, across all its requests."""

    def __init__(
        self, seconds: float = FILAMENT_COLORS_TOTAL_RETRY_WAIT, max_wait: float = FILAMENT_COLORS_MAX_RETRY_WAIT
    ):
        self.remaining = seconds
        self.max_wait = max_wait


async def _filamentcolors_get(
    client: httpx.AsyncClient, path: str, params: dict[str, Any], budget: _RetryBudget
) -> dict[str, Any]:
    """GET one page from FilamentColors.xyz, waiting out a throttled (429) answer within ``budget``."""
    for attempt in range(FILAMENT_COLORS_MAX_RETRIES + 1):
        response = await client.get(f"{FILAMENT_COLORS_API}/{path}/", params=params)
        if response.status_code == 429 and attempt < FILAMENT_COLORS_MAX_RETRIES:
            wait = _retry_wait_seconds(response, budget.max_wait)
            if wait > budget.remaining:
                logger.warning("FilamentColors.xyz keeps throttling the sync, giving up")
                raise FilamentColorsThrottled(
                    "FilamentColors.xyz keeps throttling requests; try again in a few minutes"
                )
            budget.remaining -= wait
            logger.warning("FilamentColors.xyz throttled the sync, retrying in %.0fs", wait)
            await asyncio.sleep(wait)
            continue
        response.raise_for_status()
        return response.json()
    raise AssertionError("unreachable")  # pragma: no cover - the last attempt returns or raises


async def _import_swatches(db: AsyncSession, swatches: list[dict[str, Any]]) -> tuple[int, int]:
    """Add the swatches the catalog does not have yet; returns (added, skipped)."""
    added = 0
    skipped = 0
    for swatch in swatches:
        manufacturer_data = swatch.get("manufacturer")
        manufacturer_name = manufacturer_data.get("name", "") if isinstance(manufacturer_data, dict) else ""
        filament_type_data = swatch.get("filament_type")
        mat = filament_type_data.get("name", "") if isinstance(filament_type_data, dict) else None
        color_name_val = swatch.get("color_name", "")
        hex_color_val = swatch.get("hex_color", "")

        if not manufacturer_name or not color_name_val or not hex_color_val:
            skipped += 1
            continue

        if not hex_color_val.startswith("#"):
            hex_color_val = f"#{hex_color_val}"

        # Check if entry already exists
        existing = await db.execute(
            select(ColorCatalogEntry)
            .where(
                ColorCatalogEntry.manufacturer == manufacturer_name,
                ColorCatalogEntry.color_name == color_name_val,
                ColorCatalogEntry.material == mat,
            )
            .limit(1)
        )
        if existing.scalar_one_or_none():
            skipped += 1
        else:
            db.add(
                ColorCatalogEntry(
                    manufacturer=manufacturer_name,
                    color_name=color_name_val,
                    hex_color=hex_color_val.upper(),
                    material=mat,
                    is_default=False,
                )
            )
            added += 1

    await db.commit()
    return added, skipped


def _filamentcolors_client() -> httpx.AsyncClient:
    # Identify honestly as Bambuddy rather than leaking httpx's
    # default "python-httpx/x.y" UA — consistent with every other
    # outbound client (bambu_cloud, makerworld, firmware_check).
    return httpx.AsyncClient(timeout=120.0, headers={"User-Agent": FILAMENT_COLORS_USER_AGENT})


@router.get("/colors/sync/manufacturers", response_model=list[FilamentColorsManufacturer])
async def list_filamentcolors_manufacturers(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Manufacturers FilamentColors.xyz has swatches for, for the sync dialog.

    ``in_catalog`` marks the ones the local color catalog already has entries for.
    """
    global _filamentcolors_manufacturers_cache

    cached = _filamentcolors_manufacturers_cache
    if cached is not None and time.monotonic() - cached[0] < FILAMENT_COLORS_MANUFACTURERS_TTL:
        manufacturers = cached[1]
    else:
        manufacturers = []
        try:
            budget = _RetryBudget(FILAMENT_COLORS_LIST_TOTAL_RETRY_WAIT, FILAMENT_COLORS_LIST_MAX_RETRY_WAIT)
            async with _filamentcolors_client() as client:
                page = 1
                while True:
                    data = await _filamentcolors_get(client, "manufacturer", {"page": page}, budget)
                    results = data.get("results", [])
                    manufacturers.extend(
                        {"id": m["id"], "name": m["name"]}
                        for m in results
                        if isinstance(m, dict) and isinstance(m.get("id"), int) and m.get("name")
                    )
                    if not results or not data.get("next"):
                        break
                    page += 1
        except httpx.HTTPError as e:
            logger.error("HTTP error listing FilamentColors.xyz manufacturers: %s", e)
            raise HTTPException(
                status_code=502, detail="Could not load the manufacturer list from FilamentColors.xyz"
            ) from e
        manufacturers.sort(key=lambda m: m["name"].lower())
        _filamentcolors_manufacturers_cache = (time.monotonic(), manufacturers)

    known = {
        name.lower() for name in (await db.execute(select(ColorCatalogEntry.manufacturer).distinct())).scalars().all()
    }
    return [FilamentColorsManufacturer(**m, in_catalog=m["name"].lower() in known) for m in manufacturers]


_STREAM_DONE = object()


async def _with_keepalive(events: AsyncIterator[str], interval: float) -> AsyncIterator[str]:
    """Pass ``events`` through, adding an SSE comment line whenever none arrived for ``interval`` seconds.

    A long wait (a throttled request, a slow page) would otherwise leave the
    connection silent, and reverse proxies close those after their read
    timeout (nginx: 60 s by default). Clients ignore comment lines.
    """
    queue: asyncio.Queue[Any] = asyncio.Queue()

    async def pump() -> None:
        try:
            async for event in events:
                await queue.put(event)
        finally:
            await queue.put(_STREAM_DONE)

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=interval)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if event is _STREAM_DONE:
                break
            yield event
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@router.post("/colors/sync")
async def sync_from_filamentcolors(
    body: ColorSyncRequest | None = None,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Sync colors from FilamentColors.xyz API with progress streaming.

    Without a body (or without ``manufacturer_ids``) every manufacturer is synced;
    otherwise only the swatches of the listed FilamentColors.xyz manufacturer ids.
    A few manufacturers are fetched one by one; a selection of more than
    ``FILAMENT_COLORS_SELECTION_LIMIT`` costs more requests than the whole catalog
    has pages, so it runs the paged full sync and keeps the selected ones.
    """
    manufacturer_ids = list(dict.fromkeys(body.manufacturer_ids)) if body and body.manufacturer_ids else None
    # The ids to fetch one by one; None runs the paged full sync (for everything or a big selection).
    one_by_one: list[int] | None = None
    # Set for a big selection: the paged full sync only imports these manufacturers.
    keep_only: set[int] | None = None
    if manufacturer_ids is not None:
        if len(manufacturer_ids) <= FILAMENT_COLORS_SELECTION_LIMIT:
            one_by_one = manufacturer_ids
        else:
            keep_only = set(manufacturer_ids)

    async def generate():
        from backend.app.core.database import async_session

        added = 0
        skipped = 0
        total_fetched = 0
        total_available = 0

        def progress_event(kind: str) -> str:
            event = {
                "type": kind,
                "added": added,
                "skipped": skipped,
                "total_fetched": total_fetched,
                "total_available": total_available,
            }
            return f"data: {json.dumps(event)}\n\n"

        async def import_page(results: list[dict[str, Any]]) -> None:
            nonlocal added, skipped, total_fetched
            total_fetched += len(results)
            if keep_only is not None:
                results = [
                    swatch
                    for swatch in results
                    if isinstance(swatch.get("manufacturer"), dict) and swatch["manufacturer"].get("id") in keep_only
                ]
            async with async_session() as db:
                page_added, page_skipped = await _import_swatches(db, results)
            added += page_added
            skipped += page_skipped

        try:
            budget = _RetryBudget()
            async with _filamentcolors_client() as client:
                if one_by_one is None:
                    page = 1
                    while True:
                        data = await _filamentcolors_get(
                            client, "swatch", {"page": page, "page_size": FILAMENT_COLORS_PAGE_SIZE}, budget
                        )
                        total_available = data.get("count", total_available)
                        results = data.get("results", [])
                        if not results:
                            break

                        await import_page(results)
                        yield progress_event("progress")

                        if not data.get("next") or total_fetched >= total_available:
                            break
                        page += 1
                else:
                    # Ask for every manufacturer's first page up front so the progress
                    # total covers the whole selection from the start.
                    first_pages: dict[int, dict[str, Any]] = {}
                    for manufacturer_id in one_by_one:
                        first_pages[manufacturer_id] = await _filamentcolors_get(
                            client,
                            "swatch",
                            {"manufacturer__id": manufacturer_id, "page": 1, "page_size": FILAMENT_COLORS_PAGE_SIZE},
                            budget,
                        )
                        total_available += first_pages[manufacturer_id].get("count", 0)

                    for manufacturer_id in one_by_one:
                        data = first_pages[manufacturer_id]
                        page = 1
                        while True:
                            results = data.get("results", [])
                            if not results:
                                break

                            await import_page(results)
                            yield progress_event("progress")

                            if not data.get("next"):
                                break
                            page += 1
                            data = await _filamentcolors_get(
                                client,
                                "swatch",
                                {
                                    "manufacturer__id": manufacturer_id,
                                    "page": page,
                                    "page_size": FILAMENT_COLORS_PAGE_SIZE,
                                },
                                budget,
                            )

            yield progress_event("complete")

        except httpx.HTTPError as e:
            logger.error("HTTP error syncing from FilamentColors.xyz: %s", e)
            yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"
        except Exception as e:
            logger.error("Error syncing from FilamentColors.xyz: %s", e)
            yield f"data: {json.dumps({'type': 'error', 'error': 'Unexpected error during sync'})}\n\n"

    return StreamingResponse(
        _with_keepalive(generate(), FILAMENT_COLORS_KEEPALIVE_INTERVAL), media_type="text/event-stream"
    )


# ── Spool CRUD ───────────────────────────────────────────────────────────────


@router.get("/spools", response_model=list[SpoolResponse])
async def list_spools(
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """List all spools, excluding archived by default."""
    query = select(Spool).options(*spool_response_loads())
    if not include_archived:
        query = query.where(Spool.archived_at.is_(None))
    query = query.order_by(Spool.material, Spool.brand, Spool.color_name)
    result = await db.execute(query)
    return list(result.scalars().all())


# ── CSV import / export (#1576) ──────────────────────────────────────────────
# Declared before the dynamic `/spools/{spool_id}` route below so the literal
# `export` / `import` segments match here instead of being parsed as an int id.


@router.get("/spools/export")
async def export_spools_csv(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Export the active inventory as CSV (same schema the importer accepts)."""

    query = (
        select(Spool)
        # The supplier columns (#2988) read the assignments off each row.
        .options(selectinload(Spool.supplier_links).selectinload(SpoolSupplier.supplier))
        .where(Spool.archived_at.is_(None))
        .order_by(Spool.material, Spool.brand, Spool.color_name)
    )
    result = await db.execute(query)
    spools = list(result.scalars().all())
    content = serialize(spools)
    # Date-stamp the filename so repeat exports don't overwrite each other in
    # the browser's default download folder.
    filename = f"bambuddy_inventory_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _continue_spool_ids_after(db: AsyncSession, highest: int) -> None:
    """Make the next new spool's id follow the ids an import kept (#3520).

    The kept rows are flushed first. SQLite's AUTOINCREMENT then already
    continues after them; a PostgreSQL sequence knows nothing of ids given
    explicitly and would hand out one of them next. Only ever raised: every
    kept id is above what the sequence has given out (``_decide_ids``).
    """
    await db.flush()
    if is_sqlite():
        return
    sequence = (await db.execute(text("SELECT pg_get_serial_sequence('spool', 'id')"))).scalar()
    if sequence:
        await db.execute(text("SELECT setval(:s, :v)"), {"s": sequence, "v": highest})


@router.post("/spools/import", response_model=ImportPreview | ImportResult)
async def import_spools_csv(
    file: UploadFile = File(...),
    dry_run: bool = Query(False),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Import spools from a CSV file.

    With ``dry_run=true`` returns an ImportPreview (per-row valid/error/skipped,
    colours resolved) and writes nothing — the UI shows this before the user
    confirms. With ``dry_run=false`` it validates the same way and then persists
    only the valid rows in a single transaction (invalid rows are skipped, the
    user fixes the CSV and re-uploads), returning an ImportResult summary.
    """

    def _too_large() -> HTTPException:
        return HTTPException(
            status_code=413,
            detail={
                "code": "csv_import_too_large",
                "message": f"CSV file exceeds the {MAX_CSV_IMPORT_BYTES // (1024 * 1024)} MB limit.",
            },
        )

    # Reject by declared size first (fast path when Content-Length is set), then
    # read in bounded chunks and bail the moment the accumulated body crosses the
    # cap — file.size is None for chunked uploads, so the loop is what actually
    # keeps an oversized stream from filling memory.
    if file.size is not None and file.size > MAX_CSV_IMPORT_BYTES:
        raise _too_large()
    raw = bytearray()
    while chunk := await file.read(_CSV_UPLOAD_CHUNK_BYTES):
        raw.extend(chunk)
        if len(raw) > MAX_CSV_IMPORT_BYTES:
            raise _too_large()
    preview = await parse_and_validate(bytes(raw), db)

    if dry_run:
        return preview

    async def add_spool(row: ImportRowResult) -> None:
        # Deliberately no material-number inheritance here (#2870), unlike
        # the other create paths: the file is authoritative. A CSV that
        # leaves the column blank is stating "no number", not asking for
        # one to be guessed from whatever else is in the inventory.
        # A weight_locked stated in the file is kept; without one, a used
        # weight in it is locked (the parser leaves the key out then).
        payload = dict(row.spool or {})
        spool = Spool(**_lock_entered_weight(payload, {"weight_locked"} & payload.keys()))
        # A tag that comes in with the spool leaves any archived spool that
        # still carries it, as link-tag recycles it (#3324).
        await _release_tags_from_archived_spools(db, spool.tag_uid, spool.tray_uuid)
        if row.keeps_id is not None:
            spool.id = row.keeps_id
        db.add(spool)
        # Supplier assignments resolved by name during parsing (#2988).
        # Flush first so the spool has an id to hang the links on.
        if row.supplier_ids:
            await db.flush()
            for supplier_id in row.supplier_ids:
                db.add(
                    SpoolSupplier(
                        spool_id=spool.id,
                        supplier_id=supplier_id,
                        is_purchase_source=supplier_id == row.purchase_supplier_id,
                    )
                )

    valid_rows = [row for row in preview.rows if row.status == "valid" and row.spool is not None]
    # Rows keeping their id go in first (#3520): a row without one takes the
    # next free id, which could be one a later row in the file still needs.
    kept_ids = [row.keeps_id for row in valid_rows if row.keeps_id is not None]
    for row in valid_rows:
        if row.keeps_id is not None:
            await add_spool(row)
    if kept_ids:
        await _continue_spool_ids_after(db, max(kept_ids))
    for row in valid_rows:
        if row.keeps_id is None:
            await add_spool(row)
    created = len(valid_rows)

    if created:
        await db.commit()
        await ws_manager.broadcast({"type": "inventory_changed"})

    return ImportResult(
        created=created,
        skipped=preview.skipped_count,
        errors=preview.error_count,
        error_rows=[r for r in preview.rows if r.status == "error"],
    )


@router.get("/spools/by-tag", response_model=SpoolResponse)
async def get_spool_by_tag(
    tray_uuid: str | None = None,
    tag_uid: str | None = None,
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(Permission.INVENTORY_READ, Permission.INVENTORY_UPDATE),
):
    """Find a single spool by its NFC ``tray_uuid`` and/or ``tag_uid``.

    Lets NFC inventory integrations dedupe a scan without listing the whole
    inventory. ``tray_uuid`` is the primary identifier (it matches the value the
    AMS reports over MQTT), so it is tried first; ``tag_uid`` is the fallback.
    At least one identifier must be supplied. Returns 404 when nothing matches.

    Accepts ``inventory:read`` OR ``inventory:update`` so a Manage-Inventory API
    key (which has ``inventory:update`` via ``can_manage_inventory``) can read a
    spool back without widening the global ``INVENTORY_READ`` scope mapping (#1663).
    """
    normalized_tray_uuid = normalize_tray_uuid(tray_uuid) or None
    normalized_tag_uid = normalize_tag_uid(tag_uid) or None

    if not normalized_tray_uuid and not normalized_tag_uid:
        raise HTTPException(400, "Provide tray_uuid and/or tag_uid")

    base_query = select(Spool).options(*spool_response_loads())
    if not include_archived:
        base_query = base_query.where(Spool.archived_at.is_(None))

    for column, value in (
        (Spool.tray_uuid, normalized_tray_uuid),
        (Spool.tag_uid, normalized_tag_uid),
    ):
        if not value:
            continue
        result = await db.execute(base_query.where(func.upper(column) == value).order_by(Spool.id))
        spool = result.scalars().first()
        if spool:
            return spool

    raise HTTPException(404, "Spool not found")


@router.get("/spools/{spool_id}", response_model=SpoolResponse)
async def get_spool(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Get a single spool with k_profiles."""
    result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(404, "Spool not found")
    return spool


@router.get("/preset-nozzle-range", response_model=PresetNozzleRangeResponse)
async def get_preset_nozzle_range(
    slicer_filament: str = Query(..., min_length=1, max_length=200),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """The nozzle temperature range the preset ``slicer_filament`` names carries (#3769).

    Resolved for the caller, with their own Bambu Cloud sign-in for a custom
    cloud preset, and nothing is stored: the spool dialog prefills its optional
    range from this and saves the numbers only when the user touches the field.
    A preset that is unknown, has no range or cannot be looked up answers with
    empty values, never an error.
    """
    # An API key has no signed-in user; its owner's cloud sign-in is the one to
    # use, as when it assigns a spool (#3519), but only when the key itself may
    # reach the cloud ("Allow Cloud Access"), as /cloud/* requires. The key's
    # permissions are the owner's narrowed by its scope flags, so asking the
    # actor covers both.
    preset_user = current_user
    if preset_user is None and isinstance(actor, ApiKeyActor) and actor.has_permission(Permission.CLOUD_AUTH.value):
        preset_user = await load_preset_lookup_user(db, actor.id)

    found = await resolve_preset_nozzle_range(db=db, user=preset_user, slicer_filament=slicer_filament)
    if found is None:
        return PresetNozzleRangeResponse()
    return PresetNozzleRangeResponse(nozzle_temp_min=found.min, nozzle_temp_max=found.max, source=found.source)


async def _release_tags_from_archived_spools(db: AsyncSession, tag_uid: str | None, tray_uuid: str | None) -> None:
    """Clear a tag from archived spools before an imported spool takes it.

    The import stores tag ids normalised (hex, upper case), so the compare is
    the upper-cased one link-tag uses.
    """
    for column, value in ((Spool.tag_uid, tag_uid), (Spool.tray_uuid, tray_uuid)):
        if not value:
            continue
        archived = await db.execute(
            select(Spool).where(func.upper(column) == value.upper(), Spool.archived_at.is_not(None))
        )
        for old_spool in archived.scalars().all():
            setattr(old_spool, column.key, None)


def _lock_entered_weight(payload: dict, fields_set: set[str]) -> dict:
    """A used weight entered for a new spool is locked, as an edited one is:
    otherwise the AMS remain% sync can overwrite it on its first pass. An
    explicit ``weight_locked`` from the client wins."""
    if (payload.get("weight_used") or 0) > 0 and "weight_locked" not in fields_set:
        payload["weight_locked"] = True
    return payload


@router.post("/spools", response_model=SpoolResponse)
async def create_spool(
    spool_data: SpoolCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Create a new spool."""
    try:
        payload = await prepare_internal_spool_payload(db, spool_data.model_dump(), set(spool_data.model_fields_set))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload = _lock_entered_weight(payload, set(spool_data.model_fields_set))
    # A new spool of an already-numbered product inherits its material number (#2870).
    payload = await apply_material_number_inheritance(db, payload)
    spool = Spool(**payload)
    db.add(spool)
    await db.flush()
    # A new spool of a product that already carries supplier assignments
    # inherits the source list (#2988).
    await apply_supplier_inheritance(db, spool)
    # ...and the product's profile default, where the request brought none (#1326).
    await profile_defaults.fill_internal_spool(db, spool)
    await db.commit()
    await db.refresh(spool)
    result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id == spool.id))
    await ws_manager.broadcast({"type": "inventory_changed"})
    return result.scalar_one()


@router.post("/spools/bulk", response_model=list[SpoolResponse])
async def bulk_create_spools(
    data: SpoolBulkCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Create multiple identical spools."""
    spools = []
    fields_set = set(data.spool.model_fields_set)
    try:
        payload = await prepare_internal_spool_payload(db, data.spool.model_dump(), fields_set)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload = _lock_entered_weight(payload, fields_set)
    # A new spool of an already-numbered product inherits its material number (#2870).
    payload = await apply_material_number_inheritance(db, payload)
    for _ in range(data.quantity):
        spool = Spool(**payload)
        db.add(spool)
        spools.append(spool)
    await db.flush()
    # Every copy gets its own link rows, from one donor lookup (#2988).
    await apply_supplier_inheritance_to_batch(db, spools)
    # Every copy is the same product, so one profile default for all (#1326).
    if spools:
        first = spools[0]
        resolved = await profile_defaults.resolve_profile_default(
            db, brand=first.brand, material=first.material, subtype=first.subtype, color_name=first.color_name
        )
        for spool in spools:
            await profile_defaults.fill_internal_spool(db, spool, resolved=resolved)
    await db.commit()
    ids = [s.id for s in spools]
    result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id.in_(ids)))
    await ws_manager.broadcast({"type": "inventory_changed"})
    return list(result.scalars().all())


@router.patch("/spools/{spool_id}", response_model=SpoolResponse)
async def update_spool(
    spool_id: int,
    spool_data: SpoolUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Update a spool."""
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(404, "Spool not found")

    update_data = spool_data.model_dump(exclude_unset=True)
    try:
        update_data = await prepare_internal_spool_payload(db, update_data, set(spool_data.model_fields_set))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Auto-lock weight when user explicitly sets weight_used
    if "weight_used" in update_data and "weight_locked" not in update_data:
        update_data["weight_locked"] = True
    # A drying date set by hand is not the AMS cycle the temperature and
    # hours describe, so they go with it (#2863).
    if "last_dried_at" in update_data:
        update_data["last_dried_temp"] = None
        update_data["last_dried_hours"] = None

    for field, value in update_data.items():
        setattr(spool, field, value)

    await db.commit()
    result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id == spool_id))
    await ws_manager.broadcast({"type": "inventory_changed"})
    return result.scalar_one()


@router.delete("/spools/{spool_id}")
async def delete_spool(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Hard delete a spool."""
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(404, "Spool not found")

    freed = await _release_slots(db, [spool.id])
    await db.delete(spool)
    await db.commit()
    await ws_manager.broadcast({"type": "inventory_changed"})
    await _announce_freed_slots(freed)
    return {"status": "deleted"}


async def _release_slots(db: AsyncSession, spool_ids: list[int]) -> list[tuple[int, int, int]]:
    """Unassign archived or deleted spools from their AMS slots; returns the
    freed slots.

    Assigning refuses an archived spool and nothing downstream checks the flag,
    so a slot left pointing at one would keep showing it and charge it the next
    print's usage. A deleted spool's slots go with it, but other tabs refresh
    their slot views only when the slots are announced. The caller commits,
    then announces the slots.
    """
    if not spool_ids:
        return []
    rows = (await db.execute(select(SpoolAssignment).where(SpoolAssignment.spool_id.in_(spool_ids)))).scalars().all()
    freed = [(a.printer_id, a.ams_id, a.tray_id) for a in rows]
    for assignment in rows:
        await db.delete(assignment)
    return freed


async def _announce_freed_slots(freed: list[tuple[int, int, int]]) -> None:
    for printer_id, ams_id, tray_id in freed:
        await ws_manager.broadcast(
            {"type": "spool_assignment_changed", "printer_id": printer_id, "ams_id": ams_id, "tray_id": tray_id}
        )


@router.post("/spools/{spool_id}/archive", response_model=SpoolResponse)
async def archive_spool(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Soft-delete a spool by setting archived_at."""

    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(404, "Spool not found")

    spool.archived_at = datetime.now(timezone.utc)
    freed = await _release_slots(db, [spool.id])
    await db.commit()
    result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id == spool_id))
    await ws_manager.broadcast({"type": "inventory_changed"})
    await _announce_freed_slots(freed)
    return result.scalar_one()


@router.post("/spools/{spool_id}/restore", response_model=SpoolResponse)
async def restore_spool(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Restore an archived spool."""
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(404, "Spool not found")

    spool.archived_at = None
    await db.commit()
    result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id == spool_id))
    await ws_manager.broadcast({"type": "inventory_changed"})
    return result.scalar_one()


@router.post("/spools/{spool_id}/reset-consumed-counter", response_model=SpoolResponse)
async def reset_spool_consumed_counter(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Zero the displayed "Total Consumed" counter without touching remaining.

    Stamps `weight_used_baseline = weight_used` so the Inventory page's
    `weight_used - baseline` display reads 0, while `label_weight -
    weight_used` (remaining) is unchanged. weight_locked is also left
    alone — the spool keeps receiving AMS auto-sync updates. Matches
    Spoolman's split between used_weight and remaining_weight (#1390).

    The earlier name `/reset-usage` was misleading: callers reasonably
    expected `weight_used` itself to drop to 0 and were surprised when
    the response showed it unchanged. The current name describes what
    the endpoint actually does — reset the "Total Consumed" counter
    widget, not the lifetime weight_used field.
    """
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(404, "Spool not found")

    spool.weight_used_baseline = spool.weight_used or 0
    await db.commit()
    result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id == spool_id))
    await ws_manager.broadcast({"type": "inventory_changed"})
    return result.scalar_one()


@router.post("/spools/reset-consumed-counter-bulk")
async def bulk_reset_spool_consumed_counter(
    payload: dict,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Bulk-stamp baseline = weight_used across the given spool IDs.

    Caller passes an explicit list of IDs — no "reset all" shortcut, since
    a typo on a wildcard would wipe the entire inventory's tracking.
    Same semantics as the per-spool endpoint: remaining is preserved,
    weight_locked is left alone.
    """
    spool_ids = payload.get("spool_ids")
    if not isinstance(spool_ids, list) or not spool_ids:
        raise HTTPException(400, "spool_ids must be a non-empty list")
    if not all(isinstance(sid, int) for sid in spool_ids):
        raise HTTPException(400, "spool_ids must contain integers")

    result = await db.execute(select(Spool).where(Spool.id.in_(spool_ids)))
    spools = list(result.scalars().all())
    for spool in spools:
        spool.weight_used_baseline = spool.weight_used or 0
    await db.commit()
    await ws_manager.broadcast({"type": "inventory_changed"})
    found = {spool.id for spool in spools}
    return {"reset": len(spools), "not_found": [sid for sid in spool_ids if sid not in found]}


class BulkUpdateRequest(BaseModel):
    ids: list[int] = Field(..., min_length=1, max_length=500)
    update: SpoolUpdate


class BulkIdsRequest(BaseModel):
    ids: list[int] = Field(..., min_length=1, max_length=500)


@router.post("/spools/bulk-update")
async def bulk_update_spools(
    payload: BulkUpdateRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Apply the same partial update to every listed spool.

    Per-spool errors are collected and returned alongside the success count so
    a single bad ID doesn't abort the whole batch. Unknown IDs are reported
    in the ``not_found`` list.
    """
    update_data = payload.update.model_dump(exclude_unset=True)
    fields_set = set(payload.update.model_fields_set)
    if not update_data:
        raise HTTPException(status_code=400, detail="update must include at least one field")
    try:
        prepared = await prepare_internal_spool_payload(db, update_data, fields_set)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Auto-lock weight when the user explicitly sets weight_used — mirrors the
    # per-spool PATCH behaviour so bulk edits don't desync the lock state.
    if "weight_used" in prepared and "weight_locked" not in prepared:
        prepared["weight_locked"] = True
    # Same rule as the per-spool PATCH: a hand-set drying date drops the
    # temperature and hours of the AMS cycle it replaces (#2863).
    if "last_dried_at" in prepared:
        prepared["last_dried_temp"] = None
        prepared["last_dried_hours"] = None

    result = await db.execute(select(Spool).where(Spool.id.in_(payload.ids)))
    spools = {s.id: s for s in result.scalars().all()}
    not_found = [sid for sid in payload.ids if sid not in spools]
    updated_ids: list[int] = []
    for sid, spool in spools.items():
        for field, value in prepared.items():
            setattr(spool, field, value)
        updated_ids.append(sid)
    await db.commit()
    if updated_ids:
        await ws_manager.broadcast({"type": "inventory_changed"})
    return {"updated": len(updated_ids), "not_found": not_found}


@router.post("/spools/bulk-delete")
async def bulk_delete_spools(
    payload: BulkIdsRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Hard-delete every listed spool. Unknown IDs are returned in not_found."""
    result = await db.execute(select(Spool).where(Spool.id.in_(payload.ids)))
    spools = list(result.scalars().all())
    found_ids = {s.id for s in spools}
    not_found = [sid for sid in payload.ids if sid not in found_ids]
    freed = await _release_slots(db, list(found_ids))
    for spool in spools:
        await db.delete(spool)
    await db.commit()
    if spools:
        await ws_manager.broadcast({"type": "inventory_changed"})
    await _announce_freed_slots(freed)
    return {"deleted": len(spools), "not_found": not_found}


@router.post("/spools/bulk-archive")
async def bulk_archive_spools(
    payload: BulkIdsRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Soft-archive every listed spool (sets archived_at). Already-archived spools are left alone and counted in already_archived."""

    result = await db.execute(select(Spool).where(Spool.id.in_(payload.ids)))
    spools = list(result.scalars().all())
    found_ids = {s.id for s in spools}
    not_found = [sid for sid in payload.ids if sid not in found_ids]
    archived: list[int] = []
    already: list[int] = []
    now = datetime.now(timezone.utc)
    for spool in spools:
        if spool.archived_at is not None:
            already.append(spool.id)
            continue
        spool.archived_at = now
        archived.append(spool.id)
    # Already-archived ones too: archived before archiving released slots.
    freed = await _release_slots(db, archived + already)
    await db.commit()
    if archived:
        await ws_manager.broadcast({"type": "inventory_changed"})
    await _announce_freed_slots(freed)
    return {"archived": len(archived), "already_archived": already, "not_found": not_found}


@router.post("/spools/bulk-restore")
async def bulk_restore_spools(
    payload: BulkIdsRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Restore every listed archived spool. Non-archived rows are no-ops counted in already_active."""
    result = await db.execute(select(Spool).where(Spool.id.in_(payload.ids)))
    spools = list(result.scalars().all())
    found_ids = {s.id for s in spools}
    not_found = [sid for sid in payload.ids if sid not in found_ids]
    restored: list[int] = []
    already: list[int] = []
    for spool in spools:
        if spool.archived_at is None:
            already.append(spool.id)
            continue
        spool.archived_at = None
        restored.append(spool.id)
    await db.commit()
    if restored:
        await ws_manager.broadcast({"type": "inventory_changed"})
    return {"restored": len(restored), "already_active": already, "not_found": not_found}


# ── K-Profiles ───────────────────────────────────────────────────────────────


@router.get("/spools/{spool_id}/k-profiles", response_model=list[SpoolKProfileResponse])
async def list_k_profiles(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """List K-profiles for a spool."""
    result = await db.execute(select(SpoolKProfile).where(SpoolKProfile.spool_id == spool_id))
    return list(result.scalars().all())


@router.put("/spools/{spool_id}/k-profiles", response_model=list[SpoolKProfileResponse])
async def replace_k_profiles(
    spool_id: int,
    profiles: list[SpoolKProfileBase],
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Replace all K-profiles for a spool (batch save).

    A caller limited to some printers (#1727) replaces only theirs: the
    profiles of printers it cannot see -- which its form never showed, a new
    spool's from its product's profile default (#1326) among them -- stay.
    """
    # Verify spool exists
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    if not result.scalar_one_or_none():
        raise HTTPException(404, "Spool not found")

    # Delete existing
    existing = await db.execute(select(SpoolKProfile).where(SpoolKProfile.spool_id == spool_id))
    for old in existing.scalars().all():
        if printer_scope.allows(old.printer_id):
            await db.delete(old)

    # Create new
    new_profiles = []
    for p in profiles:
        if not printer_scope.allows(p.printer_id):
            continue
        kp = SpoolKProfile(spool_id=spool_id, **p.model_dump())
        db.add(kp)
        new_profiles.append(kp)

    await db.commit()
    for kp in new_profiles:
        await db.refresh(kp)
    return new_profiles


@router.put("/spools/{spool_id}/suppliers", response_model=list[SpoolSupplierResponse])
async def replace_spool_suppliers(
    spool_id: int,
    links: list[SpoolSupplierLinkInput],
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Replace a spool's supplier assignments (#2988, batch save).

    Same replace-all shape as the k-profiles endpoint. At most one assignment
    may be the purchase source — the record of where this concrete spool was
    actually bought; the rest read as alternative sources.
    """
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    if not result.scalar_one_or_none():
        raise HTTPException(404, "Spool not found")

    supplier_ids = [link.supplier_id for link in links]
    if len(set(supplier_ids)) != len(supplier_ids):
        raise HTTPException(400, "Duplicate supplier in assignment list")
    if sum(1 for link in links if link.is_purchase_source) > 1:
        raise HTTPException(400, "Only one assignment can be the purchase source")
    if supplier_ids:
        found = await db.execute(select(Supplier.id).where(Supplier.id.in_(supplier_ids)))
        missing = set(supplier_ids) - {row[0] for row in found.all()}
        if missing:
            raise HTTPException(404, f"Supplier(s) not found: {sorted(missing)}")

    existing = await db.execute(select(SpoolSupplier).where(SpoolSupplier.spool_id == spool_id))
    for old in existing.scalars().all():
        await db.delete(old)
    await db.flush()

    new_links = []
    for link in links:
        row = SpoolSupplier(spool_id=spool_id, **link.model_dump())
        db.add(row)
        new_links.append(row)

    await db.commit()
    refreshed = await db.execute(
        select(SpoolSupplier)
        .options(selectinload(SpoolSupplier.supplier))
        .where(SpoolSupplier.id.in_([row.id for row in new_links]))
        .order_by(SpoolSupplier.id)
    )
    await ws_manager.broadcast({"type": "inventory_changed"})
    return list(refreshed.scalars().all())


@router.get("/spools/{spool_id}/filament-presets", response_model=list[SpoolFilamentPresetResponse])
async def list_filament_presets(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """List per-printer-model preset overrides for a spool.

    A dedicated endpoint rather than a field on ``SpoolResponse``: the
    inventory list returns every spool the user owns, and only the spool form
    and the assign path ever need this list, one spool at a time.
    """
    result = await db.execute(select(SpoolFilamentPreset).where(SpoolFilamentPreset.spool_id == spool_id))
    return list(result.scalars().all())


@router.put("/spools/{spool_id}/filament-presets", response_model=list[SpoolFilamentPresetResponse])
async def replace_filament_presets(
    spool_id: int,
    presets: list[SpoolFilamentPresetBase],
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Replace all per-printer-model preset overrides for a spool.

    Replace rather than merge, matching the K-profile endpoint next door: the
    spool form always holds the complete set, and an empty list is how the
    user clears every override back to the spool's own preset.
    """
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    if not result.scalar_one_or_none():
        raise HTTPException(404, "Spool not found")

    # (model, diameter) is UNIQUE, so a payload that names one twice would
    # fail on flush with an IntegrityError the client cannot act on. Reject it
    # by name instead -- and reject it BEFORE deleting the existing rows, so a
    # bad request cannot wipe overrides it then fails to replace.
    seen: set[tuple[str, str]] = set()
    for p in presets:
        key = (p.printer_model, p.nozzle_diameter)
        if key in seen:
            raise HTTPException(
                422,
                f"Duplicate override for model {p.printer_model!r} nozzle {p.nozzle_diameter or 'any'!r}",
            )
        seen.add(key)

    existing = await db.execute(select(SpoolFilamentPreset).where(SpoolFilamentPreset.spool_id == spool_id))
    for old in existing.scalars().all():
        await db.delete(old)
    # Land the deletes before the inserts: within one transaction SQLAlchemy is
    # free to order the INSERTs first, which trips the UNIQUE constraint
    # against rows this call is about to remove.
    await db.flush()

    new_presets = []
    for p in presets:
        row = SpoolFilamentPreset(spool_id=spool_id, **p.model_dump())
        db.add(row)
        new_presets.append(row)

    await db.commit()
    for row in new_presets:
        await db.refresh(row)
    return new_presets


# ── Profile defaults (#1326) ─────────────────────────────────────────────────
#
# Shared by both inventory modes: a default is keyed on the product, not on a
# spool. Applying one to existing spools is the only mode-specific part, so
# the Spoolman twin of the apply route lives in spoolman_inventory.py.


def _profile_default_response(row: FilamentProfileDefault, scope: PrinterScope) -> FilamentProfileDefaultResponse:
    return FilamentProfileDefaultResponse(
        id=row.id,
        brand=row.brand,
        material=row.material,
        subtype=row.subtype,
        color_name=row.color_name,
        slicer_filament=row.slicer_filament,
        slicer_filament_name=row.slicer_filament_name,
        presets=[SpoolFilamentPresetBase.model_validate(p, from_attributes=True) for p in row.presets],
        # A caller limited to some printers (#1727) sees only theirs.
        k_profiles=[
            SpoolKProfileBase.model_validate(k, from_attributes=True)
            for k in row.k_profiles
            if scope.allows(k.printer_id)
        ],
        updated_at=row.updated_at,
    )


@router.get("/profile-defaults", response_model=list[FilamentProfileDefaultResponse])
async def list_profile_defaults(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Every profile default, ordered by product."""
    result = await db.execute(
        select(FilamentProfileDefault)
        .options(selectinload(FilamentProfileDefault.presets), selectinload(FilamentProfileDefault.k_profiles))
        .order_by(
            func.lower(FilamentProfileDefault.brand),
            func.lower(FilamentProfileDefault.material),
            func.lower(FilamentProfileDefault.subtype),
            func.lower(FilamentProfileDefault.color_name),
        )
    )
    return [_profile_default_response(row, printer_scope) for row in result.scalars().all()]


@router.get("/profile-defaults/resolve", response_model=ResolvedProfileDefault | None)
async def resolve_profile_default(
    material: str,
    brand: str = "",
    subtype: str = "",
    color_name: str = "",
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """What a new spool of this product starts with; null when it has no default.

    The spool form fills its Printers tab from this, so the user sees what the
    create will apply before saving.
    """
    resolved = await profile_defaults.resolve_profile_default(
        db, brand=brand, material=material, subtype=subtype, color_name=color_name
    )
    if resolved is None:
        return None
    return ResolvedProfileDefault(
        slicer_filament=resolved.slicer_filament,
        slicer_filament_name=resolved.slicer_filament_name,
        presets=[SpoolFilamentPresetBase(**p) for p in resolved.presets],
        k_profiles=[SpoolKProfileBase(**k) for k in resolved.k_profiles if printer_scope.allows(k["printer_id"])],
        default_ids=resolved.default_ids,
    )


@router.put("/profile-defaults", response_model=FilamentProfileDefaultResponse)
async def save_profile_default(
    data: FilamentProfileDefaultWrite,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Create or replace the default for the product in the body.

    A full replacement, like the spool's own K-profile and preset endpoints:
    the body is everything the default holds. K profiles of printers the
    caller cannot see are kept rather than cleared, and the body's rows for
    them are ignored.
    """
    # Duplicates rejected by name, before anything is written.
    seen_presets: set[tuple[str, str]] = set()
    for p in data.presets:
        key = (p.printer_model, p.nozzle_diameter)
        if key in seen_presets:
            raise HTTPException(
                422, f"Duplicate override for model {p.printer_model!r} nozzle {p.nozzle_diameter or 'any'!r}"
            )
        seen_presets.add(key)
    seen_hotends: set[tuple[int, int, str]] = set()
    for k in data.k_profiles:
        key = profile_defaults.hotend_key(k.printer_id, k.extruder, k.nozzle_diameter)
        if key in seen_hotends:
            raise HTTPException(422, f"Duplicate K profile for printer {k.printer_id} extruder {k.extruder}")
        seen_hotends.add(key)
    # Rows for printers the caller cannot see are ignored, as the spool's own
    # K-profile save does: a form opened on a spool shows them all, and saving
    # it as the default must not fail over rows the caller cannot change.
    k_profiles = [k for k in data.k_profiles if printer_scope.allows(k.printer_id)]
    printer_ids = {k.printer_id for k in k_profiles}
    if printer_ids:
        found = set((await db.execute(select(Printer.id).where(Printer.id.in_(printer_ids)))).scalars().all())
        if printer_ids - found:
            raise HTTPException(404, "Printer not found")

    key = profile_defaults.product_key(
        brand=data.brand, material=data.material, subtype=data.subtype, color_name=data.color_name
    )
    existing = await profile_defaults.find_default(db, key)
    keep = (
        {k.printer_id for k in existing.k_profiles if not printer_scope.allows(k.printer_id)}
        if existing is not None
        else set()
    )
    row = await profile_defaults.save_default(
        db,
        key,
        slicer_filament=data.slicer_filament,
        slicer_filament_name=data.slicer_filament_name,
        presets=[p.model_dump() for p in data.presets],
        k_profiles=[k.model_dump() for k in k_profiles],
        keep_printer_ids=keep,
    )
    await db.commit()
    row = await profile_defaults.load_default(db, row.id)
    assert row is not None
    return _profile_default_response(row, printer_scope)


@router.delete("/profile-defaults/{default_id}")
async def delete_profile_default(
    default_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Delete a default. Spools that already got its profiles keep them."""
    row = await profile_defaults.load_default(db, default_id)
    if row is None:
        raise HTTPException(404, "Profile default not found")
    if any(not printer_scope.allows(k.printer_id) for k in row.k_profiles):
        raise HTTPException(403, "This default holds K profiles for printers you cannot access")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted"}


@router.post("/profile-defaults/{default_id}/apply", response_model=ProfileDefaultApplyResult)
async def apply_profile_default(
    default_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Fill in what active spools of this default's product do not have yet.

    Never overwrites: a spool keeps its own preset, its preset per model and
    nozzle, and its K profile per hotend.
    """
    row = await profile_defaults.load_default(db, default_id)
    if row is None:
        raise HTTPException(404, "Profile default not found")
    updated = await profile_defaults.apply_to_internal_spools(db, row)
    await db.commit()
    if updated:
        await ws_manager.broadcast({"type": "inventory_changed"})
    return ProfileDefaultApplyResult(updated=updated)


# ── Spool Assignments ────────────────────────────────────────────────────────


@router.get("/assignments", response_model=list[SpoolAssignmentResponse])
async def list_assignments(
    printer_id: int | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_VIEW_ASSIGNMENTS),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """List spool assignments, optionally filtered by printer."""
    from backend.app.services.printer_manager import printer_manager

    query = select(SpoolAssignment).options(
        selectinload(SpoolAssignment.spool).options(*spool_response_loads()),
        selectinload(SpoolAssignment.printer),
    )
    if printer_id is not None:
        query = query.where(SpoolAssignment.printer_id == printer_id)
    if (clause := printer_scope.where_strict(SpoolAssignment.printer_id)) is not None:
        query = query.where(clause)
    result = await db.execute(query)
    assignments = list(result.scalars().all())

    # Build (printer_id, ams_id) -> ams_serial map from live printer states.
    # Fetch all statuses in one call rather than one get_status() call per printer.
    serial_map: dict[tuple[int, int], str] = {}
    seen_printer_ids: set[int] = {a.printer_id for a in assignments}
    all_statuses = printer_manager.get_all_statuses()
    for pid in seen_printer_ids:
        state = all_statuses.get(pid)
        if state and state.raw_data:
            for ams_unit in state.raw_data.get("ams", []):
                sn = str(ams_unit.get("sn") or ams_unit.get("serial_number") or "")
                if sn:
                    try:
                        serial_map[(pid, int(ams_unit.get("id", 0)))] = sn
                    except (ValueError, TypeError):
                        continue

    # Fetch all relevant AMS labels keyed by serial number
    all_serials = set(serial_map.values())
    # Also include the synthetic position keys: a label saved before the unit
    # reported its serial (the AMS Lite before #3348) is still under one, and
    # is shown until it is saved again, as on the printer card.
    for a in assignments:
        all_serials.add(f"p{a.printer_id}a{a.ams_id}")

    label_by_serial: dict[str, str] = {}
    if all_serials:
        lbl_result = await db.execute(select(AmsLabel).where(AmsLabel.ams_serial_number.in_(all_serials)))
        for lbl in lbl_result.scalars().all():
            label_by_serial[lbl.ams_serial_number] = lbl.label

    # Build response objects, attaching ams_label where available
    responses: list[SpoolAssignmentResponse] = []
    for a in assignments:
        resp = SpoolAssignmentResponse.model_validate(a)
        sn = serial_map.get((a.printer_id, a.ams_id))
        if sn and sn in label_by_serial:
            resp.ams_label = label_by_serial[sn]
        else:
            resp.ams_label = label_by_serial.get(f"p{a.printer_id}a{a.ams_id}")
        responses.append(resp)

    return responses


@router.post("/assignments", response_model=SpoolAssignmentResponse)
async def assign_spool(
    data: SpoolAssignmentCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Assign a spool to an AMS slot and auto-configure via MQTT."""
    printer_scope.ensure(data.printer_id)

    # An API key (a SpoolBuddy client) has no signed-in user, so its owner's
    # cloud sign-in resolves a custom preset; without it the slot got Generic
    # PLA where the web UI got the preset's own filament (#3519).
    preset_user = current_user
    if preset_user is None and isinstance(actor, ApiKeyActor):
        preset_user = await load_preset_lookup_user(db, actor.id)

    outcome = await assign_local_spool(
        db,
        spool_id=data.spool_id,
        printer_id=data.printer_id,
        ams_id=data.ams_id,
        tray_id=data.tray_id,
        move=data.move,
        printer_scope=printer_scope,
        preset_user=preset_user,
        ws_manager=ws_manager,
        apply_mqtt=apply_spool_to_slot_via_mqtt,
    )
    response = SpoolAssignmentResponse.model_validate(outcome.assignment)
    response.configured = outcome.configured
    response.pending_config = outcome.pending_config
    response.printer_offline = outcome.printer_offline
    return response


@router.delete("/assignments/{printer_id}/{ams_id}/{tray_id}")
async def unassign_spool(
    printer_id: int,
    ams_id: int,
    tray_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Unassign a spool from an AMS slot."""
    async with get_ams_assignment_lock(printer_id):
        result = await db.execute(
            select(SpoolAssignment).where(
                SpoolAssignment.printer_id == printer_id,
                SpoolAssignment.ams_id == ams_id,
                SpoolAssignment.tray_id == tray_id,
            )
        )
        assignment = result.scalar_one_or_none()
        if not assignment:
            raise HTTPException(404, "Assignment not found")

        await db.delete(assignment)
        await db.commit()

    await ws_manager.broadcast(
        {
            "type": "spool_assignment_changed",
            "printer_id": printer_id,
            "ams_id": ams_id,
            "tray_id": tray_id,
        }
    )

    return {"status": "deleted"}


# ── Tag Linking ───────────────────────────────────────────────────────────────


class LinkTagRequest(BaseModel):
    tag_uid: str | None = None
    tray_uuid: str | None = None
    tag_type: str | None = None
    data_origin: str | None = "nfc_link"
    # Take the tag from the active spool that carries it instead of refusing
    # with 409 tag_already_linked (#3658). That spool keeps its usage; it only
    # loses the tag.
    move: bool = False
    source_spool_id: int | None = None
    # The AMS slot the tag was read in. When given, the spool is assigned
    # there the way an RFID match is, in the same transaction (#3658).
    printer_id: int | None = None
    ams_id: int | None = None
    tray_id: int | None = None


def _validate_tag_input(
    raw_value: str | None, normalized_value: str | None, field_name: str, exact_len: int | None = None
) -> None:
    if raw_value is None:
        return
    raw = str(raw_value).strip()
    if not raw:
        return
    if normalized_value is None:
        raise HTTPException(422, f"{field_name} must contain hexadecimal characters")
    if len(normalized_value) % 2 != 0:
        raise HTTPException(422, f"{field_name} must have an even number of hex characters")
    if exact_len is not None and len(normalized_value) != exact_len:
        raise HTTPException(422, f"{field_name} must be exactly {exact_len} hex characters")


def _clear_tag(spool: Spool) -> None:
    """Take a spool's tag away, the way Clear RFID Tag does."""
    spool.tag_uid = None
    spool.tray_uuid = None
    spool.tag_type = None
    spool.data_origin = None


# A shelf transfer has no printer lock. Serialize the short manual tag writes
# from Add, Link and Move, including competing requests in PostgreSQL workers.
_manual_tag_lock = asyncio.Lock()


@asynccontextmanager
async def _tag_write(db: AsyncSession, printer_id: int | None):
    async with AsyncExitStack() as locks:
        await locks.enter_async_context(_manual_tag_lock)
        if printer_id is not None:
            await locks.enter_async_context(get_ams_assignment_lock(printer_id))
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_advisory_xact_lock(3658, 1)"))
        yield


def _tag_pair(uid: str | None, uuid: str | None) -> tuple[str | None, str | None]:
    def usable(value: str | None) -> str | None:
        value = normalize_hex(value)
        return value if value.strip("0") else None

    return usable(uid), usable(uuid)


def _stored_tag(column):
    """Compare common UID/UUID spellings used by existing inventory imports."""
    return func.upper(func.replace(func.replace(func.replace(func.trim(column), ":", ""), "-", ""), " ", ""))


def _same_tag(first: tuple[str | None, str | None], second: tuple[str | None, str | None]) -> bool:
    # Opposite sides of a Bambu spool have different UIDs but one tray UUID.
    if first[1] and second[1]:
        return first[1] == second[1]
    return bool(first[0] and first[0] == second[0])


async def _read_tag_slot(
    db: AsyncSession,
    slot: tuple[int, int, int],
    expected: tuple[str | None, str | None] | None,
    expected_spool_id: int | None,
) -> dict:
    from backend.app.services.printer_manager import printer_manager
    from backend.app.services.spool_relocation import tray_from_state

    state = printer_manager.get_status(slot[0])
    if not state or not state.raw_data or getattr(state, "connected", True) is False:
        raise HTTPException(409 if expected else 404, "Printer not connected or no state available")
    tray = tray_from_state(state, slot[1], slot[2])
    if not tray or not tray.get("tray_type"):
        raise HTTPException(409 if expected else 400, "Slot is empty or unavailable")
    live = _tag_pair(tray.get("tag_uid"), tray.get("tray_uuid"))
    if expected and not _same_tag(expected, live):
        raise HTTPException(409, "The tag in this slot has changed")
    if not any(live):
        raise HTTPException(400, "Slot has no RFID tag")
    assigned = await db.scalar(
        select(SpoolAssignment.spool_id).where(
            SpoolAssignment.printer_id == slot[0], SpoolAssignment.ams_id == slot[1], SpoolAssignment.tray_id == slot[2]
        )
    )
    if assigned != expected_spool_id:
        raise HTTPException(409, "The spool assigned to this slot has changed")
    return tray


@router.patch("/spools/{spool_id}/link-tag", response_model=SpoolResponse)
async def link_tag_to_spool(
    spool_id: int,
    data: LinkTagRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Link an RFID tag_uid/tray_uuid to an existing spool.

    A tag another active spool already carries is refused with the shared
    ``tag_already_linked`` 409, which names that spool so a caller can offer
    to move the tag instead of only reporting that it is taken (#3110). With
    ``move`` the tag is taken from that spool instead (#3658).

    With ``printer_id``, ``ams_id`` and ``tray_id`` the spool is also assigned
    to that slot through ``auto_assign_spool``, as an RFID match is: the slot
    keeps the printer's RFID filament settings and the assignment is recorded
    in the swap history, which charges a print that is running to this spool
    from now on (#3658).
    """
    slot: tuple[int, int, int] | None = None
    if data.printer_id is not None and data.ams_id is not None and data.tray_id is not None:
        slot = (data.printer_id, data.ams_id, data.tray_id)
    has_slot = any(value is not None for value in (data.printer_id, data.ams_id, data.tray_id))
    if slot is not None:
        printer_scope.ensure(slot[0])

    async with _tag_write(db, slot[0] if slot else None):
        result = await db.execute(select(Spool).options(*spool_response_loads()).where(Spool.id == spool_id))
        spool = result.scalar_one_or_none()
        if not spool:
            raise HTTPException(404, "Spool not found")
        if spool.archived_at:
            raise HTTPException(400, "Cannot link tag to archived spool")

        if has_slot and slot is None:
            raise HTTPException(422, "printer_id, ams_id and tray_id go together")
        if data.move != (data.source_spool_id is not None) or data.source_spool_id == spool_id:
            raise HTTPException(422, "A move requires a different source spool")

        manual = bool(slot or data.move)
        normalized_tag_uid = (normalize_hex if manual else normalize_tag_uid)(data.tag_uid) or None
        normalized_tray_uuid = normalize_tray_uuid(data.tray_uuid) or None
        _validate_tag_input(data.tag_uid, normalized_tag_uid, "tag_uid")
        _validate_tag_input(data.tray_uuid, normalized_tray_uuid, "tray_uuid", exact_len=32)
        requested = _tag_pair(normalized_tag_uid, normalized_tray_uuid)
        uids: set[str] = set()
        moved_from: list[int] = []
        tray = None
        if manual:
            if not any(requested) or len(normalized_tag_uid or "") > 32:
                raise HTTPException(422, "A usable RFID tag is required")
            target_tag = _tag_pair(spool.tag_uid, spool.tray_uuid)
            normalized_tag_uid, normalized_tray_uuid = requested
            if data.source_spool_id is not None:
                source = await db.get(Spool, data.source_spool_id)
                if (
                    not source
                    or source.archived_at
                    or not _same_tag(requested, _tag_pair(source.tag_uid, source.tray_uuid))
                ):
                    raise HTTPException(409, "The source spool no longer holds this tag")
                if (
                    slot is None
                    and await db.scalar(
                        select(SpoolAssignment.id).where(SpoolAssignment.spool_id == source.id).limit(1)
                    )
                    is not None
                ):
                    raise HTTPException(409, "The source spool is assigned to a printer slot")
                source_uid, source_uuid = _tag_pair(source.tag_uid, source.tray_uuid)
                if source_uid:
                    uids.add(source_uid)
                normalized_tag_uid = normalized_tag_uid or source_uid
                normalized_tray_uuid = normalized_tray_uuid or source_uuid
                spool.tag_type = source.tag_type
                spool.data_origin = "rfid_linked" if source.data_origin == "rfid_auto" else source.data_origin
                # Old inventory imports can store a UID with separators. The
                # verified source must lose its tag even if the stored text
                # differs from the canonical identifiers used to find duplicates.
                _clear_tag(source)
                moved_from.append(source.id)
            if slot is not None:
                tray = await _read_tag_slot(db, slot, (normalized_tag_uid, normalized_tray_uuid), data.source_spool_id)
                live_uid, live_uuid = _tag_pair(tray.get("tag_uid"), tray.get("tray_uuid"))
                if live_uid:
                    uids.add(live_uid)
                normalized_tag_uid = normalized_tag_uid or live_uid
                normalized_tray_uuid = normalized_tray_uuid or live_uuid
            if any(target_tag):
                if not _same_tag((normalized_tag_uid, normalized_tray_uuid), target_tag):
                    raise HTTPException(409, "The selected spool already has another tag")
                normalized_tag_uid = normalized_tag_uid or target_tag[0]
                normalized_tray_uuid = normalized_tray_uuid or target_tag[1]

        tag_fields: tuple[tuple[TagField, Any, str | None], ...] = (
            ("tag_uid", Spool.tag_uid, normalized_tag_uid),
            ("tray_uuid", Spool.tray_uuid, normalized_tray_uuid),
        )
        for field, column, value in tag_fields:
            if not value:
                continue
            values = {value} | (uids if field == "tag_uid" else set())
            stored = _stored_tag(column) if manual else func.upper(column)
            conflict = await db.execute(
                select(Spool)
                .where(
                    stored.in_(values),
                    Spool.id != spool_id,
                    Spool.archived_at.is_(None),
                )
                .order_by(Spool.id)
            )
            holders = list(conflict.scalars().all())
            if holders and not data.move:
                raise tag_already_linked(field, holders[0].id)
            for holder in holders:
                _clear_tag(holder)
                moved_from.append(holder.id)
            # Auto-clear from archived spools (tag recycling)
            archived_with_tag = await db.execute(
                select(Spool).where(
                    stored.in_(values),
                    Spool.id != spool_id,
                    Spool.archived_at.is_not(None),
                )
            )
            for old_spool in archived_with_tag.scalars().all():
                setattr(old_spool, field, None)
        if moved_from:
            await db.flush()

        if manual or data.tag_uid is not None:
            spool.tag_uid = normalized_tag_uid
        if manual or data.tray_uuid is not None:
            spool.tray_uuid = normalized_tray_uuid
        if data.tag_type is not None and not data.move:
            spool.tag_type = data.tag_type
        if data.data_origin is not None and not data.move:
            spool.data_origin = data.data_origin

        if tray and not data.move:
            from backend.app.services.spool_tag_matcher import is_bambu_tag

            bambu = is_bambu_tag(tray.get("tag_uid", ""), tray.get("tray_uuid", ""), tray.get("tray_info_idx", ""))
            spool.tag_type = "bambulab" if bambu else "generic"
            spool.data_origin = "rfid_linked" if bambu else "nfc_link"

        if slot is not None:
            from backend.app.services.printer_manager import printer_manager
            from backend.app.services.spool_tag_matcher import auto_assign_spool

            await db.flush()
            tray_info_idx = (tray or {}).get("tray_info_idx") or ""
            await auto_assign_spool(*slot, spool, printer_manager, db, tray_info_idx=tray_info_idx, live_tray=tray)

        await db.commit()

        if slot is not None and tray:
            # The tag set its own profile; a spool with a preset of its own gets
            # that one, as on an RFID match (#3514).
            from backend.app.services.tag_preset import apply_internal_spool_preset

            await apply_internal_spool_preset(
                db,
                printer_id=slot[0],
                ams_id=slot[1],
                tray_id=slot[2],
                spool=spool,
                current_tray=tray,
                new_load=True,
                user=current_user if isinstance(current_user, User) else None,
            )

    if moved_from:
        logger.info("Moved RFID tag from spool(s) %s to spool %d", sorted(set(moved_from)), spool_id)
    if slot is not None:
        from backend.app.services.spool_relocation import INTERNAL, release_other_slots

        # The tag read in this slot is the spool's now, so it is proven to be
        # here and leaves any other slot, as on an RFID match (#3427).
        try:
            await release_other_slots(INTERNAL, spool_id, slot, printer_scope=printer_scope)
        except Exception as e:
            logger.warning("Releasing spool %s from its other slots failed: %s", spool_id, e, exc_info=True)
        await ws_manager.broadcast(
            {"type": "spool_assignment_changed", "printer_id": slot[0], "ams_id": slot[1], "tray_id": slot[2]}
        )

    if manual:
        await ws_manager.broadcast({"type": "inventory_changed"})

    result = await db.execute(
        select(Spool)
        .options(*spool_response_loads())
        .where(Spool.id == spool_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


# ── Usage History ─────────────────────────────────────────────────────────────


@router.get("/spools/{spool_id}/usage", response_model=list[SpoolUsageHistoryResponse])
async def get_spool_usage_history(
    spool_id: int,
    limit: int = 50,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Get usage history for a specific spool."""
    from backend.app.models.spool_usage_history import SpoolUsageHistory

    # Verify spool exists
    spool_result = await db.execute(select(Spool).where(Spool.id == spool_id))
    if not spool_result.scalar_one_or_none():
        raise HTTPException(404, "Spool not found")

    result = await db.execute(
        select(SpoolUsageHistory)
        .where(SpoolUsageHistory.spool_id == spool_id)
        .order_by(SpoolUsageHistory.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


@router.get("/stats/suppliers", response_model=list[SupplierStats])
async def get_supplier_stats(
    date_from: date | None = Query(None, description="Start date (inclusive), YYYY-MM-DD"),
    date_to: date | None = Query(None, description="End date (inclusive), YYYY-MM-DD"),
    tz: str | None = Query(
        None, max_length=64, description="IANA zone the dates are calendar days in; the server's when omitted"
    ),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Aggregate the inventory by purchase-source supplier (#2988).

    Groups by the supplier a spool was actually bought from (the
    ``is_purchase_source`` assignment), so "how much did we run through
    supplier X" reads directly. Stock comes from active spools; consumption
    and cost from the recorded usage history, archived spools included —
    their consumption happened. Sorted by consumption, heaviest first, then by name.

    ``date_from`` / ``date_to`` scope the usage half only, so the widget can
    honour the dashboard timeframe like every other one on that page. Stock is
    point-in-time by nature and is never windowed.
    """
    from backend.app.models.spool_usage_history import SpoolUsageHistory

    purchase_link = (SpoolSupplier.spool_id == Spool.id) & SpoolSupplier.is_purchase_source.is_(True)
    usage_window = []
    if date_from:
        usage_window.append(SpoolUsageHistory.created_at >= local_date_start(date_from, day_zone(tz)))
    if date_to:
        usage_window.append(SpoolUsageHistory.created_at <= local_date_end(date_to, day_zone(tz)))

    remaining = Spool.label_weight - Spool.weight_used
    inventory_rows = await db.execute(
        select(
            SpoolSupplier.supplier_id,
            func.count(Spool.id),
            # Clamp each spool before summing: an over-consumed spool counts as
            # empty, not as negative stock that eats into its neighbours.
            func.sum(case((remaining > 0, remaining), else_=0.0)),
        )
        .select_from(Spool)
        .join(SpoolSupplier, purchase_link)
        .where(Spool.archived_at.is_(None))
        .group_by(SpoolSupplier.supplier_id)
    )

    usage_rows = await db.execute(
        select(
            SpoolSupplier.supplier_id,
            func.sum(SpoolUsageHistory.weight_used),
            func.sum(SpoolUsageHistory.cost),
        )
        .select_from(SpoolUsageHistory)
        .join(Spool, SpoolUsageHistory.spool_id == Spool.id)
        .join(SpoolSupplier, purchase_link)
        .where(*usage_window)
        .group_by(SpoolSupplier.supplier_id)
    )

    names = dict((await db.execute(select(Supplier.id, Supplier.name))).all())

    stats: dict[int, SupplierStats] = {}
    for supplier_id, count, remaining_g in inventory_rows.all():
        stats[supplier_id] = SupplierStats(
            supplier_id=supplier_id,
            supplier_name=names.get(supplier_id, f"#{supplier_id}"),
            spool_count=count,
            remaining_g=float(remaining_g or 0),
            consumed_g=0.0,
            cost=0.0,
        )
    for supplier_id, consumed, cost in usage_rows.all():
        entry = stats.get(supplier_id)
        if entry is None:
            entry = SupplierStats(
                supplier_id=supplier_id,
                supplier_name=names.get(supplier_id, f"#{supplier_id}"),
                spool_count=0,
                remaining_g=0.0,
                consumed_g=0.0,
                cost=0.0,
            )
            stats[supplier_id] = entry
        entry.consumed_g = float(consumed or 0)
        entry.cost = float(cost or 0)

    # Name breaks ties: a narrow date range leaves most rows at 0 g consumed,
    # and those would otherwise come back in GROUP BY order.
    return sorted(stats.values(), key=lambda s: (-s.consumed_g, supplier_name_key(s.supplier_name)))


@router.get("/stats/material-numbers", response_model=list[MaterialNumberStats])
async def get_material_number_stats(
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    tz: str | None = Query(
        None, max_length=64, description="IANA zone the dates are calendar days in; the server's when omitted"
    ),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Aggregate the inventory by material number (#2870).

    The material number is the internal purchasing identifier shared by all
    spools of a product, so this is the grouping the business actually costs
    by — unlike brand+material+colour. Two queries: active-spool counts and
    remaining weight from the spool table, consumption and cost from the
    recorded usage history (archived spools included — their consumption
    happened).

    ``date_from``/``date_to`` narrow the usage half only, so the widget can
    follow the dashboard timeframe the rest of the stats page uses. Stock is
    point-in-time by nature and stays unfiltered — "how much do I hold" has
    no date range. Sorted by consumption, heaviest first, then by number so
    a range where nothing was consumed still lists in a stable order.
    """
    from backend.app.models.spool_usage_history import SpoolUsageHistory

    # material_number is normalised to NULL-or-non-empty by the schema
    # validator, so NULL is the only "unset" state to exclude here.
    has_number = Spool.material_number.is_not(None)

    from sqlalchemy import ColumnElement

    usage_filters: list[ColumnElement[bool]] = [has_number]
    if date_from:
        usage_filters.append(SpoolUsageHistory.created_at >= local_date_start(date_from, day_zone(tz)))
    if date_to:
        usage_filters.append(SpoolUsageHistory.created_at <= local_date_end(date_to, day_zone(tz)))

    # Clamped PER SPOOL, like every other remaining-weight computation in the
    # codebase: a spool whose weight_used overshot its label_weight holds 0 g,
    # it does not subtract from the other spools sharing the number.
    per_spool_remaining = func.coalesce(Spool.label_weight, 0) - func.coalesce(Spool.weight_used, 0)
    inventory_rows = await db.execute(
        select(
            Spool.material_number,
            func.count(Spool.id),
            func.sum(case((per_spool_remaining > 0, per_spool_remaining), else_=0.0)),
        )
        .where(has_number, Spool.archived_at.is_(None))
        .group_by(Spool.material_number)
    )

    usage_rows = await db.execute(
        select(
            Spool.material_number,
            func.sum(SpoolUsageHistory.weight_used),
            func.sum(SpoolUsageHistory.cost),
        )
        .join(Spool, SpoolUsageHistory.spool_id == Spool.id)
        .where(*usage_filters)
        .group_by(Spool.material_number)
    )

    stats: dict[str, MaterialNumberStats] = {}
    for number, count, remaining in inventory_rows.all():
        stats[number] = MaterialNumberStats(
            material_number=number,
            spool_count=count,
            remaining_g=float(remaining or 0),
            consumed_g=0.0,
            cost=0.0,
        )
    for number, consumed, cost in usage_rows.all():
        entry = stats.get(number)
        if entry is None:
            entry = MaterialNumberStats(
                material_number=number, spool_count=0, remaining_g=0.0, consumed_g=0.0, cost=0.0
            )
            stats[number] = entry
        entry.consumed_g = float(consumed or 0)
        entry.cost = float(cost or 0)

    return sorted(stats.values(), key=lambda s: (-s.consumed_g, s.material_number))


@router.get("/usage", response_model=list[SpoolUsageHistoryResponse])
async def get_all_usage_history(
    limit: int = 100,
    printer_id: int | None = None,
    spoolman: bool = False,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Get global usage history, optionally filtered by printer.

    One inventory's at a time: ``spoolman`` for the Spoolman spools'
    (#3407), otherwise the built-in ones'. Each keys its spools by its own ids.
    """
    from backend.app.models.spool_usage_history import SpoolUsageHistory

    query = (
        select(SpoolUsageHistory)
        .where(
            SpoolUsageHistory.spoolman_spool_id.is_not(None)
            if spoolman
            else SpoolUsageHistory.spoolman_spool_id.is_(None)
        )
        .order_by(SpoolUsageHistory.created_at.desc())
        .limit(limit)
    )
    if printer_id is not None:
        query = query.where(SpoolUsageHistory.printer_id == printer_id)
    if (clause := printer_scope.where(SpoolUsageHistory.printer_id)) is not None:
        query = query.where(clause)
    result = await db.execute(query)
    return list(result.scalars().all())


@router.delete("/spools/{spool_id}/usage")
async def clear_spool_usage_history(
    spool_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Clear usage history for a spool."""
    from backend.app.models.spool_usage_history import SpoolUsageHistory

    result = await db.execute(select(SpoolUsageHistory).where(SpoolUsageHistory.spool_id == spool_id))
    for row in result.scalars().all():
        await db.delete(row)
    await db.commit()
    return {"status": "cleared"}


# ── AMS Weight Sync ──────────────────────────────────────────────────────────


@router.post("/sync-ams-weights")
async def sync_weights_from_ams(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Force-sync spool weight_used from live AMS remain% data.

    Overwrites the database weight_used for every assigned spool using the
    current AMS remain% from connected printers.  This is a manual recovery
    tool — it bypasses the normal "only increase" guard, and the weight lock
    a hand-set or weighed figure carries, which it releases. A spool whose
    weight already reads as that remain% keeps it.

    A printer that is printing is left alone: its print's usage is charged
    when it completes, on top of whatever weight the spool has by then.
    """
    from backend.app.services.printer_manager import PrinterManager, printer_manager
    from backend.app.services.usage_tracker import printer_is_charging

    result = await db.execute(select(SpoolAssignment).options(selectinload(SpoolAssignment.spool)))
    # Only slots on printers the caller may see (#1727)
    assignments = [a for a in result.scalars().all() if printer_scope.allows(a.printer_id)]
    logger.info("AMS weight sync: found %d assignments", len(assignments))

    synced = 0
    skipped = 0
    printing = 0

    for assignment in assignments:
        spool = assignment.spool
        if not spool:
            logger.debug("AMS weight sync: assignment %d has no spool", assignment.id)
            skipped += 1
            continue

        state = printer_manager.get_status(assignment.printer_id)
        # A disconnected printer keeps its last report, which is not a reading.
        if not state or not state.raw_data or getattr(state, "connected", True) is False:
            logger.info(
                "AMS weight sync: printer %d not connected, skipping spool %d",
                assignment.printer_id,
                spool.id,
            )
            skipped += 1
            continue

        # Until completion has charged the print the printer counts as printing,
        # also after it has reported the print finished.
        printer_state = str(getattr(state, "state", "") or "").upper()
        if printer_state in PrinterManager.ACTIVE_PRINT_STATES or printer_is_charging(assignment.printer_id):
            logger.info("AMS weight sync: printer %d is printing, skipping spool %d", assignment.printer_id, spool.id)
            skipped += 1
            printing += 1
            continue

        ams_raw = state.raw_data.get("ams", [])
        if isinstance(ams_raw, dict):
            ams_raw = ams_raw.get("ams", [])
        tray = _find_tray_in_ams_data(ams_raw, assignment.ams_id, assignment.tray_id)
        if not tray:
            logger.info(
                "AMS weight sync: no tray data for spool %d (printer %d AMS%d-T%d)",
                spool.id,
                assignment.printer_id,
                assignment.ams_id,
                assignment.tray_id,
            )
            skipped += 1
            continue

        remain_raw = tray.get("remain")
        if remain_raw is None:
            logger.debug("AMS weight sync: no remain value for spool %d", spool.id)
            skipped += 1
            continue

        try:
            remain_val = int(remain_raw)
        except (TypeError, ValueError):
            skipped += 1
            continue

        if remain_val < 0 or remain_val > 100:
            logger.debug("AMS weight sync: invalid remain=%s for spool %d", remain_raw, spool.id)
            skipped += 1
            continue

        lw = spool.label_weight or 1000
        old_used = spool.weight_used or 0
        # The printer's percentage is rounded down: a figure that already
        # comes to it is the precise one (slot_filament_weight.reads_as).
        if reads_as(lw, lw - old_used, remain_val, rfid=is_rfid_tray(tray)):
            logger.info(
                "AMS weight sync: spool %d keeps weight_used %s, which already reads as remain=%d%%",
                spool.id,
                old_used,
                remain_val,
            )
            # The figure agrees with the AMS; the override still applies.
            spool.weight_locked = False
            skipped += 1
            continue
        new_used = round(lw * (100 - remain_val) / 100.0, 1)

        if round(old_used, 1) != new_used:
            logger.info(
                "AMS weight sync: spool %d weight_used %s -> %s (remain=%d%%)",
                spool.id,
                old_used,
                new_used,
                remain_val,
            )
            spool.weight_used = new_used
            spool.weight_locked = False
            synced += 1
        else:
            if spool.weight_locked:
                # The figure already agrees with the AMS; the override still applies.
                spool.weight_locked = False
            skipped += 1

    await db.commit()
    if synced:
        await ws_manager.broadcast({"type": "inventory_changed"})
    return {"synced": synced, "skipped": skipped, "printing": printing}


# ── Helpers ──────────────────────────────────────────────────────────────────


def _find_tray_in_ams_data(ams_data: list, ams_id: int, tray_id: int) -> dict | None:
    """Find a specific tray in the AMS data structure."""
    if not ams_data:
        return None
    for ams_unit in ams_data:
        if int(ams_unit.get("id", -1)) != ams_id:
            continue
        for tray in ams_unit.get("tray", []):
            if int(tray.get("id", -1)) == tray_id:
                return tray
    return None


# ── Filament SKU Settings (reorder forecasting) ───────────────────────────────


class FilamentSkuSettingsResponse(BaseModel):
    id: int
    material: str
    subtype: str | None
    brand: str | None
    color_name: str | None
    lead_time_days: int
    safety_margin_value: int
    safety_margin_unit: str
    alerts_snoozed: bool = False

    class Config:
        from_attributes = True


class FilamentSkuSettingsUpsert(BaseModel):
    material: str
    subtype: str | None = None
    brand: str | None = None
    color_name: str | None = None
    lead_time_days: int = 0
    safety_margin_value: int = 14
    safety_margin_unit: str = "days"
    alerts_snoozed: bool = False


@router.get("/sku-settings", response_model=list[FilamentSkuSettingsResponse])
async def list_sku_settings(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(Permission.INVENTORY_READ, Permission.INVENTORY_FORECAST_READ),
):
    """List all filament SKU reorder settings."""
    from backend.app.models.filament_sku_settings import FilamentSkuSettings

    result = await db.execute(
        select(FilamentSkuSettings).order_by(FilamentSkuSettings.material, FilamentSkuSettings.brand)
    )
    return list(result.scalars().all())


@router.post("/sku-settings", response_model=FilamentSkuSettingsResponse)
async def upsert_sku_settings(
    data: FilamentSkuSettingsUpsert,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(
        Permission.INVENTORY_FORECAST_WRITE, Permission.INVENTORY_UPDATE
    ),
):
    """Create or update reorder settings for a filament SKU (material/subtype/brand)."""
    from backend.app.models.filament_sku_settings import FilamentSkuSettings

    result = await db.execute(
        select(FilamentSkuSettings).where(
            FilamentSkuSettings.material == data.material,
            FilamentSkuSettings.subtype == data.subtype,
            FilamentSkuSettings.brand == data.brand,
            FilamentSkuSettings.color_name == data.color_name,
        )
    )
    row = result.scalar_one_or_none()
    if row:
        row.lead_time_days = data.lead_time_days
        row.safety_margin_value = data.safety_margin_value
        row.safety_margin_unit = data.safety_margin_unit
        row.alerts_snoozed = data.alerts_snoozed
    else:
        row = FilamentSkuSettings(
            material=data.material,
            subtype=data.subtype,
            brand=data.brand,
            color_name=data.color_name,
            lead_time_days=data.lead_time_days,
            safety_margin_value=data.safety_margin_value,
            safety_margin_unit=data.safety_margin_unit,
            alerts_snoozed=data.alerts_snoozed,
        )
        db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


# ── Shopping List ─────────────────────────────────────────────────────────────


class ShoppingListItemResponse(BaseModel):
    id: int
    material: str
    subtype: str | None
    brand: str | None
    color_name: str | None
    quantity_spools: int
    note: str | None
    status: str
    purchased_at: str | None
    added_at: str

    class Config:
        from_attributes = True


class ShoppingListItemCreate(BaseModel):
    material: str
    subtype: str | None = None
    brand: str | None = None
    color_name: str | None = None
    quantity_spools: int = 1
    note: str | None = None


class ShoppingListItemStatusUpdate(BaseModel):
    status: str  # pending | purchased | received


@router.get("/shopping-list", response_model=list[ShoppingListItemResponse])
async def get_shopping_list(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(Permission.INVENTORY_READ, Permission.INVENTORY_FORECAST_READ),
):
    """Get the filament shopping list."""
    from backend.app.models.shopping_list import ShoppingListItem

    result = await db.execute(select(ShoppingListItem).order_by(ShoppingListItem.added_at.desc()))
    items = result.scalars().all()
    return [
        ShoppingListItemResponse(
            id=i.id,
            material=i.material,
            subtype=i.subtype,
            brand=i.brand,
            color_name=i.color_name,
            quantity_spools=i.quantity_spools,
            note=i.note,
            status=i.status or "pending",
            purchased_at=i.purchased_at.isoformat() if i.purchased_at else None,
            added_at=i.added_at.isoformat() if i.added_at else "",
        )
        for i in items
    ]


@router.post("/shopping-list", response_model=ShoppingListItemResponse)
async def add_to_shopping_list(
    data: ShoppingListItemCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(
        Permission.INVENTORY_FORECAST_WRITE, Permission.INVENTORY_UPDATE
    ),
):
    """Add a filament SKU to the shopping list."""
    from backend.app.models.shopping_list import ShoppingListItem

    item = ShoppingListItem(
        material=data.material,
        subtype=data.subtype,
        brand=data.brand,
        color_name=data.color_name,
        quantity_spools=data.quantity_spools,
        note=data.note,
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return ShoppingListItemResponse(
        id=item.id,
        material=item.material,
        subtype=item.subtype,
        brand=item.brand,
        color_name=item.color_name,
        quantity_spools=item.quantity_spools,
        note=item.note,
        status=item.status or "pending",
        purchased_at=item.purchased_at.isoformat() if item.purchased_at else None,
        added_at=item.added_at.isoformat() if item.added_at else "",
    )


@router.patch("/shopping-list/{item_id}/status", response_model=ShoppingListItemResponse)
async def update_shopping_list_status(
    item_id: int,
    data: ShoppingListItemStatusUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(
        Permission.INVENTORY_FORECAST_WRITE, Permission.INVENTORY_UPDATE
    ),
):
    """Update the purchase status of a shopping list item."""

    from backend.app.models.shopping_list import ShoppingListItem

    if data.status not in ("pending", "purchased", "received"):
        raise HTTPException(400, "Invalid status")

    result = await db.execute(select(ShoppingListItem).where(ShoppingListItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(404, "Item not found")

    item.status = data.status
    if data.status in ("purchased", "received") and item.purchased_at is None:
        item.purchased_at = datetime.now(timezone.utc)
    elif data.status == "pending":
        item.purchased_at = None

    await db.commit()
    await db.refresh(item)
    return ShoppingListItemResponse(
        id=item.id,
        material=item.material,
        subtype=item.subtype,
        brand=item.brand,
        color_name=item.color_name,
        quantity_spools=item.quantity_spools,
        note=item.note,
        status=item.status or "pending",
        purchased_at=item.purchased_at.isoformat() if item.purchased_at else None,
        added_at=item.added_at.isoformat() if item.added_at else "",
    )


@router.delete("/shopping-list/{item_id}")
async def remove_from_shopping_list(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(
        Permission.INVENTORY_FORECAST_WRITE, Permission.INVENTORY_UPDATE
    ),
):
    """Remove a single item from the shopping list."""
    from backend.app.models.shopping_list import ShoppingListItem

    result = await db.execute(select(ShoppingListItem).where(ShoppingListItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(404, "Item not found")
    await db.delete(item)
    await db.commit()
    return {"status": "deleted"}


@router.delete("/shopping-list")
async def clear_shopping_list(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequireAnyPermissionIfAuthEnabled(
        Permission.INVENTORY_FORECAST_WRITE, Permission.INVENTORY_UPDATE
    ),
):
    """Clear all items from the shopping list."""
    from backend.app.models.shopping_list import ShoppingListItem

    result = await db.execute(delete(ShoppingListItem).returning(ShoppingListItem.id))
    deleted = len(result.fetchall())
    await db.commit()
    return {"deleted": deleted}


class CreateSpoolFromSlotRequest(BaseModel):
    printer_id: int
    ams_id: int
    tray_id: int
    tag_uid: str | None = None
    tray_uuid: str | None = None


@router.post("/spools/from-slot", response_model=SpoolResponse)
async def create_spool_from_slot(
    req: CreateSpoolFromSlotRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Explicit user action: create an inventory spool from an AMS slot's current tray data.

    Used by the "+ Add to inventory" affordance when auto_add_unknown_rfid is disabled —
    the user looked at the slot and chose to register it. Also assigns the new spool
    to the slot in the same call.
    """
    from backend.app.services.printer_manager import printer_manager
    from backend.app.services.spool_tag_matcher import auto_assign_spool, create_spool_from_tray

    printer_scope.ensure(req.printer_id)
    slot = (req.printer_id, req.ams_id, req.tray_id)
    expected = _tag_pair(req.tag_uid, req.tray_uuid) if req.tag_uid is not None or req.tray_uuid is not None else None
    async with _tag_write(db, req.printer_id):
        tray = await _read_tag_slot(db, slot, expected, None)
        uid, uuid = _tag_pair(tray.get("tag_uid"), tray.get("tray_uuid"))
        fields: tuple[tuple[TagField, Any, str | None], ...] = (
            ("tag_uid", Spool.tag_uid, uid),
            ("tray_uuid", Spool.tray_uuid, uuid),
        )
        for field, column, value in fields:
            if value:
                holder = await db.scalar(
                    select(Spool.id)
                    .where(_stored_tag(column) == value, Spool.archived_at.is_(None))
                    .order_by(Spool.id)
                    .limit(1)
                )
                if holder is not None:
                    raise tag_already_linked(field, holder)
        spool = await create_spool_from_tray(db, tray)
        await auto_assign_spool(
            req.printer_id,
            req.ams_id,
            req.tray_id,
            spool,
            printer_manager,
            db,
            tray_info_idx=tray.get("tray_info_idx", ""),
            live_tray=tray,
        )
        await db.commit()
    await ws_manager.broadcast({"type": "inventory_changed"})
    await ws_manager.broadcast(
        {
            "type": "spool_auto_assigned",
            "printer_id": req.printer_id,
            "ams_id": req.ams_id,
            "tray_id": req.tray_id,
            "spool_id": spool.id,
        }
    )
    # populate_existing because `spool` is the same identity-mapped instance
    # create_spool_from_tray built: it pre-initialises `supplier_links` to []
    # so the flush can't lazy-load it, and SQLAlchemy will not overwrite an
    # already-loaded collection on a plain re-select — the inherited
    # assignments (#2988) would be in the table but missing from the response.
    result = await db.execute(
        select(Spool)
        .options(*spool_response_loads())
        .where(Spool.id == spool.id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()
