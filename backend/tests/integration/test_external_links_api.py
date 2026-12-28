"""Integration tests for External Links API endpoints."""

import pytest
from httpx import AsyncClient


class TestExternalLinksAPI:
    """Integration tests for /api/v1/external-links endpoints."""

    @pytest.fixture
    async def link_factory(self, db_session):
        """Factory to create test external links."""
        _counter = [0]

        async def _create_link(**kwargs):
            from backend.app.models.external_link import ExternalLink

            _counter[0] += 1
            counter = _counter[0]

            defaults = {
                "name": f"Test Link {counter}",
                "url": f"https://example.com/{counter}",
                "icon": "Link",
                "sort_order": counter,
            }
            defaults.update(kwargs)

            link = ExternalLink(**defaults)
            db_session.add(link)
            await db_session.commit()
            await db_session.refresh(link)
            return link

        return _create_link

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_external_links_empty(self, async_client: AsyncClient):
        """Verify empty list when no links exist."""
        response = await async_client.get("/api/v1/external-links/")
        assert response.status_code == 200
        assert isinstance(response.json(), list)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_list_external_links_with_data(self, async_client: AsyncClient, link_factory, db_session):
        """Verify list returns existing links."""
        await link_factory(name="My Link")
        response = await async_client.get("/api/v1/external-links/")
        assert response.status_code == 200
        data = response.json()
        assert any(link["name"] == "My Link" for link in data)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_external_link(self, async_client: AsyncClient):
        """Verify external link can be created."""
        data = {
            "name": "New Link",
            "url": "https://new-link.example.com",
            "icon": "ExternalLink",
        }
        response = await async_client.post("/api/v1/external-links/", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["name"] == "New Link"
        assert result["url"] == "https://new-link.example.com"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_external_link(self, async_client: AsyncClient, link_factory, db_session):
        """Verify single link can be retrieved."""
        link = await link_factory(name="Get Test Link")
        response = await async_client.get(f"/api/v1/external-links/{link.id}")
        assert response.status_code == 200
        assert response.json()["name"] == "Get Test Link"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_external_link_not_found(self, async_client: AsyncClient):
        """Verify 404 for non-existent link."""
        response = await async_client.get("/api/v1/external-links/9999")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_update_external_link(self, async_client: AsyncClient, link_factory, db_session):
        """Verify link can be updated."""
        link = await link_factory(name="Original")
        response = await async_client.patch(
            f"/api/v1/external-links/{link.id}", json={"name": "Updated", "url": "https://updated.example.com"}
        )
        assert response.status_code == 200
        result = response.json()
        assert result["name"] == "Updated"
        assert result["url"] == "https://updated.example.com"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_external_link(self, async_client: AsyncClient, link_factory, db_session):
        """Verify link can be deleted."""
        link = await link_factory()
        response = await async_client.delete(f"/api/v1/external-links/{link.id}")
        assert response.status_code == 200
        # Verify deleted
        response = await async_client.get(f"/api/v1/external-links/{link.id}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_reorder_external_links(self, async_client: AsyncClient, link_factory, db_session):
        """Verify links can be reordered."""
        link1 = await link_factory(name="Link 1")
        link2 = await link_factory(name="Link 2")
        link3 = await link_factory(name="Link 3")

        # Reorder: 3, 1, 2
        response = await async_client.put(
            "/api/v1/external-links/reorder", json={"ids": [link3.id, link1.id, link2.id]}
        )
        assert response.status_code == 200
        data = response.json()
        # First link should be link3
        assert data[0]["id"] == link3.id
        assert data[0]["sort_order"] == 0


class TestExternalLinksIconAPI:
    """Tests for external link icon upload/delete."""

    @pytest.fixture
    async def link_factory(self, db_session):
        """Factory to create test external links."""

        async def _create_link(**kwargs):
            from backend.app.models.external_link import ExternalLink

            defaults = {
                "name": "Icon Test Link",
                "url": "https://example.com",
                "icon": "Link",
                "sort_order": 0,
            }
            defaults.update(kwargs)

            link = ExternalLink(**defaults)
            db_session.add(link)
            await db_session.commit()
            await db_session.refresh(link)
            return link

        return _create_link

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_icon_not_set(self, async_client: AsyncClient, link_factory, db_session):
        """Verify 404 when no custom icon is set."""
        link = await link_factory()
        response = await async_client.get(f"/api/v1/external-links/{link.id}/icon")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_icon_when_none(self, async_client: AsyncClient, link_factory, db_session):
        """Verify deleting non-existent icon succeeds silently."""
        link = await link_factory()
        response = await async_client.delete(f"/api/v1/external-links/{link.id}/icon")
        assert response.status_code == 200


class TestExternalLinksIconUploadSecurity:
    """Security tests for the icon upload (upload caps + content sniffing)."""

    @pytest.fixture
    async def link_factory(self, db_session):
        async def _create_link(**kwargs):
            from backend.app.models.external_link import ExternalLink

            defaults = {"name": "Icon Sec Link", "url": "https://example.com", "icon": "Link", "sort_order": 0}
            defaults.update(kwargs)
            link = ExternalLink(**defaults)
            db_session.add(link)
            await db_session.commit()
            await db_session.refresh(link)
            return link

        return _create_link

    @pytest.fixture
    def isolated_icons_dir(self, tmp_path, monkeypatch):
        """Keep icon uploads out of the real data directory."""
        from backend.app.api.routes import external_links

        icons_dir = tmp_path / "icons"
        icons_dir.mkdir()
        monkeypatch.setattr(external_links, "ICONS_DIR", icons_dir)
        return icons_dir

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_png_icon_succeeds(self, async_client: AsyncClient, link_factory, isolated_icons_dir):
        link = await link_factory()
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        response = await async_client.post(
            f"/api/v1/external-links/{link.id}/icon",
            files={"file": ("logo.png", png, "image/png")},
        )
        assert response.status_code == 200
        assert response.json()["custom_icon"].endswith(".png")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_clean_svg_icon_succeeds(self, async_client: AsyncClient, link_factory, isolated_icons_dir):
        link = await link_factory()
        svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            b'<path d="M4 4h16v16H4z" fill="#123456"/></svg>'
        )
        response = await async_client.post(
            f"/api/v1/external-links/{link.id}/icon",
            files={"file": ("logo.svg", svg, "image/svg+xml")},
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        "svg",
        [
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><path d="M0 0"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"><text>x</text></a></svg>',
            # Entity-encoded javascript: must be caught after parsing.
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="&#106;avascript:alert(1)">x</a></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><body onload="alert(1)"/></foreignObject></svg>',
        ],
    )
    async def test_upload_malicious_svg_rejected(
        self, async_client: AsyncClient, link_factory, isolated_icons_dir, svg
    ):
        link = await link_factory()
        response = await async_client.post(
            f"/api/v1/external-links/{link.id}/icon",
            files={"file": ("evil.svg", svg, "image/svg+xml")},
        )
        assert response.status_code == 400
        assert response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_svg_with_broken_xml_rejected(
        self, async_client: AsyncClient, link_factory, isolated_icons_dir
    ):
        link = await link_factory()
        response = await async_client.post(
            f"/api/v1/external-links/{link.id}/icon",
            files={"file": ("broken.svg", b"<svg><path></oops", "image/svg+xml")},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_mismatched_content_rejected(
        self, async_client: AsyncClient, link_factory, isolated_icons_dir
    ):
        """Extension-only allowlist used to accept this; sniffing rejects it."""
        link = await link_factory()
        response = await async_client.post(
            f"/api/v1/external-links/{link.id}/icon",
            files={"file": ("shell.jpg", b"<?php system($_GET['c']); ?>", "image/jpeg")},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_oversized_icon_rejected(
        self, async_client: AsyncClient, link_factory, isolated_icons_dir, monkeypatch
    ):
        from backend.app.api.routes import external_links

        monkeypatch.setattr(external_links, "MAX_ICON_UPLOAD_BYTES", 32)
        link = await link_factory()
        response = await async_client.post(
            f"/api/v1/external-links/{link.id}/icon",
            files={"file": ("big.png", b"\x89PNG\r\n\x1a\n" + b"0" * 128, "image/png")},
        )
        assert response.status_code == 413
