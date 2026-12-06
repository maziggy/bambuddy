"""A job for one printer is held to the file's sliced-for model too (#3843).

The cross-model gate of #2578 ran only for a job that waits for any printer of
a model. A job for one printer was never checked, so an A1's G-code was sent
to a P1S, whose toolhead it drove into the corner at every filament change.
Every route that names a printer now refuses an incompatible file; the X1/P1
family still runs across, and a file that names no model is not blocked.
"""

import zipfile

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _library_file(db_session, sliced_for: str | None, disk=None) -> LibraryFile:
    """A one-plate sliced 3MF, written under ``disk`` (the base dir) when given."""
    name = f"whale-{sliced_for}.gcode.3mf"
    if disk is not None:
        with zipfile.ZipFile(disk / name, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                "<?xml version='1.0'?><config><plate><metadata key='index' value='1'/>"
                "<filament id='1' type='PLA' color='#FFFFFF' used_g='5'/></plate></config>",
            )
            zf.writestr("Metadata/plate_1.gcode", "; plate 1")
    lib_file = LibraryFile(
        filename=name,
        file_path=name,
        file_type="3mf",
        file_size=1,
        file_hash=f"whale-{sliced_for}",
        source_type="uploaded",
        file_metadata={"sliced_for_model": sliced_for} if sliced_for else {},
    )
    db_session.add(lib_file)
    await db_session.commit()
    return lib_file


class TestQueueCreate:
    async def test_a_file_for_another_model_is_refused(self, async_client: AsyncClient, printer_factory, db_session):
        """The report: an A1 file queued for a P1S."""
        printer = await printer_factory(model="P1S")
        lib_file = await _library_file(db_session, "A1")

        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "library_file_id": lib_file.id, "plate_id": 1}
        )

        assert response.status_code == 400
        assert response.json()["detail"] == "File was sliced for A1 and cannot be dispatched to P1S printers"

    async def test_an_archive_for_another_model_is_refused(
        self, async_client: AsyncClient, printer_factory, archive_factory
    ):
        printer = await printer_factory(model="H2D")
        archive = await archive_factory(printer.id, sliced_for_model="X1C")

        response = await async_client.post("/api/v1/queue/", json={"printer_id": printer.id, "archive_id": archive.id})

        assert response.status_code == 400
        assert "sliced for X1C" in response.json()["detail"]

    @pytest.mark.parametrize(
        ("printer_model", "sliced_for"),
        [("P1S", "X1C"), ("P1S", "P1S"), ("P1S", None), ("Bambu Lab P1S", "P1S"), (None, "A1")],
    )
    async def test_what_the_printer_runs_is_queued(
        self, async_client: AsyncClient, printer_factory, db_session, printer_model, sliced_for
    ):
        """The X1/P1 family, the same model in any spelling, and a file or a
        printer that names no model."""
        printer = await printer_factory(model=printer_model)
        lib_file = await _library_file(db_session, sliced_for)

        response = await async_client.post(
            "/api/v1/queue/", json={"printer_id": printer.id, "library_file_id": lib_file.id}
        )

        assert response.status_code == 200, response.text


class TestQueueEdit:
    async def test_moving_a_job_to_a_printer_of_another_model_is_refused(
        self, async_client: AsyncClient, printer_factory, db_session
    ):
        a1 = await printer_factory(model="A1")
        p1s = await printer_factory(model="P1S")
        lib_file = await _library_file(db_session, "A1")
        item = PrintQueueItem(printer_id=a1.id, library_file_id=lib_file.id, status="pending", position=1)
        db_session.add(item)
        await db_session.commit()

        refused = await async_client.patch(f"/api/v1/queue/{item.id}", json={"printer_id": p1s.id})
        kept = await async_client.patch(f"/api/v1/queue/{item.id}", json={"printer_id": a1.id})

        assert refused.status_code == 400
        assert "sliced for A1" in refused.json()["detail"]
        assert kept.status_code == 200, kept.text

    async def test_a_bulk_move_leaves_the_jobs_the_printer_cannot_run(
        self, async_client: AsyncClient, printer_factory, db_session
    ):
        a1 = await printer_factory(model="A1")
        p1s = await printer_factory(model="P1S")
        for_a1 = await _library_file(db_session, "A1")
        for_x1c = await _library_file(db_session, "X1C")
        items = [
            PrintQueueItem(printer_id=a1.id, library_file_id=for_a1.id, status="pending", position=1),
            PrintQueueItem(printer_id=a1.id, library_file_id=for_x1c.id, status="pending", position=2),
        ]
        db_session.add_all(items)
        await db_session.commit()

        response = await async_client.patch(
            "/api/v1/queue/bulk", json={"item_ids": [i.id for i in items], "printer_id": p1s.id}
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["updated_count"], body["skipped_count"]) == (1, 1)
        assert "sliced for a model P1S can't run" in body["message"]
        expected = {for_a1.id: a1.id, for_x1c.id: p1s.id}
        db_session.expire_all()
        rows = await db_session.execute(select(PrintQueueItem.library_file_id, PrintQueueItem.printer_id))
        assert dict(rows.all()) == expected


class TestLibraryAddToQueue:
    async def test_a_named_printer_refuses_the_files_it_cannot_run(
        self, async_client: AsyncClient, printer_factory, db_session, tmp_path, monkeypatch
    ):
        from backend.app.core.config import settings as app_settings

        monkeypatch.setattr(app_settings, "base_dir", tmp_path)
        printer = await printer_factory(model="P1S")
        for_a1 = await _library_file(db_session, "A1", tmp_path)
        for_x1c = await _library_file(db_session, "X1C", tmp_path)

        response = await async_client.post(
            "/api/v1/library/files/add-to-queue", json={"file_ids": [for_a1.id, for_x1c.id], "printer_id": printer.id}
        )

        assert response.status_code == 200, response.text
        errors = response.json()["errors"]
        assert [(e["file_id"], e["error"]) for e in errors] == [
            (for_a1.id, "File was sliced for A1 and cannot be dispatched to P1S printers")
        ]
        queued = (await db_session.execute(select(PrintQueueItem.library_file_id))).scalars().all()
        assert queued == [for_x1c.id]


class TestWebhook:
    async def test_the_webhook_refuses_an_archive_for_another_model(
        self, async_client: AsyncClient, db_session, printer_factory, archive_factory
    ):
        from backend.app.core.auth import generate_api_key
        from backend.app.models.api_key import APIKey

        printer = await printer_factory(model="P1S")
        refused = await archive_factory(printer.id, sliced_for_model="A1")
        allowed = await archive_factory(printer.id, sliced_for_model="P1S")
        full_key, key_hash, key_prefix = generate_api_key()
        db_session.add(APIKey(name="k", key_hash=key_hash, key_prefix=key_prefix, can_queue=True, can_read_status=True))
        await db_session.commit()

        async def queue(archive):
            return await async_client.post(
                "/api/v1/webhook/queue/add",
                headers={"X-API-Key": full_key},
                json={"archive_id": archive.id, "printer_id": printer.id},
            )

        response = await queue(refused)
        assert response.status_code == 400
        assert "sliced for A1" in response.json()["detail"]
        assert (await queue(allowed)).status_code == 200
