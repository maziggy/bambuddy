"""Spool ids survive a CSV migration (#626).

A spool id is printed on labels and encoded in QR codes. Before this change the
import dropped the column and the target generated its own ids, so every label
printed before a migration pointed at the wrong spool afterwards.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.spool import Spool

_ID_HEADER = "material,brand,color_name,rgba,label_weight,id\n"


def _row(spool_id: int, colour: str = "Jade White") -> str:
    return f"PLA,Polymaker,{colour},e8e8e8ff,1000,{spool_id}\n"


def _upload(text: str):
    return {"file": ("inventory.csv", text.encode("utf-8"), "text/csv")}


@pytest.mark.asyncio
@pytest.mark.integration
class TestInventoryCsvSpoolIds:
    async def test_a_free_id_is_kept(self, async_client: AsyncClient, db_session: AsyncSession):
        response = await async_client.post("/api/v1/inventory/spools/import", files=_upload(_ID_HEADER + _row(4242)))
        assert response.status_code == 200, response.text
        assert response.json()["created"] == 1

        stored = (await db_session.scalars(select(Spool).where(Spool.id == 4242))).first()
        assert stored is not None
        assert stored.color_name == "Jade White"

    async def test_a_taken_id_is_reported_and_not_renumbered(self, async_client: AsyncClient, db_session: AsyncSession):
        existing = Spool(
            material="PETG", brand="Polymaker", color_name="Solid Black", rgba="000000ff", label_weight=1000
        )
        db_session.add(existing)
        await db_session.commit()
        taken = existing.id

        preview = await async_client.post(
            "/api/v1/inventory/spools/import?dry_run=true", files=_upload(_ID_HEADER + _row(taken))
        )
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["valid_count"] == 0
        assert body["error_count"] == 1
        assert body["rows"][0]["reason"] == f"id {taken} already exists in this inventory"

        real = await async_client.post("/api/v1/inventory/spools/import", files=_upload(_ID_HEADER + _row(taken)))
        assert real.status_code == 200, real.text
        assert real.json()["created"] == 0
        # The existing row is untouched and no third spool appeared.
        assert len((await db_session.scalars(select(Spool))).all()) == 1

    async def test_the_same_id_twice_in_one_file_is_reported(self, async_client: AsyncClient):
        csv_text = _ID_HEADER + _row(77, "Jade White") + _row(77, "Solid Black")

        preview = await async_client.post("/api/v1/inventory/spools/import?dry_run=true", files=_upload(csv_text))
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["valid_count"] == 1
        assert body["error_count"] == 1
        assert body["rows"][1]["reason"] == "id 77 appears more than once in this file"

    async def test_a_non_numeric_id_is_reported(self, async_client: AsyncClient):
        csv_text = _ID_HEADER + "PLA,Polymaker,Jade White,e8e8e8ff,1000,not-a-number\n"

        preview = await async_client.post("/api/v1/inventory/spools/import?dry_run=true", files=_upload(csv_text))
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["error_count"] == 1
        assert body["rows"][0]["reason"] == "id must be a whole number (got 'not-a-number')"

    async def test_export_then_import_into_an_empty_inventory_keeps_the_ids(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        db_session.add_all(
            [
                Spool(material="PLA", brand="Polymaker", color_name="Jade White", rgba="e8e8e8ff", label_weight=1000),
                Spool(material="PETG", brand="Polymaker", color_name="Solid Black", rgba="000000ff", label_weight=1000),
            ]
        )
        await db_session.commit()
        original = sorted((await db_session.scalars(select(Spool.id))).all())

        exported = await async_client.get("/api/v1/inventory/spools/export")
        assert exported.status_code == 200, exported.text
        csv_text = exported.text

        for spool in (await db_session.scalars(select(Spool))).all():
            await db_session.delete(spool)
        await db_session.commit()

        imported = await async_client.post("/api/v1/inventory/spools/import", files=_upload(csv_text))
        assert imported.status_code == 200, imported.text
        assert imported.json()["created"] == 2
        assert sorted((await db_session.scalars(select(Spool.id))).all()) == original

    async def test_an_id_beyond_the_column_range_is_a_row_error(self, async_client: AsyncClient):
        """A value the database cannot store must fail this row, not the import."""
        response = await async_client.post(
            "/api/v1/inventory/spools/import",
            files=_upload(_ID_HEADER + _row(2**31) + _row(4243, colour="Solid Black")),
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["created"], body["errors"]) == (1, 1)

    async def test_a_generated_id_never_consumes_an_id_the_file_promises(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """Blank ids and explicit ids in one file must both survive."""
        blank_first = "PLA,Polymaker,Jade White,e8e8e8ff,1000,\n"
        response = await async_client.post(
            "/api/v1/inventory/spools/import",
            files=_upload(_ID_HEADER + blank_first + _row(1, colour="Solid Black")),
        )

        assert response.status_code == 200, response.text
        assert response.json()["created"] == 2
        stored = sorted((await db_session.scalars(select(Spool.id))).all())
        assert 1 in stored
        assert len(stored) == 2

    async def test_the_id_column_is_no_longer_an_unknown_column(self, async_client: AsyncClient):
        response = await async_client.post(
            "/api/v1/inventory/spools/import?dry_run=true", files=_upload(_ID_HEADER + _row(9001))
        )
        assert response.status_code == 200, response.text
        warnings = response.json()["warnings"]
        assert not any("unknown columns" in warning.lower() and "id" in warning for warning in warnings), warnings
