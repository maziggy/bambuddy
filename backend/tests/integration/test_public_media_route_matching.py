"""Security regression tests for public media route matching (#612).

``PUBLIC_API_PATTERNS`` used to be matched against the raw request path with
a substring check (``if pattern in path``). That exempted any FUTURE route
whose path merely contained ``/thumbnail``, ``/cover``, ``/icon``, ``/dl/`` …
from the global JWT check, and any request whose *parameter value*
contained such a pattern.

The middleware now derives, from the live route table, the set of route
templates whose path contains a pattern as whole path SEGMENTS, compiles
each template to a regex (``{param}`` → ``[^/]+``) and matches requests
against those — the public surface is an explicit, auditable list derived
from real routes instead of substring luck.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from backend.app.main import (
    _public_media_route_regexes,
    app,
)
from backend.app.utils.public_media_routes import (
    PUBLIC_API_PATTERNS,
    compile_route_template_regex,
    iter_route_paths,
    template_contains_pattern_segments,
)

# ---------------------------------------------------------------------------
# Unit tests: segment matching + template regex compilation
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("template", "pattern", "expected"),
    [
        # Pattern as full segment(s) matches — with or without tail.
        ("/api/v1/printers/{printer_id}/cover", "/cover", True),
        ("/api/v1/archives/{archive_id}/thumbnail", "/thumbnail", True),
        ("/api/v1/archives/{archive_id}/plate-thumbnail/{plate_index}", "/plate-thumbnail/", True),
        ("/api/v1/archives/{archive_id}/photos/{filename}", "/photos/", True),
        ("/api/v1/printers/{printer_id}/camera/stream", "/camera/stream", True),
        # Trailing-slash patterns require a further segment.
        ("/api/v1/library/files/{file_id}/photos", "/photos/", False),
        ("/api/v1/archives/{archive_id}/dl/{token}/{filename}", "/dl/", True),
        ("/api/v1/archives/{archive_id}/dl", "/dl/", False),
        # Segment must match verbatim — longer segments do NOT match.
        ("/api/v1/projects/{project_id}/cover-image", "/cover", False),
        ("/api/v1/projects/{project_id}/cover-image", "/cover-image", True),
        ("/api/v1/printers/camera/stream-token", "/camera/stream", False),
        ("/api/v1/printers/{printer_id}/camera/stream-info", "/camera/stream", False),
        ("/api/v1/external-links/{link_id}/icon", "/icon", True),
        ("/api/v1/external-links/{link_id}/icon/refresh", "/icon", True),
        # No match at all.
        ("/api/v1/projects/{project_id}", "/thumbnail", False),
        ("/api/v1/printers/{printer_id}", "/camera/stream", False),
    ],
)
def testtemplate_contains_pattern_segments(template: str, pattern: str, expected: bool):
    assert template_contains_pattern_segments(template, pattern) is expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("template", "path", "should_match"),
    [
        ("/api/v1/archives/{archive_id}/thumbnail", "/api/v1/archives/12/thumbnail", True),
        (
            "/api/v1/archives/{archive_id}/project-image/{image_path:path}",
            "/api/v1/archives/1/project-image/sub/dir/img.png",
            True,
        ),
        ("/api/v1/archives/{archive_id}/dl/{token}/{filename}", "/api/v1/archives/1/dl/tok/file.gcode", True),
        # Anchored — no extra segments.
        ("/api/v1/printers/{printer_id}/cover", "/api/v1/printers/1/cover/extra", False),
        # Longer literal segments do not satisfy a single-segment pattern.
        ("/api/v1/printers/{printer_id}/stream-token", "/api/v1/printers/1/stream_info", False),
    ],
)
def test_compile_route_template_regex(template: str, path: str, should_match: bool):
    matched = compile_route_template_regex(template).match(path) is not None
    assert matched is should_match


# ---------------------------------------------------------------------------
# Route-table audit: what the middleware actually exempts
# ---------------------------------------------------------------------------


def _public_templates() -> set[str]:
    return {
        template
        for template in iter_route_paths(app.routes)
        if template.startswith("/api/")
        and any(template_contains_pattern_segments(template, pattern) for pattern in PUBLIC_API_PATTERNS)
    }


@pytest.mark.unit
def test_every_pattern_exempts_at_least_one_real_route():
    """A pattern that matches no route is dead config — flag it (or the route
    it was meant to keep public was renamed and is now silently behind the
    JWT check, breaking <img>-loaded media)."""
    templates = _public_templates()
    for pattern in PUBLIC_API_PATTERNS:
        assert any(template_contains_pattern_segments(template, pattern) for template in templates), (
            f"PUBLIC_API_PATTERNS entry {pattern!r} matches no route — remove it or fix the renamed route"
        )


@pytest.mark.unit
def test_known_public_media_routes_are_exempt():
    templates = _public_templates()
    expected = {
        "/api/v1/archives/{archive_id}/thumbnail",
        "/api/v1/archives/{archive_id}/plate-thumbnail/{plate_index}",
        "/api/v1/archives/{archive_id}/photos/{filename}",
        "/api/v1/archives/{archive_id}/project-image/{image_path:path}",
        "/api/v1/archives/{archive_id}/qrcode",
        "/api/v1/archives/{archive_id}/timelapse",
        "/api/v1/archives/{archive_id}/dl/{token}/{filename}",
        "/api/v1/library/files/{file_id}/thumbnail",
        "/api/v1/library/files/{file_id}/photos/{filename}",
        "/api/v1/library/files/{file_id}/dl/{token}/{filename}",
        "/api/v1/printers/{printer_id}/cover",
        "/api/v1/projects/{project_id}/cover-image",
        "/api/v1/external-links/{link_id}/icon",
        "/api/v1/printers/{printer_id}/camera/stream",
        "/api/v1/printers/{printer_id}/camera/snapshot",
        "/api/v1/printers/{printer_id}/overlay-status",
        "/api/v1/obico/cached-frame/{nonce}",
        "/api/v1/notifications/photos/{token}",
        "/api/v1/makerworld/thumbnail",
    }
    missing = expected - templates
    assert not missing, f"Public media routes lost their middleware exemption: {sorted(missing)}"


@pytest.mark.unit
def test_token_bearing_routes_regain_middleware_auth():
    """Routes that only matched by substring luck must be back behind the
    global JWT check (they carry their own permission deps as well)."""
    templates = _public_templates()
    not_exempt = {
        "/api/v1/printers/camera/stream-token",  # POST issues stream tokens — JSON API, sends Authorization
        "/api/v1/printers/{printer_id}/camera/stream-info",  # fetch()-ed diagnostics, sends Authorization
    }
    leaked = not_exempt & templates
    assert not leaked, f"Routes that should require the JWT check are exempt: {sorted(leaked)}"


@pytest.mark.unit
def test_compiled_matchers_accept_real_paths_and_reject_pattern_param_values():
    regexes = _public_media_route_regexes()

    def is_public(path: str) -> bool:
        return any(regex.match(path) for regex in regexes)

    assert is_public("/api/v1/archives/12/thumbnail")
    assert is_public("/api/v1/projects/3/cover-image")
    assert is_public("/api/v1/printers/2/camera/stream")
    assert is_public("/api/v1/obico/cached-frame/abc123")
    # Parameter VALUES containing a pattern substring stay authenticated.
    assert not is_public("/api/v1/projects/thumbnail-42")
    assert not is_public("/api/v1/projects/my-thumbnail-project")
    assert not is_public("/api/v1/printers/1/camera/stream-token")
    assert not is_public("/api/v1/external-links/icon-hack")


# ---------------------------------------------------------------------------
# Integration: the middleware behavior over HTTP
# ---------------------------------------------------------------------------


@pytest.fixture
async def enabled_auth(async_client: AsyncClient):
    """Enable auth so the global middleware actually enforces the JWT check."""
    response = await async_client.post(
        "/api/v1/auth/setup",
        json={
            "auth_enabled": True,
            "admin_username": "patternadmin",
            "admin_password": "AdminPass1!",
        },
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.integration
async def test_path_param_containing_pattern_substring_stays_authenticated(async_client: AsyncClient, enabled_auth):
    """/api/v1/projects/thumbnail-42 CONTAINS the substring "/thumbnail" but
    is not a public media route — the old substring matcher let it through;
    the route-table matcher must keep it behind the JWT check."""
    response = await async_client.get("/api/v1/projects/thumbnail-42")
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Authentication required"

    response = await async_client.get("/api/v1/external-links/icon-hack")
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_public_media_route_bypasses_middleware_without_token(async_client: AsyncClient, enabled_auth):
    """Genuinely public media routes must still reach their handler without an
    Authorization header (browsers load them via <img src>). Proof that the
    request passes the MIDDLEWARE (not just the route's own dependency):

    - /api/v1/makerworld/thumbnail has no auth dependency at all; without
      its required ``url`` query param the handler answers 422 — a request
      blocked by the middleware would be 401 before validation ever runs.
    - /api/v1/archives/{id}/thumbnail with a garbage Bearer header gets the
      route-level "Could not validate credentials" 401; the middleware
      itself would answer "Invalid token" if it did not exempt the path.
    """
    response = await async_client.get("/api/v1/makerworld/thumbnail")
    assert response.status_code == 422, response.text

    response = await async_client.get("/api/v1/archives/1/thumbnail", headers={"Authorization": "Bearer not-a-jwt"})
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Could not validate credentials", response.text


@pytest.mark.asyncio
@pytest.mark.integration
async def test_camera_stream_token_route_now_requires_middleware_auth(async_client: AsyncClient, enabled_auth):
    """POST /api/v1/printers/camera/stream-token only matched "/camera/stream"
    by substring before (#612); the frontend fetches it with an
    Authorization header, so it must be behind the JWT check now."""
    response = await async_client.post("/api/v1/printers/camera/stream-token")
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Authentication required"
