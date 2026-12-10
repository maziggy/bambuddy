"""Keep stored Bambu Cloud preset references pointing at an edited preset (#3930).

Bambu Cloud has no update call: an edit deletes the preset and creates it again,
and the copy has a new ``setting_id``. Everything Bambuddy stored under the old
id would then name a preset that no longer exists: a slicing pipeline's printer,
process and filament presets, the AMS slot preset mappings, a spool's slicer
preset (also in Spoolman), and the filament profile defaults. This moves those
references to the new id.

Where a reference says its source (pipelines, slot mappings), only Bambu Cloud
ones move: a local preset with the same id string is another preset. The spool
and profile-default columns hold a bare id; a Bambu Cloud setting id is unique,
so an exact match is that preset.
"""

from __future__ import annotations

import json
import logging
from typing import cast

from sqlalchemy import CursorResult, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.filament_profile_default import FilamentProfileDefault, FilamentProfileDefaultPreset
from backend.app.models.settings import Settings
from backend.app.models.slicer_pipeline import SlicerPipeline
from backend.app.models.slot_preset import SlotPresetMapping
from backend.app.models.spool import Spool
from backend.app.models.spool_filament_preset import SpoolFilamentPreset, SpoolmanFilamentPreset

logger = logging.getLogger(__name__)

CLOUD_SOURCE = "cloud"


def _retarget_filaments(filament_presets_json: str | None, old_id: str, new_id: str) -> str | None:
    """The pipeline's filament list with ``old_id`` moved to ``new_id``, or None when nothing changed."""
    try:
        refs = json.loads(filament_presets_json or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(refs, list):
        return None
    changed = False
    for ref in refs:
        if isinstance(ref, dict) and ref.get("source") == CLOUD_SOURCE and ref.get("id") == old_id:
            ref["id"] = new_id
            changed = True
    return json.dumps(refs) if changed else None


async def retarget_cloud_preset(
    db: AsyncSession, old_id: str, new_id: str, new_name: str | None = None
) -> tuple[int, int, int]:
    """Move every stored reference to Bambu Cloud preset ``old_id`` to ``new_id`` and commit.

    ``new_name``, when given, also becomes the name a slot mapping, spool or
    profile default shows. Returns how many pipelines, slot mappings and
    spool/default presets changed. Spoolman spools: ``retarget_spoolman_spools``.
    """
    if not old_id or not new_id or old_id == new_id:
        return 0, 0, 0

    pipelines = (
        (
            await db.execute(
                select(SlicerPipeline).where(
                    or_(
                        SlicerPipeline.printer_preset_id == old_id,
                        SlicerPipeline.process_preset_id == old_id,
                        SlicerPipeline.filament_presets_json.contains(old_id, autoescape=True),
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    changed_pipelines = 0
    for pipeline in pipelines:
        changed = False
        if pipeline.printer_preset_source == CLOUD_SOURCE and pipeline.printer_preset_id == old_id:
            pipeline.printer_preset_id = new_id
            changed = True
        if pipeline.process_preset_source == CLOUD_SOURCE and pipeline.process_preset_id == old_id:
            pipeline.process_preset_id = new_id
            changed = True
        filaments = _retarget_filaments(pipeline.filament_presets_json, old_id, new_id)
        if filaments is not None:
            pipeline.filament_presets_json = filaments
            changed = True
        changed_pipelines += changed

    values: dict[str, str] = {"preset_id": new_id}
    if new_name:
        values["preset_name"] = _fit(new_name, SlotPresetMapping.preset_name)
    changed_slots = await _update(
        db,
        update(SlotPresetMapping)
        .where(SlotPresetMapping.preset_source == CLOUD_SOURCE, SlotPresetMapping.preset_id == old_id)
        .values(**values),
    )

    # The spool and profile-default tables, each with its preset's name beside it.
    changed_spools = 0
    for model in (
        Spool,
        SpoolFilamentPreset,
        SpoolmanFilamentPreset,
        FilamentProfileDefault,
        FilamentProfileDefaultPreset,
    ):
        spool_values: dict[str, str] = {"slicer_filament": new_id}
        if new_name:
            spool_values["slicer_filament_name"] = _fit(new_name, model.slicer_filament_name)
        changed_spools += await _update(db, update(model).where(model.slicer_filament == old_id).values(**spool_values))

    await db.commit()
    if changed_pipelines or changed_slots or changed_spools:
        logger.info(
            "Cloud preset %s is now %s: moved %d pipeline(s), %d AMS slot mapping(s) and %d spool/default preset(s)",
            old_id,
            new_id,
            changed_pipelines,
            changed_slots,
            changed_spools,
        )
    return changed_pipelines, changed_slots, changed_spools


def _fit(name: str, column) -> str:
    """``name`` cut to the column's width: Postgres refuses a longer one, and the edit allows any."""
    length = getattr(column.type, "length", None)
    return name[:length] if length else name


async def _update(db: AsyncSession, statement) -> int:
    """Run one UPDATE; the number of rows it changed."""
    result = cast(CursorResult, await db.execute(statement.execution_options(synchronize_session=False)))
    return result.rowcount or 0


async def retarget_spoolman_spools(db: AsyncSession, old_id: str, new_id: str, new_name: str | None = None) -> int:
    """Move Spoolman spools whose slicer preset is ``old_id`` to ``new_id``; how many changed.

    Spoolman keeps a spool's preset in its extra fields, so this writes to the
    Spoolman server. Nothing when the Spoolman integration is off.
    """
    if not old_id or not new_id or old_id == new_id:
        return 0
    enabled = await db.scalar(select(Settings.value).where(Settings.key == "spoolman_enabled"))
    if (enabled or "").lower() != "true":
        return 0

    from backend.app.api.routes._spoolman_helpers import _extract_extra_str
    from backend.app.api.routes.spoolman_inventory import _get_client

    client = await _get_client(db)
    changed = 0
    for spool in await client.get_all_spools(allow_archived=True):
        extra = spool.get("extra") or {}
        if _extract_extra_str(extra, "bambu_slicer_filament") != old_id:
            continue
        fields = {"bambu_slicer_filament": json.dumps(new_id)}
        if new_name:
            await client.ensure_extra_field("bambu_slicer_filament_name")
            fields["bambu_slicer_filament_name"] = json.dumps(new_name)
        await client.merge_spool_extra(spool["id"], fields)
        changed += 1
    if changed:
        logger.info("Cloud preset %s is now %s: moved %d Spoolman spool(s)", old_id, new_id, changed)
    return changed
