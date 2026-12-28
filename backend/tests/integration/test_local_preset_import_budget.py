"""Security tests for the Orca preset import upload budget."""

import io

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
@pytest.mark.integration
async def test_oversized_preset_import_rejected(async_client: AsyncClient, monkeypatch):
    from backend.app.api.routes import local_presets

    monkeypatch.setattr(local_presets, "MAX_PRESET_IMPORT_BYTES", 16)
    files = {"file": ("presets.json", io.BytesIO(b'{"key": "' + b"x" * 64 + b'"}'), "application/json")}
    response = await async_client.post("/api/v1/local-presets/import", files=files)
    assert response.status_code == 413


@pytest.mark.asyncio
@pytest.mark.integration
async def test_empty_preset_import_still_rejected(async_client: AsyncClient):
    files = {"file": ("presets.json", io.BytesIO(b""), "application/json")}
    response = await async_client.post("/api/v1/local-presets/import", files=files)
    assert response.status_code == 400
