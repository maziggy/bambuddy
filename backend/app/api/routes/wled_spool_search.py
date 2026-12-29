"""API for highlighting filament-search matches on WLED strips at storage locations."""

from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes.settings import get_setting, set_setting
from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.location import Location
from backend.app.models.spool import Spool
from backend.app.models.user import User
from backend.app.schemas.wled_spool_search import (
    LocationWLEDConfig,
    WLEDSpoolConnectionInfo,
    WLEDSpoolHighlightRequest,
    WLEDSpoolHighlightResponse,
    WLEDSpoolSearchConfig,
    WLEDSpoolTestConnectionRequest,
)
from backend.app.services.wled import WLEDResponseError
from backend.app.services.wled_spool_search import (
    SpoolRef,
    WLEDLocation,
    wled_spool_search_manager,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inventory/wled-search", tags=["inventory"])

SETTINGS_KEY = "wled_spool_search_config"


async def load_wled_spool_search_config(db: AsyncSession) -> WLEDSpoolSearchConfig:
    """Read the stored configuration; fall back to defaults when absent/invalid."""
    raw = await get_setting(db, SETTINGS_KEY)
    if not raw:
        return WLEDSpoolSearchConfig()
    try:
        return WLEDSpoolSearchConfig.model_validate_json(raw)
    except ValidationError:
        logger.warning("Ignoring invalid stored WLED spool search configuration")
        return WLEDSpoolSearchConfig()


def location_wled_settings(location: Location) -> WLEDLocation | None:
    """Return the location's usable WLED settings, or None when unset/invalid."""
    raw = location.wled_config
    if not raw:
        return None
    try:
        config = LocationWLEDConfig.model_validate(raw)
    except ValidationError:
        logger.warning("Ignoring invalid WLED configuration on location %s", location.id)
        return None
    return WLEDLocation(
        id=location.id,
        name=location.name,
        url=config.url,
        segment=config.segment,
        first_led=config.first_led,
        led_count=config.led_count,
    )


@router.get("/config", response_model=WLEDSpoolSearchConfig)
async def get_wled_spool_search_config(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Return the WLED spool-search configuration."""
    return await load_wled_spool_search_config(db)


@router.put("/config", response_model=WLEDSpoolSearchConfig)
async def update_wled_spool_search_config(
    config: WLEDSpoolSearchConfig,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Save the WLED spool-search configuration and apply it immediately."""
    await set_setting(db, SETTINGS_KEY, config.model_dump_json())
    await db.commit()
    return wled_spool_search_manager.configure(config)


@router.post("/highlight", response_model=WLEDSpoolHighlightResponse)
async def highlight_wled_spools(
    request: WLEDSpoolHighlightRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Highlight the spools matching the Filament search (empty list clears)."""
    spools: list[SpoolRef] = []
    if request.spools is not None:
        # Inventory page payload: works for built-in and Spoolman spools alike.
        seen: set[int] = set()
        for item in request.spools:
            if item.id <= 0 or item.id in seen:
                continue
            seen.add(item.id)
            spools.append(SpoolRef(id=item.id, location_id=item.location_id, rgba=item.rgba))
        ids = list(seen)
    else:
        ids = list(dict.fromkeys(int(spool_id) for spool_id in request.spool_ids if int(spool_id) > 0))
        if ids and wled_spool_search_manager.config.enabled:
            result = await db.execute(
                select(Spool.id, Spool.location_id, Spool.rgba).where(
                    Spool.id.in_(ids),
                    Spool.archived_at.is_(None),
                )
            )
            spools = [
                SpoolRef(id=spool_id, location_id=location_id, rgba=rgba)
                for spool_id, location_id, rgba in result.all()
            ]

    locations: list[WLEDLocation] = []
    if spools and ids and wled_spool_search_manager.config.enabled:
        location_ids = {spool.location_id for spool in spools if spool.location_id is not None}
        if location_ids:
            result = await db.execute(select(Location).where(Location.id.in_(location_ids)))
            for location in result.scalars().all():
                wled = location_wled_settings(location)
                if wled is not None:
                    locations.append(wled)
    return wled_spool_search_manager.set_search(ids, spools, locations)


@router.post("/clear", response_model=WLEDSpoolHighlightResponse)
async def clear_wled_spool_highlight(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
):
    """Clear the active highlight and unfreeze all highlighted segments."""
    return wled_spool_search_manager.clear()


@router.post("/test-connection", response_model=WLEDSpoolConnectionInfo)
async def test_wled_spool_connection(
    request: WLEDSpoolTestConnectionRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Check WLED connectivity and return identity plus LED/segment limits."""
    try:
        return await wled_spool_search_manager.get_info(request.url)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"WLED returned HTTP {exc.response.status_code}") from exc
    except (httpx.HTTPError, WLEDResponseError) as exc:
        raise HTTPException(502, "Could not connect to WLED") from exc
