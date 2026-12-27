"""Integration tests for Prometheus Metrics API endpoint.

Tests the /api/v1/metrics endpoint for Prometheus scraping.
"""

import pytest
from httpx import AsyncClient

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.printer_manager import printer_manager


def _airduct(*parts: tuple[int, int]) -> dict:
    """The `device.airduct` block for (part id, speed) pairs, ids packed as the firmware sends them."""
    return {"device": {"airduct": {"modeCur": 0, "parts": [{"id": i << 4, "state": s} for i, s in parts]}}}


class TestMetricsAPI:
    """Integration tests for /api/v1/metrics endpoint."""

    # ========================================================================
    # Metrics endpoint access control
    # ========================================================================

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_metrics_disabled_returns_404(self, async_client: AsyncClient):
        """Verify metrics endpoint returns 404 when disabled."""
        # Ensure prometheus is disabled
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": False})

        response = await async_client.get("/api/v1/metrics")

        assert response.status_code == 404
        assert "not enabled" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_metrics_enabled_without_token(self, async_client: AsyncClient):
        """Verify metrics endpoint works when enabled without token."""
        # Enable prometheus without token
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": True, "prometheus_token": ""})

        response = await async_client.get("/api/v1/metrics")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_metrics_with_token_requires_auth(self, async_client: AsyncClient):
        """Verify metrics endpoint requires auth when token is set."""
        # Enable prometheus with token
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": True, "prometheus_token": "secret123"})

        # Request without auth
        response = await async_client.get("/api/v1/metrics")
        assert response.status_code == 401

        # Request with wrong token
        response = await async_client.get("/api/v1/metrics", headers={"Authorization": "Bearer wrongtoken"})
        assert response.status_code == 401

        # Request with correct token
        response = await async_client.get("/api/v1/metrics", headers={"Authorization": "Bearer secret123"})
        assert response.status_code == 200

    # ========================================================================
    # Metrics content validation
    # ========================================================================

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_metrics_format(self, async_client: AsyncClient):
        """Verify metrics are in Prometheus text format."""
        # Enable prometheus
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": True, "prometheus_token": ""})

        response = await async_client.get("/api/v1/metrics")

        assert response.status_code == 200
        content = response.text

        # Check for Prometheus format markers
        assert "# HELP" in content
        assert "# TYPE" in content

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_metrics_contains_expected_metrics(self, async_client: AsyncClient):
        """Verify expected metrics are present."""
        # Enable prometheus
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": True, "prometheus_token": ""})

        response = await async_client.get("/api/v1/metrics")

        assert response.status_code == 200
        content = response.text

        # Check for key metrics
        assert "bambuddy_printers_connected" in content
        assert "bambuddy_printers_total" in content
        assert "bambuddy_prints_total" in content
        assert "bambuddy_filament_used_grams" in content
        assert "bambuddy_print_time_seconds" in content
        assert "bambuddy_queue_pending" in content

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_metrics_printer_metrics_when_no_printers(self, async_client: AsyncClient):
        """Verify printer metrics work when no printers configured."""
        # Enable prometheus
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": True, "prometheus_token": ""})

        response = await async_client.get("/api/v1/metrics")

        assert response.status_code == 200
        content = response.text

        # Should still have system metrics
        assert "bambuddy_printers_total" in content
        assert "bambuddy_printers_connected" in content

    # ========================================================================
    # Fan speeds (#4134)
    # ========================================================================

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        ("model", "report", "expected"),
        [
            pytest.param(
                "X2D",
                {
                    "cooling_fan_speed": "0",
                    "big_fan1_speed": "6",
                    "big_fan2_speed": "2",
                    **_airduct((1, 0), (2, 40), (3, 10), (10, 80)),
                },
                {"part": "0.0", "aux": "40.0", "aux2": "80.0", "chamber": "13.0"},
                id="x2d-all-fans",
            ),
            pytest.param(
                "P2S",
                {
                    "cooling_fan_speed": "15",
                    "big_fan1_speed": "3",
                    "big_fan2_speed": "0",
                    **_airduct((1, 100), (2, 20)),
                },
                {"part": "100.0", "aux": "20.0"},
                id="p2s-without-the-add-on-kits",
            ),
            pytest.param(
                "X1C",
                {"cooling_fan_speed": "15", "big_fan1_speed": "0", "big_fan2_speed": "9"},
                {"part": "100.0", "aux": "0.0", "chamber": "60.0"},
                id="x1c-built-in-chamber-fan",
            ),
            pytest.param(
                "A1",
                {"cooling_fan_speed": "15", "big_fan1_speed": "0", "big_fan2_speed": "0"},
                {"part": "100.0", "aux": "0.0"},
                id="a1-has-no-chamber-fan",
            ),
            pytest.param("X1C", {"bed_temper": 60.0}, {}, id="no-fans-reported"),
        ],
    )
    async def test_fan_speeds(
        self, async_client: AsyncClient, printer_factory, monkeypatch, model: str, report: dict, expected: dict
    ):
        """One sample per fan the printer has, from the speeds in its MQTT report."""
        printer = await printer_factory(name="Fans", model=model)
        client = BambuMQTTClient(
            ip_address=printer.ip_address, serial_number=printer.serial_number, access_code="12345678", model=model
        )
        client._process_message({"print": report})
        monkeypatch.setitem(printer_manager._clients, printer.id, client)
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": True, "prometheus_token": ""})

        response = await async_client.get("/api/v1/metrics")

        assert response.status_code == 200
        labels = f'printer_id="{printer.id}",printer_name="Fans",serial="{printer.serial_number}"'
        samples = [line for line in response.text.splitlines() if line.startswith("bambuddy_fan_speed_percent{")]
        assert sorted(samples) == sorted(
            f'bambuddy_fan_speed_percent{{{labels},fan="{fan}"}} {speed}' for fan, speed in expected.items()
        )

    # ========================================================================
    # Settings persistence
    # ========================================================================

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_prometheus_settings_persist(self, async_client: AsyncClient):
        """Verify prometheus settings are saved correctly."""
        # Update settings
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": True, "prometheus_token": "mytoken"})

        # Read back settings
        response = await async_client.get("/api/v1/settings/")
        settings = response.json()

        assert settings["prometheus_enabled"] is True
        assert settings["prometheus_token"] == "********"  # write-only

        # Disable and verify
        await async_client.put("/api/v1/settings/", json={"prometheus_enabled": False})
        response = await async_client.get("/api/v1/settings/")
        settings = response.json()

        assert settings["prometheus_enabled"] is False
