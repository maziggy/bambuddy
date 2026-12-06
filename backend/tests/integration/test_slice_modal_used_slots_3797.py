"""The slice modal offers the slots the slice job keeps (#3797).

For an unsliced project the modal asked a preview slice, on the file's own
settings, which slots the plate prints with, and disabled the rest. The slice
job decides from the file instead (``plate_used_slots``) and copies its lowest
used slot over every other one. A MakerWorld X1C project with its only object
on extruder 4 previewed as slot 1: the modal disabled slot 4, the job anchored
on it, and the user's PLA for slot 1 gave way to the ABS baked into slot 4.

Enabling both slots would not have been enough: slot 4 is auto-picked by its
declared type (ABS), and the job would still overwrite the pick for slot 1.
"""

from __future__ import annotations

import io
import json
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.models.library import LibraryFile

pytestmark = pytest.mark.integration

MODEL_SETTINGS = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value="UFO"/>
    <metadata key="extruder" value="4"/>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <model_instance>
      <metadata key="object_id" value="2"/>
      <metadata key="instance_id" value="0"/>
    </model_instance>
  </plate>
</config>"""

# What the preview slice answered for the reporter's file.
PREVIEW_SLOT_1 = [{"slot_id": 1, "type": "PLA", "color": "#5F6367", "used_grams": 71.8}]


def _unsliced_object_on_extruder_4(model_settings: str | None = MODEL_SETTINGS) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps(
                {
                    "filament_type": ["PLA", "PLA", "PC", "ABS", "PLA"],
                    "filament_colour": ["#5F6367", "#FFFFFF", "#000000", "#898989", "#FFFFFF"],
                }
            ),
        )
        if model_settings is not None:
            zf.writestr("Metadata/model_settings.config", model_settings)
    return buf.getvalue()


def _enabled(filaments: list[dict]) -> list[int]:
    return [f["slot_id"] for f in filaments if f["used_in_plate"]]


async def _library_file(db_session, tmp_path, content: bytes) -> int:
    src = tmp_path / "library" / "files" / "ufo.3mf"
    src.parent.mkdir(parents=True)
    src.write_bytes(content)
    lib = LibraryFile(
        filename="ufo.3mf", file_path=str(src.relative_to(tmp_path)), file_type="3mf", file_size=src.stat().st_size
    )
    db_session.add(lib)
    await db_session.commit()
    await db_session.refresh(lib)
    return lib.id


async def _library_requirements(async_client: AsyncClient, tmp_path, file_id: int, preview: AsyncMock) -> list[dict]:
    from backend.app.core.config import settings

    with (
        patch.object(settings, "base_dir", tmp_path),
        patch("backend.app.api.routes.library._try_preview_slice_filaments", preview),
    ):
        r = await async_client.get(f"/api/v1/library/files/{file_id}/filament-requirements?plate_id=1&full_slots=true")
    assert r.status_code == 200, r.text
    return r.json()["filaments"]


async def test_library_modal_offers_the_slot_the_job_keeps(async_client: AsyncClient, db_session, tmp_path):
    file_id = await _library_file(db_session, tmp_path, _unsliced_object_on_extruder_4())
    preview = AsyncMock(return_value=PREVIEW_SLOT_1)

    filaments = await _library_requirements(async_client, tmp_path, file_id, preview)

    assert [f["slot_id"] for f in filaments] == [1, 2, 3, 4, 5]
    # Only slot 4: a pick for slot 1 would be overwritten by the job.
    assert _enabled(filaments) == [4]
    # The file answered, so no preview slice was run for it.
    preview.assert_not_awaited()


async def test_library_modal_asks_the_preview_when_the_file_does_not_say(
    async_client: AsyncClient, db_session, tmp_path
):
    file_id = await _library_file(db_session, tmp_path, _unsliced_object_on_extruder_4(model_settings=None))
    preview = AsyncMock(return_value=PREVIEW_SLOT_1)

    filaments = await _library_requirements(async_client, tmp_path, file_id, preview)

    assert _enabled(filaments) == [1]
    preview.assert_awaited_once()


async def test_archive_modal_offers_the_slot_the_job_keeps(
    async_client: AsyncClient, printer_factory, archive_factory, tmp_path
):
    from backend.app.core.config import settings

    (tmp_path / "ufo.3mf").write_bytes(_unsliced_object_on_extruder_4())
    printer = await printer_factory(model="P2S")
    archive = await archive_factory(printer.id, file_path="ufo.3mf")

    preview = AsyncMock(return_value=PREVIEW_SLOT_1)
    with (
        patch.object(settings, "base_dir", tmp_path),
        patch("backend.app.api.routes.archives._try_preview_slice_filaments", preview),
    ):
        r = await async_client.get(f"/api/v1/archives/{archive.id}/filament-requirements", params={"plate_id": 1})
    assert r.status_code == 200, r.text
    assert _enabled(r.json()["filaments"]) == [4]
    preview.assert_not_awaited()
