"""GET /cloud/base-presets: what New Preset offers to inherit from (#3982).

Bambu Cloud's preset list no longer returns Bambu's own presets; this route
serves them from the table generated from Bambu Studio, without a cloud call.
"""

import pytest
from httpx import AsyncClient

from backend.app.utils.cloud_base_presets import CLOUD_BASE_PRESETS


class TestBasePresets:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_every_type_comes_from_the_studio_table_without_a_sign_in(self, async_client: AsyncClient):
        response = await async_client.get("/api/v1/cloud/base-presets")

        assert response.status_code == 200
        body = response.json()
        for slot, preset_type in (("filament", "filament"), ("process", "print"), ("printer", "printer")):
            listed = [(p["setting_id"], p["name"]) for p in body[slot]]
            assert listed == list(CLOUD_BASE_PRESETS[preset_type]), slot
            assert {p["type"] for p in body[slot]} == {slot}
            assert not any(p["is_custom"] for p in body[slot])

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_auth_on_needs_a_login(self, async_client: AsyncClient):
        await async_client.post(
            "/api/v1/auth/setup",
            json={"auth_enabled": True, "admin_username": "baseadmin", "admin_password": "AdminPass1!"},
        )

        response = await async_client.get("/api/v1/cloud/base-presets")

        assert response.status_code == 401
