import json
import zipfile
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from backend.app.api.routes.library import _run_slicer_with_fallback
from backend.app.schemas.slicer import MixedRecipeEdit, SliceRequest
from backend.app.services.slicer_api import SliceResult
from backend.app.services.slicer_mixed_recipes import (
    MixedRecipeError,
    mixed_recipe_metadata,
    prepare_mixed_recipe_slice,
    verify_mixed_recipe_slice,
)


@pytest.fixture
def project():
    return {
        "filament_is_mixed": ["0", "0", "1", "1"],
        "filament_mixed_components": ["", "", "2,1", "1,2"],
        "filament_mixed_sublayer_ratios": ["", "", "0.4000,0.6000", "0.5000,0.5000"],
        "filament_mixed_gradient": ["0", "0", "0", "1"],
        "filament_mixed_gradient_range": ["", "", "", "0.2000,0.9000"],
        "filament_colour": ["#101010", "#afafaf", "#858585", "#909090"],
        "filament_type": ["PLA", "PLA", "PLA", "PLA"],
    }


def _package(project):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(project))
        archive.writestr("Metadata/model_settings.config", "<config><object id='1'/></config>")
    return buffer.getvalue()


def _metadata(content):
    with zipfile.ZipFile(BytesIO(content)) as archive:
        return mixed_recipe_metadata(archive)


def test_edit_recipes_without_changing_physical_slots_or_source(project):
    original = _package(project)
    edited, expected = prepare_mixed_recipe_slice(
        original,
        [
            MixedRecipeEdit(slot_id=3, ratios=[2500, 7500]),
            MixedRecipeEdit(slot_id=4, gradient_range=(100, 9900)),
        ],
    )

    recipes = _metadata(edited)["mixed_recipes"]
    assert recipes == [
        {"slot_id": 3, "components": (2, 1), "ratios": (2500, 7500), "gradient_range": None},
        {
            "slot_id": 4,
            "components": (1, 2),
            "ratios": (5000, 5000),
            "gradient_range": (100, 9900),
        },
    ]
    with zipfile.ZipFile(BytesIO(edited)) as archive:
        assert archive.read("Metadata/model_settings.config") == b"<config><object id='1'/></config>"
        settings = json.loads(archive.read("Metadata/project_settings.config"))
    assert settings == {
        **project,
        "filament_mixed_sublayer_ratios": ["", "", "0.2500,0.7500", "0.5000,0.5000"],
        "filament_mixed_gradient_range": ["", "", "", "0.0100,0.9900"],
    }
    assert _metadata(original)["mixed_recipes"][0]["ratios"] == (4000, 6000)
    verify_mixed_recipe_slice(edited, expected)
    with pytest.raises(MixedRecipeError, match="did not preserve"):
        verify_mixed_recipe_slice(original, expected)


@pytest.mark.parametrize(
    ("slot_id", "changes"),
    [(1, {"ratios": [2500, 7500]}), (3, {"ratios": [1000, 2000, 7000]}), (4, {"ratios": [2500, 7500]})],
)
def test_only_existing_recipe_in_its_original_mode_can_be_edited(project, slot_id, changes):
    with pytest.raises(MixedRecipeError):
        prepare_mixed_recipe_slice(_package(project), [MixedRecipeEdit(slot_id=slot_id, **changes)])


def test_detects_invalid_recipes_and_keeps_regular_projects_unchanged(project):
    assert _metadata(_package({"filament_is_mixed": ["0", "0"]})) == {}
    project["filament_mixed_components"][2] = "1,3"
    assert _metadata(_package(project)) == {"mixed_recipe_error": True}


def test_request_requires_embedded_profiles_and_rejects_duplicate_edits():
    edit = {"slot_id": 3, "ratios": [2500, 7500]}
    with pytest.raises(ValidationError, match="embedded project profiles"):
        SliceRequest.model_validate({"mixed_recipe_edits": [edit]})
    with pytest.raises(ValidationError, match="at most one edit"):
        SliceRequest.model_validate({"use_embedded_settings": True, "mixed_recipe_edits": [edit, edit]})
    with pytest.raises(ValidationError, match="total 100 percent"):
        MixedRecipeEdit(slot_id=3, ratios=[2500, 7000])


@pytest.mark.asyncio
@pytest.mark.parametrize("preserves_recipes", [True, False])
async def test_slicer_receives_edit_and_rejects_a_mismatched_export(monkeypatch, project, preserves_recipes):
    from backend.app.api.routes import settings
    from backend.app.services import slicer_api

    original = _package(project)
    original_ratios = (4000, 6000)

    async def get_setting(_db, key):
        return {"preferred_slicer": "bambu_studio", "bambu_studio_api_url": "http://sidecar:3000"}.get(key)

    async def slice_project(**kwargs):
        assert kwargs["export_3mf"] is True
        edited = kwargs["model_bytes"]
        assert _metadata(edited)["mixed_recipes"][0]["ratios"] == (2500, 7500)
        return SliceResult(
            content=edited if preserves_recipes else original,
            print_time_seconds=600,
            filament_used_g=12.0,
            filament_used_mm=4000.0,
        )

    service = MagicMock(slice_without_profiles=AsyncMock(side_effect=slice_project), close=AsyncMock())
    monkeypatch.setattr(settings, "get_setting", get_setting)
    monkeypatch.setattr(slicer_api, "SlicerApiService", lambda *args: service)
    options = {
        "model_bytes": original,
        "model_filename": "mix.3mf",
        "request": SliceRequest(
            use_embedded_settings=True,
            export_3mf=True,
            mixed_recipe_edits=[MixedRecipeEdit(slot_id=3, ratios=[2500, 7500])],
        ),
        "current_user_id": None,
    }
    if preserves_recipes:
        _, used_embedded = await _run_slicer_with_fallback(MagicMock(), **options)
        assert used_embedded
    else:
        with pytest.raises(HTTPException) as exc_info:
            await _run_slicer_with_fallback(MagicMock(), **options)
        assert exc_info.value.status_code == 422
    service.slice_without_profiles.assert_awaited_once()
    service.slice_with_profiles.assert_not_called()
    assert _metadata(original)["mixed_recipes"][0]["ratios"] == original_ratios
