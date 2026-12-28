"""Security regression tests for the interactive API docs surface (#607).

FastAPI serves Swagger UI (``/docs``), ReDoc (``/redoc``) and the raw
OpenAPI schema (``/openapi.json``) without authentication, and the global
auth middleware only guards ``/api/`` paths — so with the default
endpoints enabled the complete API surface (every route, parameter and
schema) is enumerable by any unauthenticated client that can reach the
app.

The fix: ``backend/app/main.py`` registers the docs routes only when
``DEBUG=true`` (development) and passes ``docs_url=None``,
``redoc_url=None`` and ``openapi_url=None`` to ``FastAPI(...)`` in
production (the backend default is ``debug=False``).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from httpx import AsyncClient

from backend.app.main import app

REPO_ROOT = Path(__file__).resolve().parents[3]

_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


@pytest.mark.unit
def test_docs_endpoints_disabled_in_production():
    """The production app (tests run with DEBUG=false) registers no docs routes.

    FastAPI stores the configured URLs on the instance; ``None`` means the
    route is never registered. The route table is checked as well so a
    regression that re-adds the paths some other way is still caught.
    """
    assert app.docs_url is None, "docs_url must be None unless DEBUG=true"
    assert app.redoc_url is None, "redoc_url must be None unless DEBUG=true"
    assert app.openapi_url is None, "openapi_url must be None unless DEBUG=true"

    route_paths = {getattr(route, "path", "") for route in app.routes}
    for docs_path in _DOCS_PATHS:
        assert docs_path not in route_paths, f"{docs_path} must not be registered in production"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_docs_content_not_served_in_production(async_client: AsyncClient):
    """/docs, /redoc and /openapi.json must not serve docs content unauthenticated.

    Note: unknown non-API paths fall through to the SPA catch-all route, so
    the response may be a 200 serving ``index.html`` (or the "frontend not
    built" stub in tests). What matters for #607 is that the *docs* content —
    Swagger UI, ReDoc, or the OpenAPI schema — is never served.
    """
    for path in ("/docs", "/redoc"):
        resp = await async_client.get(path)
        body = resp.text.lower()
        assert "cdn.jsdelivr.net" not in body, f"{path} must not serve the interactive docs UI"
        assert "swagger-ui" not in body, f"{path} must not serve Swagger UI"
        assert 'src="https://cdn.redoc.ly' not in body, f"{path} must not serve ReDoc"

    resp = await async_client.get("/openapi.json")
    is_openapi_schema = False
    if "json" in resp.headers.get("content-type", ""):
        try:
            body = resp.json()
        except ValueError:
            body = None
        is_openapi_schema = isinstance(body, dict) and "openapi" in body
    assert not is_openapi_schema, (
        "/openapi.json must not serve the API schema in production; "
        "only the SPA catch-all response (index.html) is acceptable"
    )


@pytest.mark.slow
@pytest.mark.integration
def test_debug_mode_serves_docs():
    """With DEBUG=true the docs come back (developer experience preserved).

    Runs in a subprocess because ``backend.app.main`` builds the app at
    import time from the ``DEBUG`` env var, and the in-process app under
    test is the production variant (conftest forces DEBUG=false). The
    subprocess also covers the /docs CSP branch: it only exists when the
    docs routes do, and must honor TRUSTED_FRAME_ORIGINS like the rest of
    the app (#1191).
    """
    with tempfile.TemporaryDirectory(prefix="printops_docs_debug_") as tmp_data_dir:
        env = dict(os.environ)
        env.update(
            DEBUG="true",
            LOG_TO_FILE="false",
            DATA_DIR=tmp_data_dir,
            TRUSTED_FRAME_ORIGINS="https://ha.example.com",
            PYTHONPATH=str(REPO_ROOT),
        )
        probe = (
            "from fastapi.testclient import TestClient\n"
            "from backend.app.main import app\n"
            "assert app.docs_url == '/docs'\n"
            "client = TestClient(app)\n"
            "resp = client.get('/docs')\n"
            "assert resp.status_code == 200, resp.status_code\n"
            "assert 'swagger-ui' in resp.text.lower()\n"
            "csp = resp.headers.get('content-security-policy', '')\n"
            "assert 'cdn.jsdelivr.net' in csp, csp\n"
            "assert \"frame-ancestors 'self' https://ha.example.com;\" in csp, csp\n"
            "resp = client.get('/redoc')\n"
            "assert resp.status_code == 200, resp.status_code\n"
            "assert 'redoc' in resp.text.lower()\n"
            "resp = client.get('/openapi.json')\n"
            "assert resp.status_code == 200, resp.status_code\n"
            "assert 'openapi' in resp.json()\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            env=env,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )

    assert result.returncode == 0, (
        f"DEBUG=true subprocess probe failed (docs must stay available in dev mode)\n"
        f"stdout: {result.stdout}\nstderr tail: {result.stderr[-3000:]}"
    )
