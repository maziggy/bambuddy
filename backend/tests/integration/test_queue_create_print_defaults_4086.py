"""A queue job created through the API takes the print defaults it leaves out (#4086).

The create schema had fixed defaults (timelapse off, bed levelling auto, ...),
so a slicer plugin that sends no print options got those instead of the ones
set under Settings > Print Queue: with Default timelapse on, no timelapse.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

OPTIONS = ("bed_levelling", "flow_cali", "nozzle_offset_cali", "vibration_cali", "layer_inspect", "timelapse")


async def _queue(async_client: AsyncClient, db_session, printer_factory, **body) -> dict:
    printer_id = (await printer_factory()).id
    row = LibraryFile(filename="part.gcode.3mf", file_path="library/part.gcode.3mf", file_size=5, file_type="3mf")
    db_session.add(row)
    await db_session.commit()
    response = await async_client.post(
        "/api/v1/queue/", json={"library_file_id": row.id, "printer_id": printer_id, **body}
    )
    assert response.status_code == 200, response.text
    db_session.expire_all()
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    return {key: getattr(item, key) for key in OPTIONS}


async def _set(db_session, **values: str) -> None:
    for key, value in values.items():
        db_session.add(Settings(key=key, value=value))
    await db_session.commit()


async def test_the_report_default_timelapse_on_records_a_timelapse(async_client, db_session, printer_factory):
    await _set(db_session, default_timelapse="true")

    options = await _queue(async_client, db_session, printer_factory)

    assert options["timelapse"] is True


async def test_every_option_left_out_takes_its_setting(async_client, db_session, printer_factory):
    await _set(
        db_session,
        default_bed_levelling="off",
        default_flow_cali="on",
        default_nozzle_offset_cali="off",
        default_vibration_cali="false",
        default_layer_inspect="true",
        default_timelapse="true",
    )

    options = await _queue(async_client, db_session, printer_factory)

    assert options == {
        "bed_levelling": "off",
        "flow_cali": "on",
        "nozzle_offset_cali": "off",
        "vibration_cali": False,
        "layer_inspect": True,
        "timelapse": True,
    }


async def test_an_option_sent_is_kept_an_explicit_off_included(async_client, db_session, printer_factory):
    await _set(db_session, default_timelapse="true", default_bed_levelling="off")

    options = await _queue(async_client, db_session, printer_factory, timelapse=False, bed_levelling="on")

    assert (options["timelapse"], options["bed_levelling"]) == (False, "on")


async def test_without_settings_the_built_in_defaults_stay(async_client, db_session, printer_factory):
    options = await _queue(async_client, db_session, printer_factory)

    assert options == {
        "bed_levelling": "auto",
        "flow_cali": "auto",
        "nozzle_offset_cali": "auto",
        "vibration_cali": True,
        "layer_inspect": False,
        "timelapse": False,
    }
