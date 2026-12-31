"""Several approved colours for a forced slot, through the queue API and a queue pass (#3721)."""

import json
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import PrintScheduler

GREY = {"color": "#8E9089", "color_name": "Grey", "tray_info_idx": ""}
OVERRIDE = {"slot_id": 1, "type": "PLA", "color": "#FFFFFF", "color_name": "White", "force_color_match": True}


@pytest.fixture
async def job(async_client, printer_factory, archive_factory):
    printer = await printer_factory(model="X1C")
    archive = await archive_factory(printer.id)
    response = await async_client.post(
        "/api/v1/queue/",
        json={
            "archive_id": archive.id,
            "target_model": "X1C",
            "filament_overrides": [{**OVERRIDE, "alt_colors": [GREY]}],
        },
    )
    assert response.status_code == 200, response.text
    return printer, response.json()


@pytest.mark.asyncio
@pytest.mark.integration
class TestApprovedColors:
    async def test_they_are_stored_edited_and_cleared(self, async_client, job):
        _printer, item = job
        url = f"/api/v1/queue/{item['id']}"
        assert item["filament_overrides"] == [{**OVERRIDE, "alt_colors": [GREY]}]

        red = {"color": "#FF0000", "color_name": "Red", "tray_info_idx": "GFA00"}
        sent = [{**OVERRIDE, "alt_colors": [GREY, red]}]
        assert (await async_client.patch(url, json={"filament_overrides": sent})).status_code == 200
        assert (await async_client.get(url)).json()["filament_overrides"] == sent

        assert (await async_client.patch(url, json={"filament_overrides": [OVERRIDE]})).status_code == 200
        assert (await async_client.get(url)).json()["filament_overrides"] == [OVERRIDE]

    async def test_a_malformed_list_is_refused(self, async_client, job):
        bad = [{**OVERRIDE, "alt_colors": [{"color": "grey"}]}]
        response = await async_client.patch(f"/api/v1/queue/{job[1]['id']}", json={"filament_overrides": bad})
        assert response.status_code == 422

    @pytest.mark.parametrize(("color", "found"), [("8E9089FF", True), ("FFFFFFFF", True), ("000000FF", False)])
    async def test_an_any_model_job_takes_a_printer_with_an_approved_colour(self, db_session, job, color, found):
        printer, item = job
        row = await db_session.get(PrintQueueItem, item["id"])
        status = MagicMock(raw_data={"ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": color}]}]})
        scheduler = PrintScheduler()
        with (
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
            patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
            patch.object(scheduler, "_stock_entries", AsyncMock(return_value=None)),
        ):
            pm.is_connected.return_value = True
            pm.get_status.return_value = status
            printer_id, reason = await scheduler._find_idle_printer_for_model(
                db_session, "X1C", set(), ["PLA"], filament_overrides=json.loads(row.filament_overrides)
            )
        assert printer_id == (printer.id if found else None)
        assert found or "PLA (White or Grey)" in reason

    async def test_the_plate_keeps_the_list_of_its_own_slot(
        self, async_client, archive_factory, printer_factory, tmp_path
    ):
        """A job for one plate stores that plate's overrides only, each with its list."""
        plates = "".join(
            f'<plate><metadata key="index" value="{n}"/><filament id="{n}" used_g="5" type="PLA" color="#FFFFFF"/></plate>'
            for n in (1, 2)
        )
        path = tmp_path / "two.gcode.3mf"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("Metadata/slice_info.config", f"<config>{plates}</config>")
            zf.writestr("Metadata/plate_1.gcode", "; 1")
            zf.writestr("Metadata/plate_2.gcode", "; 2")
        archive = await archive_factory((await printer_factory(model="X1C")).id, file_path=str(path))
        sent = [{**OVERRIDE, "slot_id": n, "alt_colors": [GREY]} for n in (1, 2)]
        body = {"archive_id": archive.id, "target_model": "X1C", "plate_id": 2, "filament_overrides": sent}
        created = await async_client.post("/api/v1/queue/", json=body)
        assert created.status_code == 200, created.text
        assert created.json()["filament_overrides"] == [sent[1]]
        url = f"/api/v1/queue/{created.json()['id']}"
        assert (await async_client.patch(url, json={"filament_overrides": sent})).status_code == 200
        assert (await async_client.get(url)).json()["filament_overrides"] == [sent[1]]

    async def test_a_virtual_printer_job_takes_a_list_later(self, async_client, db_session, job):
        """A virtual printer writes one forced colour per slot; an edit can approve another."""
        url = f"/api/v1/queue/{job[1]['id']}"
        raw = {"ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "8E9089FF"}]}]}
        written = {"slot_id": 1, "type": "PLA", "color": "#FFFFFF", "tray_info_idx": "GFA00", "force_color_match": True}
        for override, missing in ((written, 1), ({**written, "alt_colors": [GREY]}, 0)):
            assert (await async_client.patch(url, json={"filament_overrides": [override]})).status_code == 200
            stored = (await async_client.get(url)).json()["filament_overrides"]
            assert stored == [override]
            assert len(PrintScheduler()._get_missing_force_color_slots(1, stored, raw)) == missing
