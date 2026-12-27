"""API side of "External spool only" (#4128): where the flag comes from, and what is refused.

A queue item takes it from its source when nobody says otherwise, as with
``clears_plate``. A file the printer could never print from its external
spools is refused when it is queued or edited that way.
"""

import zipfile
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.external_spool import external_spool_refusal
from backend.app.services.print_batch import CLONED_SETTING_COLUMNS, CLONED_VARIANT_COLUMNS
from backend.tests.integration.test_clears_plate_api_3576 import _dispatch, dispatch_case  # noqa: F401 - fixture
from backend.tests.integration.test_queue_creation_paths_c4 import _webhook_key

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture
async def file_factory(db_session, tmp_path):
    async def _create(model: str = "P1S", filaments: int = 1, **kwargs):
        name = f"ext_{uuid4().hex[:8]}.gcode.3mf"
        slots = "".join(
            f'<filament id="{n}" type="PETG" color="#FF0000" used_g="5" tray_info_idx=""/>'
            for n in range(1, filaments + 1)
        )
        with zipfile.ZipFile(tmp_path / name, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                f'<config><plate><metadata key="index" value="1"/>{slots}</plate></config>',
            )
            zf.writestr("Metadata/plate_1.gcode", "G28\n")
        row = LibraryFile(
            filename=name,
            file_path=str(tmp_path / name),
            file_size=100,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": model},
            **kwargs,
        )
        db_session.add(row)
        await db_session.commit()
        await db_session.refresh(row)
        return row

    return _create


@pytest.fixture
def stored(test_engine):
    async def _load(item_id: int) -> PrintQueueItem:
        async with async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)() as fresh:
            return await fresh.get(PrintQueueItem, item_id)

    return _load


async def _post(client, expect: int = 200, **payload):
    response = await client.post("/api/v1/queue/", json=payload)
    assert response.status_code == expect, response.text
    return response.json()


class TestWhereTheFlagComesFrom:
    @pytest.mark.parametrize(("on_file", "sent", "result"), [(0, None, 0), (1, None, 1), (1, False, 0), (0, True, 1)])
    async def test_the_file_unless_the_job_says_otherwise(
        self, async_client, printer_factory, file_factory, stored, on_file, sent, result
    ):
        printer = await printer_factory(model="P1S")
        lib = await file_factory(external_spool_only=bool(on_file))
        extra = {} if sent is None else {"external_spool_only": sent}
        body = await _post(async_client, printer_id=printer.id, library_file_id=lib.id, **extra)
        assert body["external_spool_only"] is bool(result)
        assert (await stored(body["id"])).external_spool_only is bool(result)

    async def test_a_reprint_inherits_it_from_the_archive(self, async_client, printer_factory, archive_factory):
        printer = await printer_factory(model="P1S")
        archive = await archive_factory(printer.id, external_spool_only=True)
        body = await _post(async_client, printer_id=printer.id, archive_id=archive.id)
        assert body["external_spool_only"] is True

    async def test_each_alternative_keeps_its_own(self, async_client, printer_factory, file_factory):
        await printer_factory(model="A1")
        await printer_factory(model="P1S")
        a = await file_factory("A1", external_spool_only=True)
        b = await file_factory("P1S")
        body = await _post(async_client, variants=[{"library_file_id": a.id}, {"library_file_id": b.id}])
        body = (await async_client.get(f"/api/v1/queue/{body['id']}")).json()
        assert [v["external_spool_only"] for v in body["variants"]] == [True, False]
        assert body["external_spool_only"] is False

    async def test_the_file_is_edited_and_listed_with_it(self, async_client, file_factory):
        lib = await file_factory()
        response = await async_client.put(f"/api/v1/library/files/{lib.id}", json={"external_spool_only": True})
        assert response.status_code == 200, response.text
        assert response.json()["external_spool_only"] is True
        listed = (await async_client.get("/api/v1/library/files")).json()
        assert [f["external_spool_only"] for f in listed if f["id"] == lib.id] == [True]

    async def test_adding_from_the_file_manager_takes_it(self, async_client, printer_factory, file_factory, stored):
        await printer_factory(model="P1S")
        lib = await file_factory(external_spool_only=True)
        response = await async_client.post("/api/v1/library/files/add-to-queue", json={"file_ids": [lib.id]})
        assert response.status_code == 200, response.text
        assert (await stored(response.json()["added"][0]["queue_item_id"])).external_spool_only is True

    @pytest.mark.parametrize("via_library", [False, True])
    @pytest.mark.parametrize("flag", [False, True])
    async def test_the_archive_takes_it_from_the_job(self, dispatch_case, flag, via_library):  # noqa: F811
        """So a reprint of it keeps to the external spool."""
        job, before = {"external_spool_only": flag}, {"external_spool_only": not flag}
        stored = await _dispatch(dispatch_case, job, before, via_library=via_library, read="external_spool_only")
        assert stored is flag

    async def test_copies_of_a_batch_keep_it(self):
        assert "external_spool_only" in CLONED_SETTING_COLUMNS
        assert "external_spool_only" in CLONED_VARIANT_COLUMNS


class TestRefusedWhenQueued:
    async def test_more_filaments_than_external_spools(self, async_client, printer_factory, file_factory):
        printer = await printer_factory(model="P1S")
        lib = await file_factory(filaments=2, external_spool_only=True)
        body = await _post(async_client, 400, printer_id=printer.id, library_file_id=lib.id)
        assert "2 filaments" in body["detail"]
        assert "1 external spool" in body["detail"]
        await _post(async_client, 400, target_model="P1S", library_file_id=lib.id)
        # Without the flag it prints from the AMS as before.
        await _post(async_client, printer_id=printer.id, library_file_id=lib.id, external_spool_only=False)

    async def test_an_alternative_that_could_not_print_it(self, async_client, printer_factory, file_factory):
        await printer_factory(model="A1")
        await printer_factory(model="P1S")
        a, b = await file_factory("A1"), await file_factory("P1S", filaments=2)
        variants = [{"library_file_id": a.id}, {"library_file_id": b.id}]
        await _post(async_client, 400, variants=variants, external_spool_only=True)

    async def test_from_the_file_manager(self, async_client, printer_factory, file_factory):
        await printer_factory(model="P1S")
        lib, good = await file_factory(filaments=2, external_spool_only=True), await file_factory()
        response = await async_client.post("/api/v1/library/files/add-to-queue", json={"file_ids": [lib.id, good.id]})
        assert response.status_code == 200, response.text
        assert [e["file_id"] for e in response.json()["errors"]] == [lib.id]

    async def test_a_file_whose_filaments_cannot_be_read(self, async_client, printer_factory, file_factory):
        printer = await printer_factory(model="P1S")
        lib = await file_factory(filaments=0)
        body = await _post(async_client, 400, printer_id=printer.id, library_file_id=lib.id, external_spool_only=True)
        assert "does not say which filaments" in body["detail"]

    @pytest.mark.parametrize("filaments", [1, 2])
    async def test_through_the_webhook(
        self, async_client, db_session, printer_factory, archive_factory, file_factory, filaments
    ):
        printer = await printer_factory(model="P1S")
        source = await file_factory(filaments=filaments)
        archive = await archive_factory(printer.id, external_spool_only=True, file_path=source.file_path)
        response = await async_client.post(
            "/api/v1/webhook/queue/add",
            json={"printer_id": printer.id, "archive_id": archive.id},
            headers=await _webhook_key(db_session),
        )
        if filaments == 1:
            assert response.status_code == 200, response.text
        else:
            assert response.status_code == 400
            assert "2 filaments" in response.json()["detail"]

    async def test_a_rack_printer(self, async_client, printer_factory, file_factory):
        printer = await printer_factory(model="H3C")
        lib = await file_factory("H3C", external_spool_only=True)
        body = await _post(async_client, 400, printer_id=printer.id, library_file_id=lib.id)
        assert "not available on the H3C" in body["detail"]


class TestEdit:
    async def test_switched_on_and_off(self, async_client, printer_factory, file_factory, stored):
        printer = await printer_factory(model="P1S")
        item = await _post(async_client, printer_id=printer.id, library_file_id=(await file_factory()).id)
        for value in (True, False):
            response = await async_client.patch(f"/api/v1/queue/{item['id']}", json={"external_spool_only": value})
            assert response.status_code == 200, response.text
            assert (await stored(item["id"])).external_spool_only is value

    @pytest.mark.parametrize("bulk", [False, True])
    @pytest.mark.parametrize("with_variants", [False, True])
    async def test_changing_it_drops_an_earlier_print_anyway(
        self, async_client, db_session, printer_factory, file_factory, stored, bulk, with_variants
    ):
        """It accepted other spools than the job may print from now."""
        printer = await printer_factory(model="P1S")
        await printer_factory(model="A1")
        lib = await file_factory()
        source = {"printer_id": printer.id, "library_file_id": lib.id}
        if with_variants:
            other = await file_factory("A1")
            source = {"variants": [{"library_file_id": lib.id}, {"library_file_id": other.id}]}
        job = await _post(async_client, skip_filament_check=True, **source)

        async def _edit(**fields):
            if bulk:
                response = await async_client.patch("/api/v1/queue/bulk", json={"item_ids": [job["id"]], **fields})
            else:
                response = await async_client.patch(f"/api/v1/queue/{job['id']}", json=fields)
            assert response.status_code == 200, response.text
            return (await stored(job["id"])).skip_filament_check

        assert await _edit(external_spool_only=False) is True  # as it was: nothing changed
        assert await _edit(external_spool_only=True) is False
        if not bulk:
            # Decided with the flag already in view, so it stands.
            assert await _edit(external_spool_only=False, skip_filament_check=True) is True

    async def test_another_edit_is_not_refused_for_how_the_job_already_is(
        self, async_client, db_session, printer_factory, file_factory
    ):
        printer = await printer_factory(model="P1S")
        lib = await file_factory(filaments=2)
        row = PrintQueueItem(
            printer_id=printer.id, library_file_id=lib.id, status="pending", position=1, external_spool_only=True
        )
        db_session.add(row)
        await db_session.commit()
        response = await async_client.patch(f"/api/v1/queue/{row.id}", json={"auto_off_after": True})
        assert response.status_code == 200, response.text
        response = await async_client.patch(f"/api/v1/queue/{row.id}", json={"plate_id": 1})
        assert response.status_code == 400

    async def test_null_leaves_it(self, async_client, printer_factory, file_factory, stored):
        printer = await printer_factory(model="P1S")
        lib = await file_factory(external_spool_only=True)
        item = await _post(async_client, printer_id=printer.id, library_file_id=lib.id)
        response = await async_client.patch(f"/api/v1/queue/{item['id']}", json={"external_spool_only": None})
        assert response.status_code == 200, response.text
        assert (await stored(item["id"])).external_spool_only is True

    async def test_refused_for_a_file_with_too_many_filaments(
        self, async_client, printer_factory, file_factory, stored
    ):
        printer = await printer_factory(model="P1S")
        two = await _post(async_client, printer_id=printer.id, library_file_id=(await file_factory(filaments=2)).id)
        one = await _post(async_client, printer_id=printer.id, library_file_id=(await file_factory()).id)
        response = await async_client.patch(f"/api/v1/queue/{two['id']}", json={"external_spool_only": True})
        assert response.status_code == 400

        response = await async_client.patch(
            "/api/v1/queue/bulk", json={"item_ids": [two["id"], one["id"]], "external_spool_only": True}
        )
        assert response.status_code == 200, response.text
        assert (response.json()["updated_count"], response.json()["skipped_count"]) == (1, 1)
        assert "external spool" in response.json()["message"]
        assert (await stored(two["id"])).external_spool_only is False
        assert (await stored(one["id"])).external_spool_only is True

    async def test_sets_every_alternative(self, async_client, printer_factory, file_factory):
        await printer_factory(model="A1")
        await printer_factory(model="P1S")
        a, b = await file_factory("A1", external_spool_only=True), await file_factory("P1S")
        job = await _post(async_client, variants=[{"library_file_id": a.id}, {"library_file_id": b.id}])
        response = await async_client.patch(f"/api/v1/queue/{job['id']}", json={"external_spool_only": True})
        assert response.status_code == 200, response.text
        assert [v["external_spool_only"] for v in response.json()["variants"]] == [True, True]


class TestRefusalRule:
    @pytest.mark.parametrize(
        ("model", "nozzles", "refused"),
        [
            ("P1S", [None], False),
            ("P1S", [None, None], True),
            ("H2D", [0], False),
            ("H2D", [0, 1], False),
            ("H2D", [1, 1], True),
            ("H2D", [0, 1, 1], True),
            ("H3C", [None], True),
            ("P3C", [None], True),
            (None, [None], False),
            (None, [0, 1], False),
            (None, [None, None], True),
        ],
    )
    async def test_by_printer_and_nozzle(self, model, nozzles, refused):
        required = [{"slot_id": n, "nozzle_id": nozzle} for n, nozzle in enumerate(nozzles, 1)]
        assert (external_spool_refusal(model, required) is not None) is refused


async def test_the_filaments_offered_for_a_model_are_those_on_external_spools(async_client, printer_factory):
    await printer_factory(model="P1S")
    tray = {"id": 0, "tray_type": "PETG", "tray_color": "FF0000FF"}
    raw = {"ams": [{"id": 0, "tray": [tray]}], "vt_tray": [{**tray, "id": 254, "tray_type": "TPU"}]}
    with patch("backend.app.services.loaded_filaments.printer_manager") as manager:
        manager.get_status.return_value = SimpleNamespace(raw_data=raw, nozzles=[])
        url = "/api/v1/printers/available-filaments?model=P1S"
        everything = (await async_client.get(url)).json()
        external = (await async_client.get(f"{url}&external_only=true")).json()
    assert sorted(f["type"] for f in everything) == ["PETG", "TPU"]
    assert [f["type"] for f in external] == ["TPU"]
