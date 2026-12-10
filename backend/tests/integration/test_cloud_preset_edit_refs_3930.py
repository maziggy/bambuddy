"""Editing a Bambu Cloud preset keeps what refers to it (#3930).

Bambu Cloud has no update call: Bambuddy deletes the preset and creates it
again, and the copy has a new setting_id. A slicing pipeline and an AMS slot
mapping kept the old id; slicing with the pipeline then failed ("Please check
specified resource exist or not") or, once the cached preset list expired,
the Slice dialog swapped in another filament.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.api.routes import slicer_presets
from backend.app.models.filament_profile_default import FilamentProfileDefault, FilamentProfileDefaultPreset
from backend.app.models.settings import Settings
from backend.app.models.slicer_pipeline import SlicerPipeline
from backend.app.models.slot_preset import SlotPresetMapping
from backend.app.models.spool import Spool
from backend.app.models.spool_filament_preset import SpoolFilamentPreset, SpoolmanFilamentPreset
from backend.app.services.bambu_cloud import BambuCloudError, BambuCloudService, BambuCloudUpdateFailed

OLD = "PFUSc11f3ef305611e"
NEW = "PFUS45c99648b38851"


def _cloud(update: AsyncMock) -> MagicMock:
    cloud = MagicMock()
    cloud.is_authenticated = True
    cloud.update_setting = update
    cloud.delete_setting = AsyncMock(return_value={"success": True})
    cloud.close = AsyncMock()
    return cloud


async def _pipeline(db, *, printer=("cloud", "PPUS1"), process=("cloud", "PPUS2"), filaments=()):
    pipeline = SlicerPipeline(
        name="p",
        printer_preset_source=printer[0],
        printer_preset_id=printer[1],
        process_preset_source=process[0],
        process_preset_id=process[1],
        filament_presets_json=json.dumps([{"source": s, "id": i} for s, i in filaments]),
    )
    db.add(pipeline)
    await db.commit()
    return pipeline.id


async def _reload(db, model, row_id):
    db.expire_all()
    return (await db.execute(select(model).where(model.id == row_id))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.integration
class TestReferencesFollowTheEdit:
    async def test_a_pipeline_follows_the_new_id(self, async_client: AsyncClient, db_session):
        pipeline_id = await _pipeline(
            db_session,
            printer=("cloud", OLD),
            process=("cloud", OLD),
            filaments=[("cloud", "PFUSother"), ("cloud", OLD), ("local", "7")],
        )
        update = AsyncMock(return_value={"setting_id": NEW, "name": "TEST - Cloud Reference"})

        with patch(
            "backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "TEST - Cloud Reference"})

        assert response.status_code == 200, response.text
        pipeline = await _reload(db_session, SlicerPipeline, pipeline_id)
        assert (pipeline.printer_preset_id, pipeline.process_preset_id) == (NEW, NEW)
        assert json.loads(pipeline.filament_presets_json) == [
            {"source": "cloud", "id": "PFUSother"},
            {"source": "cloud", "id": NEW},
            {"source": "local", "id": "7"},
        ]

    async def test_only_cloud_references_move(self, async_client: AsyncClient, db_session):
        """A local or Orca Cloud preset with the same id string is another preset."""
        pipeline_id = await _pipeline(
            db_session,
            printer=("local", OLD),
            process=("orca_cloud", OLD),
            filaments=[("local", OLD), ("orca_cloud", OLD)],
        )
        update = AsyncMock(return_value={"setting_id": NEW})

        with patch(
            "backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "N"})

        assert response.status_code == 200, response.text
        pipeline = await _reload(db_session, SlicerPipeline, pipeline_id)
        assert (pipeline.printer_preset_id, pipeline.process_preset_id) == (OLD, OLD)
        assert [ref["id"] for ref in json.loads(pipeline.filament_presets_json)] == [OLD, OLD]

    async def test_an_ams_slot_mapping_follows_with_the_new_name(
        self, async_client: AsyncClient, db_session, printer_factory
    ):
        printer = await printer_factory()
        cloud_slot = SlotPresetMapping(
            printer_id=printer.id, ams_id=0, tray_id=0, preset_id=OLD, preset_name="Old", preset_source="cloud"
        )
        local_slot = SlotPresetMapping(
            printer_id=printer.id, ams_id=0, tray_id=1, preset_id=OLD, preset_name="Local", preset_source="local"
        )
        db_session.add_all([cloud_slot, local_slot])
        await db_session.commit()
        cloud_slot_id, local_slot_id = cloud_slot.id, local_slot.id
        update = AsyncMock(return_value={"setting_id": NEW, "name": "Renamed"})

        with patch(
            "backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "Renamed"})

        assert response.status_code == 200, response.text
        result = await db_session.execute(
            select(SlotPresetMapping.id, SlotPresetMapping.preset_id, SlotPresetMapping.preset_name)
        )
        rows = {row_id: (preset_id, name) for row_id, preset_id, name in result.tuples()}
        assert rows[cloud_slot_id] == (NEW, "Renamed")
        assert rows[local_slot_id] == (OLD, "Local")

    async def test_a_refused_edit_moves_them_to_the_restored_copy(self, async_client: AsyncClient, db_session):
        pipeline_id = await _pipeline(db_session, filaments=[("cloud", OLD)])
        update = AsyncMock(side_effect=BambuCloudUpdateFailed("refused, restored", restored_setting_id="PFUSrestored"))

        with patch(
            "backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "N"})

        assert response.status_code == 502
        assert "restored" in response.text
        pipeline = await _reload(db_session, SlicerPipeline, pipeline_id)
        assert json.loads(pipeline.filament_presets_json) == [{"source": "cloud", "id": "PFUSrestored"}]

    async def test_a_failure_before_the_delete_moves_nothing(self, async_client: AsyncClient, db_session):
        pipeline_id = await _pipeline(db_session, filaments=[("cloud", OLD)])
        update = AsyncMock(side_effect=BambuCloudError("Request failed: unreachable"))

        with patch(
            "backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "N"})

        assert response.status_code == 502
        pipeline = await _reload(db_session, SlicerPipeline, pipeline_id)
        assert json.loads(pipeline.filament_presets_json) == [{"source": "cloud", "id": OLD}]


@pytest.mark.asyncio
@pytest.mark.integration
class TestSpoolsAndDefaultsFollow:
    async def test_spools_and_profile_defaults_follow_the_new_id(self, async_client: AsyncClient, db_session):
        spool = Spool(material="PLA", label_weight=1000, weight_used=0, slicer_filament=OLD, slicer_filament_name="Old")
        other = Spool(
            material="PLA",
            label_weight=1000,
            weight_used=0,
            slicer_filament="GFL99",
            slicer_filament_name="Generic PLA",
        )
        db_session.add_all([spool, other])
        await db_session.flush()
        default = FilamentProfileDefault(match_key="k", material="PLA", slicer_filament=OLD, slicer_filament_name="Old")
        db_session.add(default)
        await db_session.flush()
        db_session.add_all(
            [
                SpoolFilamentPreset(
                    spool_id=spool.id, printer_model="X1C", slicer_filament=OLD, slicer_filament_name="Old"
                ),
                SpoolmanFilamentPreset(
                    spoolman_spool_id=5, printer_model="X1C", slicer_filament=OLD, slicer_filament_name="Old"
                ),
                FilamentProfileDefaultPreset(
                    profile_default_id=default.id, printer_model="X1C", slicer_filament=OLD, slicer_filament_name="Old"
                ),
            ]
        )
        await db_session.commit()
        update = AsyncMock(return_value={"setting_id": NEW, "name": "Renamed"})

        with patch(
            "backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "Renamed"})

        assert response.status_code == 200, response.text
        for model in (
            Spool,
            SpoolFilamentPreset,
            SpoolmanFilamentPreset,
            FilamentProfileDefault,
            FilamentProfileDefaultPreset,
        ):
            rows = (await db_session.execute(select(model.slicer_filament, model.slicer_filament_name))).tuples().all()
            assert (NEW, "Renamed") in rows, model.__name__
            assert all(preset != OLD for preset, _ in rows), model.__name__
        spools = (await db_session.execute(select(Spool.slicer_filament, Spool.slicer_filament_name))).tuples().all()
        assert ("GFL99", "Generic PLA") in spools

    async def test_a_long_name_is_cut_to_the_column(self, async_client: AsyncClient, db_session):
        """Spool.slicer_filament_name holds 100 characters; Postgres refuses more."""
        db_session.add(Spool(material="PLA", label_weight=1000, weight_used=0, slicer_filament=OLD))
        await db_session.commit()
        name = "N" * 150
        update = AsyncMock(return_value={"setting_id": NEW, "name": name})

        with patch(
            "backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": name})

        assert response.status_code == 200, response.text
        row = (await db_session.execute(select(Spool.slicer_filament, Spool.slicer_filament_name))).one()
        assert tuple(row) == (NEW, "N" * 100)


def _spoolman(spools: list[dict]) -> MagicMock:
    client = MagicMock()
    client.get_all_spools = AsyncMock(return_value=spools)
    client.ensure_extra_field = AsyncMock()
    client.merge_spool_extra = AsyncMock()
    return client


@pytest.mark.asyncio
@pytest.mark.integration
class TestSpoolmanSpoolsFollow:
    async def test_spoolman_spools_with_the_old_id_are_patched(self, async_client: AsyncClient, db_session):
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        await db_session.commit()
        client = _spoolman(
            [
                {"id": 1, "extra": {"bambu_slicer_filament": json.dumps(OLD)}},
                {"id": 2, "extra": {"bambu_slicer_filament": json.dumps("GFL99")}},
                {"id": 3, "extra": {}},
            ]
        )
        update = AsyncMock(return_value={"setting_id": NEW, "name": "Renamed"})

        with (
            patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))),
            patch("backend.app.api.routes.spoolman_inventory._get_client", AsyncMock(return_value=client)),
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "Renamed"})

        assert response.status_code == 200, response.text
        client.merge_spool_extra.assert_awaited_once_with(
            1,
            {"bambu_slicer_filament": json.dumps(NEW), "bambu_slicer_filament_name": json.dumps("Renamed")},
        )

    async def test_nothing_is_sent_to_spoolman_when_it_is_off(self, async_client: AsyncClient):
        get_client = AsyncMock()
        update = AsyncMock(return_value={"setting_id": NEW})

        with (
            patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))),
            patch("backend.app.api.routes.spoolman_inventory._get_client", get_client),
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "N"})

        assert response.status_code == 200, response.text
        get_client.assert_not_awaited()

    async def test_spoolman_down_does_not_fail_the_edit(self, async_client: AsyncClient, db_session):
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        await db_session.commit()
        pipeline_id = await _pipeline(db_session, filaments=[("cloud", OLD)])
        client = _spoolman([])
        client.get_all_spools = AsyncMock(side_effect=RuntimeError("Spoolman unreachable"))
        update = AsyncMock(return_value={"setting_id": NEW})

        with (
            patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=_cloud(update))),
            patch("backend.app.api.routes.spoolman_inventory._get_client", AsyncMock(return_value=client)),
        ):
            response = await async_client.put(f"/api/v1/cloud/settings/{OLD}", json={"name": "N"})

        assert response.status_code == 200, response.text
        pipeline = await _reload(db_session, SlicerPipeline, pipeline_id)
        assert json.loads(pipeline.filament_presets_json) == [{"source": "cloud", "id": NEW}]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("method", "path", "body", "call", "result"),
    [
        ("PUT", f"/api/v1/cloud/settings/{OLD}", {"name": "N"}, "update_setting", {"setting_id": NEW}),
        ("DELETE", f"/api/v1/cloud/settings/{OLD}", None, "delete_setting", {"success": True, "message": "ok"}),
        (
            "POST",
            "/api/v1/cloud/settings",
            {"type": "filament", "name": "N", "base_id": "GFSA00"},
            "create_setting",
            {"setting_id": NEW},
        ),
    ],
)
async def test_a_change_drops_the_cached_preset_lists(async_client: AsyncClient, method, path, body, call, result):
    """A cached list would offer the deleted id to the Slice dialog for five minutes."""
    slicer_presets._cloud_cache[(1, "token")] = (0.0, {})
    cloud = _cloud(AsyncMock())
    setattr(cloud, call, AsyncMock(return_value=result))

    with patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=AsyncMock(return_value=cloud)):
        response = await async_client.request(method, path, json=body)

    assert response.status_code == 200, response.text
    assert slicer_presets._cloud_cache == {}


def _service(handler):
    service = BambuCloudService()
    service._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service.access_token = "token"
    return service


DETAIL = {
    "setting_id": OLD,
    "name": "TEST - Cloud Reference",
    "type": "filament",
    "version": "2.0.0.0",
    "base_id": "GFSL96",
    "setting": {"filament_settings_id": '"TEST - Cloud Reference"', "textured_plate_temp": ["60"]},
}


@pytest.mark.asyncio
class TestUpdateSettingRestores:
    async def test_a_refused_copy_restores_the_old_preset(self):
        posted: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json=DETAIL)
            if request.method == "DELETE":
                return httpx.Response(200, json={})
            posted.append(json.loads(request.content))
            if len(posted) == 1:
                return httpx.Response(400, json={"message": "invalid setting"})
            return httpx.Response(200, json={"setting_id": "PFUSrestored"})

        service = _service(handler)
        try:
            with pytest.raises(BambuCloudUpdateFailed) as raised:
                await service.update_setting(OLD, setting={"textured_plate_temp": ["65"]})
        finally:
            await service.close()

        assert raised.value.restored_setting_id == "PFUSrestored"
        assert "previous version was restored" in str(raised.value)
        # The restore is the preset as it was read before the delete.
        assert posted[1]["setting"] == DETAIL["setting"]
        assert posted[1]["name"] == "TEST - Cloud Reference"
        assert posted[1]["base_id"] == "GFSL96"

    async def test_a_failed_restore_says_so(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json=DETAIL)
            if request.method == "DELETE":
                return httpx.Response(200, json={})
            return httpx.Response(500, json={"message": "server error"})

        service = _service(handler)
        try:
            with pytest.raises(BambuCloudUpdateFailed) as raised:
                await service.update_setting(OLD, setting={"textured_plate_temp": ["65"]})
        finally:
            await service.close()

        assert raised.value.restored_setting_id is None
        assert "could not be restored" in str(raised.value)

    async def test_a_saved_copy_reports_its_id_and_name(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json=DETAIL)
            if request.method == "DELETE":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"setting_id": NEW})

        service = _service(handler)
        try:
            data = await service.update_setting(OLD, setting=dict(DETAIL["setting"]))
        finally:
            await service.close()

        assert data["setting_id"] == NEW
        assert data["name"] == "TEST - Cloud Reference"
