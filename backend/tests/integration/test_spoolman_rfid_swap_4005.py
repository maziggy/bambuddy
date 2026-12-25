"""A slot whose spool is swapped straight for an unknown RFID spool (#4005).

Spoolman mode with auto-add off: a hand-assigned spool without a tag comes
out, a Bambu Lab spool whose tag is in no Spoolman spool goes in. The slot
never reads empty, so the assignment stayed, usage was booked to the old
spool, and "Assign Spool" is disabled on an RFID slot. A slot reporting a tag
no Spoolman spool has now drops its assignment, in the automatic pass and in
both Sync buttons, except while a print runs.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.settings import Settings
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

TAG_UID = "E47A6C1100000100"
TRAY_UUID = "2A3F92CB1A9E4EF3A1B2C3D4E5F60718"

# The report's AMS 3P: slot 3 (tray 2) now holds a Bambu spool with a tag.
TAGGED = {
    "id": 2,
    "tray_type": "PLA",
    "tray_sub_brands": "PLA Matte",
    "tray_color": "4D3324FF",
    "tray_info_idx": "GFA01",
    "tag_uid": TAG_UID,
    "tray_uuid": TRAY_UUID,
}
# The same slot with the hand-assigned third-party spool still in it.
UNTAGGED = {
    "id": 2,
    "tray_type": "PLA",
    "tray_color": "FFFFFFFF",
    "tag_uid": "0000000000000000",
    "tray_uuid": "00000000000000000000000000000000",
}


def _parse(ams_id, tray_data):
    if not tray_data.get("tray_type"):
        return None
    return SimpleNamespace(
        ams_id=ams_id,
        tray_id=int(tray_data["id"]),
        tray_uuid=tray_data.get("tray_uuid", ""),
        tag_uid=tray_data.get("tag_uid", ""),
        tray_info_idx=tray_data.get("tray_info_idx", ""),
        tray_type=tray_data.get("tray_type", ""),
        tray_sub_brands=tray_data.get("tray_sub_brands", ""),
        tray_color=tray_data.get("tray_color", ""),
    )


def _spoolman(sync_result) -> MagicMock:
    client = MagicMock()
    client.health_check = AsyncMock(return_value=True)
    client.get_spools = AsyncMock(return_value=[])
    client.parse_ams_tray = MagicMock(side_effect=_parse)
    client.sync_ams_tray = AsyncMock(return_value=sync_result)
    return client


@pytest.fixture
async def printer_id(db_session, printer_factory):
    db_session.add(Settings(key="spoolman_enabled", value="true"))
    db_session.add(Settings(key="spoolman_url", value="http://spoolman.invalid:7912"))
    db_session.add(Settings(key="auto_add_unknown_rfid", value="false"))
    printer = await printer_factory()
    db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=2, spoolman_spool_id=43))
    await db_session.commit()
    return printer.id


async def _rows(db_session) -> list[tuple[int, int, int]]:
    result = await db_session.execute(select(SpoolmanSlotAssignment).execution_options(populate_existing=True))
    return [(r.ams_id, r.tray_id, r.spoolman_spool_id) for r in result.scalars().all()]


async def _automatic(printer_id: int, tray: dict, gcode_state: str, client: MagicMock) -> None:
    from backend.app.main import on_ams_change

    ams = [{"id": 0, "tray": [tray]}]
    status = SimpleNamespace(raw_data={"ams": {"ams": ams}}, state=gcode_state, gcode_state=gcode_state, connected=True)
    ws = MagicMock()
    ws.send_printer_status = AsyncMock()
    ws.broadcast = AsyncMock()
    with (
        patch("backend.app.main.printer_manager") as pm_main,
        patch("backend.app.services.printer_manager.printer_manager") as pm_inv,
        patch("backend.app.main.mqtt_relay") as relay,
        patch("backend.app.main.ws_manager", ws),
        patch("backend.app.services.spoolman_slot_sync.ws_manager", ws),
        patch("backend.app.main.get_spoolman_client", AsyncMock(return_value=client)),
        patch("backend.app.main._broadcast_unknown_tag", new_callable=AsyncMock) as unknown_tag,
        patch("backend.app.services.slot_preset_writer.upsert_slot_preset_for_spoolman_spool", AsyncMock()),
    ):
        for pm in (pm_main, pm_inv):
            pm.get_status.return_value = status
            pm.get_client.return_value = MagicMock()
            pm.get_model.return_value = "P2S"
        pm_main.get_printer.return_value = MagicMock(name="P3C", serial_number="P3C4005")
        relay.on_ams_change = AsyncMock()
        await on_ams_change(printer_id, ams)
    return unknown_tag


@pytest.mark.asyncio
@pytest.mark.integration
class TestAutomaticPass:
    async def test_an_unknown_tag_drops_the_old_assignment(self, async_client, db_session, printer_id):  # noqa: ARG002 - points the app session at the test DB
        unknown_tag = await _automatic(printer_id, TAGGED, "IDLE", _spoolman(None))

        assert await _rows(db_session) == []
        # The "New filament detected" prompt still comes.
        assert unknown_tag.await_count == 1

    async def test_not_while_a_print_runs(self, async_client, db_session, printer_id):  # noqa: ARG002 - points the app session at the test DB
        await _automatic(printer_id, TAGGED, "RUNNING", _spoolman(None))

        assert await _rows(db_session) == [(0, 2, 43)]

    async def test_the_tag_less_spool_keeps_its_assignment(self, async_client, db_session, printer_id):  # noqa: ARG002 - points the app session at the test DB
        await _automatic(printer_id, UNTAGGED, "IDLE", _spoolman({"id": 43}))

        assert await _rows(db_session) == [(0, 2, 43)]

    async def test_a_failed_create_with_auto_add_on_drops_nothing(self, async_client, db_session, printer_id):  # noqa: ARG002 - points the app session at the test DB
        setting = (
            await db_session.execute(select(Settings).where(Settings.key == "auto_add_unknown_rfid"))
        ).scalar_one()
        setting.value = "true"
        await db_session.commit()

        await _automatic(printer_id, TAGGED, "IDLE", _spoolman(None))

        assert await _rows(db_session) == [(0, 2, 43)]


PATHS = ["/api/v1/spoolman/sync/{printer_id}", "/api/v1/spoolman/sync-all"]


async def _manual(async_client, printer_id, path, gcode_state) -> None:
    state = SimpleNamespace(state=gcode_state, raw_data={"ams": [{"id": 0, "tray": [TAGGED]}]})
    with (
        patch("backend.app.api.routes.spoolman.get_spoolman_client", AsyncMock(return_value=_spoolman(None))),
        patch("backend.app.api.routes.spoolman.printer_manager") as pm,
    ):
        pm.get_status = MagicMock(return_value=state)
        response = await async_client.post(path.format(printer_id=printer_id))
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("path", PATHS)
async def test_the_sync_buttons_drop_it_too(async_client: AsyncClient, db_session, printer_id, path):
    await _manual(async_client, printer_id, path, "IDLE")

    assert await _rows(db_session) == []


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("path", PATHS)
async def test_the_sync_buttons_keep_it_mid_print(async_client: AsyncClient, db_session, printer_id, path):
    await _manual(async_client, printer_id, path, "RUNNING")

    assert await _rows(db_session) == [(0, 2, 43)]
