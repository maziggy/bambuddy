"""Integration tests for Discovery API endpoints.

Tests the full request/response cycle for /api/v1/discovery/ endpoints.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient


class TestDiscoveryAPI:
    """Integration tests for /api/v1/discovery/ endpoints."""

    @pytest.fixture(autouse=True)
    def mock_subnet_probes(self, monkeypatch):
        from backend.app.services.discovery import SubnetScanner

        monkeypatch.setattr(SubnetScanner, "_probe_host", AsyncMock())

    # ========================================================================
    # Info endpoint
    # ========================================================================

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_discovery_info(self, async_client: AsyncClient):
        """Verify discovery info endpoint returns expected fields."""
        response = await async_client.get("/api/v1/discovery/info")

        assert response.status_code == 200
        data = response.json()
        assert "is_docker" in data
        assert "ssdp_running" in data
        assert "scan_running" in data
        assert "subnets" in data
        assert isinstance(data["is_docker"], bool)
        assert isinstance(data["ssdp_running"], bool)
        assert isinstance(data["scan_running"], bool)
        assert isinstance(data["subnets"], list)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_discovery_info_subnets_are_cidr(self, async_client: AsyncClient):
        """Verify subnets are valid CIDR notation strings."""
        response = await async_client.get("/api/v1/discovery/info")

        assert response.status_code == 200
        data = response.json()
        for subnet in data["subnets"]:
            assert isinstance(subnet, str)
            # Should contain a slash for CIDR notation
            assert "/" in subnet, f"Subnet {subnet} is not in CIDR notation"

    # ========================================================================
    # SSDP Discovery endpoints
    # ========================================================================

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_discovery_status(self, async_client: AsyncClient):
        """Verify SSDP discovery status endpoint works."""
        response = await async_client.get("/api/v1/discovery/status")

        assert response.status_code == 200
        data = response.json()
        assert "running" in data
        assert isinstance(data["running"], bool)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_start_discovery(self, async_client: AsyncClient):
        """Verify SSDP discovery can be started."""
        response = await async_client.post("/api/v1/discovery/start?duration=1.0")

        assert response.status_code == 200
        data = response.json()
        assert "running" in data

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_stop_discovery(self, async_client: AsyncClient):
        """Verify SSDP discovery can be stopped."""
        response = await async_client.post("/api/v1/discovery/stop")

        assert response.status_code == 200
        data = response.json()
        assert "running" in data
        assert data["running"] is False

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_discovered_printers_empty(self, async_client: AsyncClient):
        """Verify empty list when no printers discovered."""
        response = await async_client.get("/api/v1/discovery/printers")

        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)

    # ========================================================================
    # Subnet scanning endpoints
    # ========================================================================

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_start_subnet_scan(self, async_client: AsyncClient):
        """Verify subnet scan can be started."""
        response = await async_client.post(
            "/api/v1/discovery/scan",
            json={"subnet": "192.168.1.0/30", "timeout": 0.1},  # Small subnet for testing
        )

        assert response.status_code == 200
        data = response.json()
        assert "running" in data
        assert "scanned" in data
        assert "total" in data

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_scan_status(self, async_client: AsyncClient):
        """Verify subnet scan status endpoint works."""
        response = await async_client.get("/api/v1/discovery/scan/status")

        assert response.status_code == 200
        data = response.json()
        assert "running" in data
        assert "scanned" in data
        assert "total" in data

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_stop_subnet_scan(self, async_client: AsyncClient):
        """Verify subnet scan can be stopped."""
        response = await async_client.post("/api/v1/discovery/scan/stop")

        assert response.status_code == 200
        data = response.json()
        assert "running" in data

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_subnet_scan_invalid_subnet(self, async_client: AsyncClient):
        """Verify invalid subnet format is rejected."""
        response = await async_client.post("/api/v1/discovery/scan", json={"subnet": "invalid-subnet", "timeout": 1.0})

        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        "subnet",
        [
            "8.8.8.0/24",  # public DNS range
            "203.0.113.0/24",  # public documentation range
            "0.0.0.0/0",  # the whole internet
            "169.254.0.0/16",  # link-local / cloud metadata segment
            "169.254.169.0/24",  # IMDS neighbourhood
            "127.0.0.0/8",  # loopback
            "::1/128",  # IPv6 loopback
            "fe80::/10",  # IPv6 link-local
            "2001:db8::/32",  # public IPv6 documentation range
            "fd00:ec2::/64",  # ULA range containing the AWS IMDS IPv6 endpoint
        ],
    )
    async def test_subnet_scan_rejects_non_private_ranges(self, async_client: AsyncClient, subnet):
        """Subnet scans must not become a general-purpose network scanner (#604)."""
        response = await async_client.post("/api/v1/discovery/scan", json={"subnet": subnet, "timeout": 0.1})
        assert response.status_code == 400
        assert (
            "private LAN" in response.json()["detail"]
            or "loopback" in response.json()["detail"]
            or "metadata" in response.json()["detail"]
        )

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize("subnet", ["10.0.0.0/24", "172.16.0.0/24", "192.168.1.0/30", "fd12::/64"])
    async def test_subnet_scan_accepts_private_ranges(self, async_client: AsyncClient, subnet):
        """RFC1918 and ULA ranges remain scannable for LAN printer discovery."""
        response = await async_client.post("/api/v1/discovery/scan", json={"subnet": subnet, "timeout": 0.1})
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_subnet_scanner_bounds_address_iteration(monkeypatch):
    from backend.app.services import discovery

    scanner = discovery.SubnetScanner()
    probe = AsyncMock()
    monkeypatch.setattr(scanner, "_probe_host", probe)

    def test_hosts():
        for index in range(scanner.MAX_HOSTS):
            yield f"fixture-host-{index}"
        pytest.fail("The scanner iterated past the host limit")

    monkeypatch.setattr(discovery, "validate_scan_subnet", lambda _: SimpleNamespace(hosts=test_hosts))
    await scanner.scan_subnet("fixture")
    assert scanner.progress == (scanner.MAX_HOSTS, scanner.MAX_HOSTS)
    assert probe.await_count == scanner.MAX_HOSTS


class TestScanSubnetPolicy:
    """Unit tests for validate_scan_subnet (#604)."""

    def test_public_cidr_rejected(self):
        from backend.app.services.discovery import validate_scan_subnet

        with pytest.raises(ValueError, match="private LAN"):
            validate_scan_subnet("8.8.8.0/24")

    def test_metadata_ipv6_in_ula_rejected(self):
        from backend.app.services.discovery import validate_scan_subnet

        with pytest.raises(ValueError, match="metadata"):
            validate_scan_subnet("fd00:ec2::/64")

    def test_rfc1918_accepted(self):
        from backend.app.services.discovery import validate_scan_subnet

        assert str(validate_scan_subnet("192.168.1.5/24")) == "192.168.1.0/24"


class TestDiscoveryService:
    """Unit tests for discovery service functionality."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_docker_detection_fields(self, async_client: AsyncClient):
        """Verify Docker detection returns consistent response."""
        # Call multiple times to ensure consistency
        response1 = await async_client.get("/api/v1/discovery/info")
        response2 = await async_client.get("/api/v1/discovery/info")

        assert response1.status_code == 200
        assert response2.status_code == 200
        assert response1.json()["is_docker"] == response2.json()["is_docker"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_subnets_consistent_across_calls(self, async_client: AsyncClient):
        """Verify subnet detection returns consistent results."""
        response1 = await async_client.get("/api/v1/discovery/info")
        response2 = await async_client.get("/api/v1/discovery/info")

        assert response1.status_code == 200
        assert response2.status_code == 200
        assert response1.json()["subnets"] == response2.json()["subnets"]
