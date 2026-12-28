"""Integration tests for Updates API endpoints."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient


class TestUpdatesAPI:
    @staticmethod
    def _write_update_signers(tmp_path: Path) -> Path:
        signers = tmp_path / "release-signers.allowed"
        signers.write_text(
            "release@printops ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestReleaseKey\n",
            encoding="utf-8",
        )
        return signers

    @pytest.fixture(autouse=True)
    def _reset_update_status(self):
        """Isolate the module-global ``_update_status`` between tests.

        ``POST /updates/apply`` short-circuits (line 850) when ``_update_status``
        is ``"downloading"``/``"installing"``, returning a payload WITHOUT the
        per-branch keys (``is_windows_installer`` etc.). A prior test that let an
        apply flow run leaves the global mid-update, so a later test in the same
        parallel worker hits the guard instead of its intended branch. This is
        order-dependent — it passes locally but flakes on CI's sharded run
        (``test_apply_update_windows_installer_rejection`` KeyError). Reset to
        idle before every test so the guard never fires spuriously.
        """
        from backend.app.api.routes import updates as updates_module

        updates_module._update_status = {"status": "idle", "progress": 0, "message": "", "error": None}
        yield

    @pytest.mark.asyncio
    async def test_get_version(self, async_client: AsyncClient):
        response = await async_client.get("/api/v1/updates/version")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_apply_update_docker_rejection(self, async_client: AsyncClient):
        with (
            patch("backend.app.api.routes.updates._is_ha_addon", return_value=False),
            patch("backend.app.api.routes.updates._is_docker_environment", return_value=True),
        ):
            response = await async_client.post("/api/v1/updates/apply")
        result = response.json()
        assert result["success"] is False
        assert result["is_docker"] is True
        assert result.get("is_ha_addon") is not True
        # Docker message tells the user to docker compose, not HA.
        assert "Docker Compose" in result["message"]

    @pytest.mark.asyncio
    async def test_apply_update_ha_addon_rejection(self, async_client: AsyncClient):
        """HA addons are also Docker, so the route must check HA first and
        return the HA-specific message — otherwise users see "run docker
        compose" advice they can't follow."""
        with (
            patch("backend.app.api.routes.updates._is_ha_addon", return_value=True),
            patch("backend.app.api.routes.updates._is_docker_environment", return_value=True),
        ):
            response = await async_client.post("/api/v1/updates/apply")
        result = response.json()
        assert result["success"] is False
        assert result["is_ha_addon"] is True
        assert result["is_docker"] is True
        assert "Home Assistant" in result["message"]
        assert "Docker Compose" not in result["message"]

    @pytest.mark.asyncio
    async def test_apply_update_non_docker(self, async_client: AsyncClient):
        """Test non-Docker path - mock _perform_update + _discover_target_release
        to prevent side effects (network call to GitHub releases API + actual
        git/pip subprocesses)."""
        with (
            patch("backend.app.api.routes.updates._is_ha_addon", return_value=False),
            patch("backend.app.api.routes.updates._is_docker_environment", return_value=False),
            patch(
                "backend.app.api.routes.updates._discover_target_release",
                new_callable=AsyncMock,
                return_value="v9.9.9",
            ),
            patch("backend.app.api.routes.updates._perform_update", new_callable=AsyncMock),
        ):
            response = await async_client.post("/api/v1/updates/apply")
        assert response.json()["success"] is True

    def test_is_docker_with_dockerenv(self):
        from backend.app.api.routes.updates import _is_docker_environment

        with patch("os.path.exists", return_value=True):
            assert _is_docker_environment() is True

    def test_is_ha_addon_detects_supervisor_token(self):
        """HA Supervisor sets SUPERVISOR_TOKEN on every addon container.
        That env-var alone is the canonical HA-addon signal."""
        from backend.app.api.routes.updates import _is_ha_addon

        with patch.dict("os.environ", {"SUPERVISOR_TOKEN": "abc123"}, clear=False):
            assert _is_ha_addon() is True

    def test_is_ha_addon_false_outside_supervisor(self):
        from backend.app.api.routes.updates import _is_ha_addon

        with patch.dict("os.environ", {}, clear=True):
            assert _is_ha_addon() is False

    def test_is_ha_addon_empty_token_treated_as_unset(self):
        """An empty string is not a real token — guard against shells that
        export the variable empty."""
        from backend.app.api.routes.updates import _is_ha_addon

        with patch.dict("os.environ", {"SUPERVISOR_TOKEN": ""}, clear=False):
            assert _is_ha_addon() is False

    @pytest.mark.asyncio
    async def test_check_returns_ha_addon_flag_and_method(self, async_client: AsyncClient):
        """`/updates/check` must surface the deployment shape so the frontend
        can pick the right CTA. HA must take precedence over Docker because
        HA addons run *inside* a Docker container — checking docker first
        would mis-classify them."""
        import httpx as _httpx

        fake_release = {
            "tag_name": "v999.9.9",
            "name": "Far Future Release",
            "body": "",
            "html_url": "https://example.invalid/r",
            "published_at": "2099-01-01T00:00:00Z",
        }

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return [fake_release]

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, *_, **__):
                return _Resp()

        with (
            patch.object(_httpx, "AsyncClient", _FakeClient),
            patch("backend.app.api.routes.updates._is_ha_addon", return_value=True),
            patch("backend.app.api.routes.updates._is_docker_environment", return_value=True),
        ):
            response = await async_client.get("/api/v1/updates/check")
        body = response.json()
        assert body["is_ha_addon"] is True
        assert body["update_method"] == "ha_addon"
        # is_docker is preserved alongside so older frontend bundles still
        # hit a managed-deployment branch (degrades to Docker UX) instead of
        # rendering the in-app Install button.
        assert body["is_docker"] is True

    @pytest.mark.asyncio
    async def test_check_docker_only_returns_docker_method(self, async_client: AsyncClient):
        import httpx as _httpx

        fake_release = {
            "tag_name": "v999.9.9",
            "name": "Far Future Release",
            "body": "",
            "html_url": "https://example.invalid/r",
            "published_at": "2099-01-01T00:00:00Z",
        }

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return [fake_release]

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, *_, **__):
                return _Resp()

        with (
            patch.object(_httpx, "AsyncClient", _FakeClient),
            patch("backend.app.api.routes.updates._is_ha_addon", return_value=False),
            patch("backend.app.api.routes.updates._is_docker_environment", return_value=True),
        ):
            response = await async_client.get("/api/v1/updates/check")
        body = response.json()
        assert body["is_ha_addon"] is False
        assert body["is_docker"] is True
        assert body["update_method"] == "docker"

    @pytest.mark.asyncio
    async def test_check_backs_off_after_github_rate_limit(self, async_client: AsyncClient):
        """#1420: once GitHub returns 403 with X-RateLimit-Remaining=0, the
        next call must short-circuit on the backoff window instead of hitting
        api.github.com again. Otherwise the user's logs flood with rate-limit
        errors and PrintOps keeps adding to whatever throttle GitHub applies."""
        import time

        import httpx as _httpx

        import backend.app.api.routes.updates as updates_module

        # Reset module-level backoff state between tests.
        updates_module._github_rate_limit_until = 0.0

        # Future reset time, ~10 minutes ahead — the backoff window we expect.
        future_reset = time.time() + 600

        class _RateLimitedResp:
            status_code = 403
            headers = {
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(future_reset)),
            }
            text = "API rate limit exceeded"

            def raise_for_status(self):
                raise _httpx.HTTPStatusError("403", request=None, response=self)

            def json(self):
                return {"message": "API rate limit exceeded"}

        call_counter = {"n": 0}

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, *_, **__):
                call_counter["n"] += 1
                return _RateLimitedResp()

        try:
            with patch.object(_httpx, "AsyncClient", _FakeClient):
                first = await async_client.get("/api/v1/updates/check")
                second = await async_client.get("/api/v1/updates/check")
        finally:
            updates_module._github_rate_limit_until = 0.0

        # First request reached httpx; second short-circuited on the backoff.
        assert call_counter["n"] == 1

        first_body = first.json()
        second_body = second.json()
        assert "rate limit" in (first_body.get("error") or "").lower()
        assert "rate limit" in (second_body.get("error") or "").lower()
        # Backoff window roughly matches the X-RateLimit-Reset header.
        assert second_body.get("retry_after_seconds", 0) > 0

    def test_parse_version(self):
        from backend.app.api.routes.updates import parse_version

        assert parse_version("0.1.5")[:3] == (0, 1, 5)
        assert parse_version("v1.2.5b2-daily.20260719") == (1, 2, 5, 0, 1, 2, 20260719)

    @pytest.mark.parametrize(
        "tag",
        ["v0.2.5rc4", "v0.2.4.9", "v1.2.5b2-daily.20260718", "v1.0.0"],
    )
    def test_release_tag_validation_accepts_supported_tags(self, tag):
        from backend.app.api.routes.updates import _is_release_tag

        assert _is_release_tag(tag) is True

    @pytest.mark.parametrize(
        "tag",
        ["main", "origin/main", "deadbeef", "--upload-pack=evil", "v1.0", "v1.0.0^{}", "v1.0.0/../../main"],
    )
    def test_release_tag_validation_rejects_arbitrary_refs(self, tag):
        from backend.app.api.routes.updates import _is_release_tag

        assert _is_release_tag(tag) is False

    @pytest.mark.asyncio
    async def test_perform_update_rejects_non_tag_before_starting_git(self):
        from backend.app.api.routes import updates as updates_module

        with patch.object(updates_module.asyncio, "create_subprocess_exec", new_callable=AsyncMock) as spawn:
            await updates_module._perform_update("origin/main")

        spawn.assert_not_awaited()
        assert updates_module._update_status["status"] == "error"
        assert "release tag" in updates_module._update_status["error"].lower()

    @pytest.mark.asyncio
    async def test_perform_update_fails_closed_without_trusted_signers(self):
        from backend.app.api.routes import updates as updates_module

        with (
            patch.object(updates_module.settings, "update_trusted_signers_file", None),
            patch.object(updates_module.asyncio, "create_subprocess_exec", new_callable=AsyncMock) as spawn,
        ):
            await updates_module._perform_update("v1.0.0")

        spawn.assert_not_awaited()
        assert updates_module._update_status["status"] == "error"
        assert "PRINTOPS_UPDATE_TRUSTED_SIGNERS_FILE" in updates_module._update_status["error"]

    @pytest.mark.asyncio
    async def test_perform_update_rejects_lightweight_tag_before_reset(self, tmp_path):
        from backend.app.api.routes import updates as updates_module

        app_dir = tmp_path / "app"
        data_dir = app_dir / "data"
        app_dir.mkdir()
        data_dir.mkdir()
        signers = self._write_update_signers(tmp_path)
        calls: list[tuple] = []

        async def fake_create_subprocess_exec(*args, **kwargs):
            calls.append(args)
            proc = MagicMock(returncode=0)
            if "get-url" in args:
                proc.communicate = AsyncMock(return_value=(b"https://github.com/ichwars/PrintOps.git\n", b""))
            elif "rev-parse" in args:
                proc.returncode = 1
                proc.communicate = AsyncMock(return_value=(b"", b"not an annotated tag"))
            else:
                proc.communicate = AsyncMock(return_value=(b"", b""))
            return proc

        with (
            patch.object(updates_module.settings, "base_dir", data_dir),
            patch.object(updates_module.settings, "app_dir", app_dir),
            patch.object(updates_module.settings, "update_trusted_signers_file", signers),
            patch.object(updates_module.settings, "update_signing_principal", "release@printops"),
            patch.object(updates_module, "_find_executable", return_value="/usr/bin/git"),
            patch.object(updates_module, "install_locked_native_dependencies", new_callable=AsyncMock),
            patch.object(updates_module.asyncio, "create_subprocess_exec", side_effect=fake_create_subprocess_exec),
        ):
            await updates_module._perform_update("v1.0.0")

        assert not any("verify-tag" in call for call in calls)
        assert not any("reset" in call for call in calls)
        assert updates_module._update_status["status"] == "error"
        assert "annotated tag" in updates_module._update_status["error"]

    def test_is_newer_version(self):
        from backend.app.api.routes.updates import is_newer_version

        assert is_newer_version("0.1.5", "0.1.5b7") is True
        assert is_newer_version("1.2.5b2-daily.20260719", "1.2.5b2-daily.20260718") is True
        assert is_newer_version("1.2.5b2-daily.20260718", "1.2.5b2-daily.20260719") is False

    def test_parse_github_remote_recognises_ssh_https_and_dotgit(self):
        """`_parse_github_remote` must accept the four canonical forms `git
        remote -v` prints; anything else returns None so callers can treat
        it as 'reset to expected URL'."""
        from backend.app.api.routes.updates import _parse_github_remote

        assert _parse_github_remote("git@github.com:ichwars/PrintOps.git") == (
            "ichwars",
            "PrintOps",
        )
        assert _parse_github_remote("git@github.com:ichwars/PrintOps") == (
            "ichwars",
            "PrintOps",
        )
        assert _parse_github_remote("https://github.com/ichwars/PrintOps.git") == (
            "ichwars",
            "PrintOps",
        )
        assert _parse_github_remote("https://github.com/ichwars/PrintOps") == (
            "ichwars",
            "PrintOps",
        )
        # Non-GitHub host → None (we don't claim ownership over arbitrary
        # forge URLs).
        assert _parse_github_remote("git@gitlab.com:ichwars/PrintOps.git") is None
        # Empty / malformed → None.
        assert _parse_github_remote("") is None
        assert _parse_github_remote("not-a-url") is None
        assert _parse_github_remote("https://github.com/ichwars") is None  # no /repo

    @pytest.mark.asyncio
    async def test_perform_update_preserves_ssh_origin_when_pointing_at_correct_repo(self, tmp_path):
        """Regression for the developer-checkout footgun: if origin already
        points at github.com/ichwars/PrintOps via SSH, the updater must
        leave it alone instead of clobbering it with HTTPS. Pre-fix, every
        Apply Update click rewrote `git@github.com:...` to `https://...`,
        breaking subsequent `git push` for any developer testing the
        upgrade flow against their own checkout."""
        from backend.app.api.routes import updates as updates_module

        app_dir = tmp_path / "app"
        data_dir = tmp_path / "app" / "data"
        app_dir.mkdir()
        data_dir.mkdir()
        (app_dir / "requirements.txt").write_text("fastapi\n")
        signers = self._write_update_signers(tmp_path)

        calls: list[dict] = []

        async def fake_create_subprocess_exec(*args, **kwargs):
            calls.append({"args": args, "cwd": kwargs.get("cwd")})
            proc = MagicMock()
            # When the updater asks `git remote get-url origin`, return the
            # SSH URL. Every other subprocess returns successfully with no
            # output.
            if "get-url" in args and "origin" in args:
                proc.communicate = AsyncMock(return_value=(b"git@github.com:ichwars/PrintOps.git\n", b""))
            elif "cat-file" in args and "blob" in args:
                proc.communicate = AsyncMock(return_value=(b"locked package bytes\n", b""))
            elif "rev-parse" in args:
                proc.communicate = AsyncMock(return_value=(b"1" * 40 + b"\n", b""))
            else:
                proc.communicate = AsyncMock(return_value=(b"", b""))
            proc.returncode = 0
            return proc

        with (
            patch.object(updates_module.settings, "base_dir", data_dir),
            patch.object(updates_module.settings, "app_dir", app_dir),
            patch.object(updates_module.settings, "update_trusted_signers_file", signers),
            patch.object(updates_module.settings, "update_signing_principal", "release@printops"),
            patch.object(updates_module, "_find_executable", return_value="/usr/bin/git"),
            patch.object(updates_module, "install_locked_native_dependencies", new_callable=AsyncMock),
            patch.object(
                updates_module.asyncio,
                "create_subprocess_exec",
                side_effect=fake_create_subprocess_exec,
            ),
        ):
            await updates_module._perform_update("v0.2.4b1")

        # The updater MUST NOT have run `git remote set-url origin <https>`
        # because origin already pointed at the right repo over SSH.
        set_url_calls = [c for c in calls if "set-url" in c["args"] and "origin" in c["args"]]
        assert not set_url_calls, (
            "Updater clobbered an SSH origin pointing at the correct repo. "
            "Captured set-url calls: " + repr([c["args"] for c in set_url_calls])
        )

    @pytest.mark.asyncio
    async def test_perform_update_resets_origin_when_pointing_elsewhere(self, tmp_path):
        """Defensive: if origin points at a fork or unrelated repo (or is
        missing), the updater should still rewrite it to the canonical
        HTTPS URL so subsequent fetch / reset works against the right
        repo. This is the original behaviour that the SSH-preservation
        fix above must NOT regress."""
        from backend.app.api.routes import updates as updates_module
        from backend.app.core.config import GITHUB_REPO

        app_dir = tmp_path / "app"
        data_dir = tmp_path / "app" / "data"
        app_dir.mkdir()
        data_dir.mkdir()
        (app_dir / "requirements.txt").write_text("fastapi\n")
        signers = self._write_update_signers(tmp_path)

        calls: list[dict] = []

        async def fake_create_subprocess_exec(*args, **kwargs):
            calls.append({"args": args, "cwd": kwargs.get("cwd")})
            proc = MagicMock()
            # origin is set to a fork — must be rewritten.
            if "get-url" in args and "origin" in args:
                proc.communicate = AsyncMock(return_value=(b"git@github.com:somefork/printops.git\n", b""))
            elif "cat-file" in args and "blob" in args:
                proc.communicate = AsyncMock(return_value=(b"locked package bytes\n", b""))
            elif "rev-parse" in args:
                proc.communicate = AsyncMock(return_value=(b"2" * 40 + b"\n", b""))
            else:
                proc.communicate = AsyncMock(return_value=(b"", b""))
            proc.returncode = 0
            return proc

        with (
            patch.object(updates_module.settings, "base_dir", data_dir),
            patch.object(updates_module.settings, "app_dir", app_dir),
            patch.object(updates_module.settings, "update_trusted_signers_file", signers),
            patch.object(updates_module.settings, "update_signing_principal", "release@printops"),
            patch.object(updates_module, "_find_executable", return_value="/usr/bin/git"),
            patch.object(updates_module, "install_locked_native_dependencies", new_callable=AsyncMock),
            patch.object(
                updates_module.asyncio,
                "create_subprocess_exec",
                side_effect=fake_create_subprocess_exec,
            ),
        ):
            await updates_module._perform_update("v0.2.4b1")

        set_url_calls = [c for c in calls if "set-url" in c["args"] and "origin" in c["args"]]
        assert set_url_calls, "Updater must rewrite origin when it points at a fork."
        rewritten_to = set_url_calls[0]["args"][-1]
        assert rewritten_to == f"https://github.com/{GITHUB_REPO}.git", (
            f"Expected origin to be reset to canonical HTTPS URL; got: {rewritten_to}"
        )

    @pytest.mark.asyncio
    async def test_perform_update_resets_to_target_ref_not_hardcoded_main(self, tmp_path):
        """Regression for the hardcoded-`origin/main` limitation: the in-app
        updater must reset to the caller-supplied target ref (typically a
        release tag like `v0.2.4b1` discovered from the GitHub releases API)
        so beta releases that don't live on main can actually be installed.
        Pre-fix, `_perform_update` issued `git reset --hard origin/main`
        verbatim and silently no-op'd whenever the latest release wasn't on
        main — leaving a 0.2.3.x user clicking *Apply Update* stranded on
        0.2.3.x. Also asserts the fetch step uses `--tags` so a tag ref is
        actually resolvable post-fetch."""
        from backend.app.api.routes import updates as updates_module

        app_dir = tmp_path / "app"
        data_dir = tmp_path / "app" / "data"
        app_dir.mkdir()
        data_dir.mkdir()
        (app_dir / "requirements.txt").write_text("fastapi\n")
        signers = self._write_update_signers(tmp_path)

        calls: list[dict] = []

        async def fake_create_subprocess_exec(*args, **kwargs):
            calls.append({"args": args, "cwd": kwargs.get("cwd")})
            proc = MagicMock()
            if "get-url" in args and "origin" in args:
                proc.communicate = AsyncMock(return_value=(b"git@github.com:ichwars/PrintOps.git\n", b""))
            elif "cat-file" in args and "blob" in args:
                proc.communicate = AsyncMock(return_value=(b"locked package bytes\n", b""))
            elif "rev-parse" in args:
                oid = b"a" if args[-1].endswith("^{tag}") else b"3"
                proc.communicate = AsyncMock(return_value=(oid * 40 + b"\n", b""))
            else:
                proc.communicate = AsyncMock(return_value=(b"", b""))
            proc.returncode = 0
            return proc

        with (
            patch.object(updates_module.settings, "base_dir", data_dir),
            patch.object(updates_module.settings, "app_dir", app_dir),
            patch.object(updates_module.settings, "update_trusted_signers_file", signers),
            patch.object(updates_module.settings, "update_signing_principal", "release@printops"),
            patch.object(updates_module, "_find_executable", return_value="/usr/bin/git"),
            patch.object(updates_module, "install_locked_native_dependencies", new_callable=AsyncMock),
            patch.object(
                updates_module.asyncio,
                "create_subprocess_exec",
                side_effect=fake_create_subprocess_exec,
            ),
        ):
            await updates_module._perform_update("v0.2.4b1")

        # The verified tag is resolved once, then reset uses its immutable SHA.
        reset_calls = [c for c in calls if "reset" in c["args"] and "--hard" in c["args"]]
        assert reset_calls, "git reset must be invoked"
        reset_target = reset_calls[0]["args"][-1]
        assert reset_target == "3" * 40

        # Fetch is restricted to exactly the selected release tag.
        fetch_calls = [c for c in calls if "fetch" in c["args"]]
        assert fetch_calls
        assert "+refs/tags/v0.2.4b1:refs/tags/v0.2.4b1" in fetch_calls[0]["args"]
        verify_calls = [c for c in calls if "verify-tag" in c["args"]]
        assert verify_calls
        assert verify_calls[0]["args"][-1] == "a" * 40
        assert any(c["args"][-1] == "a" * 40 + "^{commit}" for c in calls)
        assert not any("npm" in c["args"] for c in calls)
        assert calls.index(verify_calls[0]) < calls.index(reset_calls[0])

    @pytest.mark.asyncio
    async def test_apply_update_passes_discovered_release_to_perform_update(self, async_client: AsyncClient):
        """End-to-end glue: the route handler calls `_discover_target_release`
        to pick the tag (respecting include_beta_updates), then schedules
        `_perform_update` with that tag — not with no arg, not with main."""
        from backend.app.api.routes import updates as updates_module

        captured_ref: list[str] = []

        async def fake_perform_update(target_ref):
            captured_ref.append(target_ref)

        async def fake_discover(_db):
            return "v0.2.4b1"

        with (
            patch.object(updates_module, "_is_ha_addon", return_value=False),
            patch.object(updates_module, "_is_docker_environment", return_value=False),
            patch.object(updates_module, "_perform_update", side_effect=fake_perform_update),
            patch.object(updates_module, "_discover_target_release", side_effect=fake_discover),
        ):
            response = await async_client.post("/api/v1/updates/apply")

        assert response.json()["success"] is True
        assert captured_ref == ["v0.2.4b1"], (
            f"apply_update must pass the discovered tag to _perform_update; captured invocations: {captured_ref}"
        )

    @pytest.mark.asyncio
    async def test_apply_update_returns_clear_error_when_no_release_resolves(self, async_client: AsyncClient):
        """If GitHub is unreachable or no release matches the user's channel,
        the route returns a useful error instead of silently kicking off an
        update that can't possibly land. Avoids the previous failure mode
        where in-app update appeared to succeed but did nothing."""
        from backend.app.api.routes import updates as updates_module

        async def fake_discover(_db):
            return None

        # The route guards against a concurrent update via the module-global
        # `_update_status` — reset it so a previous test that left the status
        # mid-flight doesn't short-circuit this one.
        updates_module._update_status = {"status": "idle", "progress": 0, "message": "", "error": None}

        with (
            patch.object(updates_module, "_is_ha_addon", return_value=False),
            patch.object(updates_module, "_is_docker_environment", return_value=False),
            patch.object(updates_module, "_discover_target_release", side_effect=fake_discover),
        ):
            response = await async_client.post("/api/v1/updates/apply")

        body = response.json()
        assert body["success"] is False
        assert "release" in body["message"].lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("runtime_returncode", [0, 1])
    async def test_perform_update_refreshes_pdf_runtime_and_reports_verification_failure(
        self, tmp_path, runtime_returncode
    ):
        from backend.app.api.routes import updates as updates_module

        app_dir = tmp_path / "app"
        app_dir.mkdir()
        signers = self._write_update_signers(tmp_path)
        calls = []

        async def spawn(*args, **kwargs):
            calls.append((args, kwargs))
            proc = MagicMock(returncode=0)
            output, error = b"", b""
            if "cat-file" in args and "blob" in args:
                output = b"locked package bytes\n"
            elif "rev-parse" in args:
                output = b"4" * 40 + b"\n"
            elif str(app_dir / "scripts/vendor_pdf_runtime.py") in args:
                proc.returncode = runtime_returncode
                error = b"signature rejected" if runtime_returncode else b""
            proc.communicate = AsyncMock(return_value=(output, error))
            return proc

        with (
            patch.object(updates_module.settings, "app_dir", app_dir),
            patch.object(updates_module.settings, "update_trusted_signers_file", signers),
            patch.object(updates_module.settings, "update_signing_principal", "release@printops"),
            patch.object(updates_module, "_find_executable", return_value="/usr/bin/git"),
            patch.object(updates_module, "install_locked_native_dependencies", new_callable=AsyncMock),
            patch.object(updates_module.asyncio, "create_subprocess_exec", side_effect=spawn),
        ):
            await updates_module._perform_update("v1.0.0")

        runtime_calls = [
            (args, kwargs) for args, kwargs in calls if str(app_dir / "scripts/vendor_pdf_runtime.py") in args
        ]
        assert len(runtime_calls) == 1
        args, kwargs = runtime_calls[0]
        assert args[args.index("--destination") + 1] == str(app_dir / "runtime/verapdf")
        assert kwargs["cwd"] == str(app_dir)
        assert updates_module._update_status["status"] == ("error" if runtime_returncode else "complete")
        if runtime_returncode:
            assert "signature rejected" in updates_module._update_status["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "missing", [None, "requirements.lock.txt", "requirements-native-build.lock.txt", "static/index.html"]
    )
    async def test_perform_update_reads_dependencies_from_verified_commit(self, tmp_path, missing):
        from backend.app.api.routes import updates as updates_module

        app_dir = tmp_path / "app"
        data_dir = app_dir / "data"
        data_dir.mkdir(parents=True)
        (app_dir / "requirements.lock.txt").write_bytes(b"old working tree lock")
        signers = self._write_update_signers(tmp_path)
        tag_object = "a" * 40
        release_commit = "4" * 40
        locks = {
            "requirements.lock.txt": b"signed runtime lock",
            "requirements-native-build.lock.txt": b"signed build lock",
        }
        calls = []

        async def run(*args, cwd, step, timeout):
            calls.append((args, cwd))
            process = MagicMock(returncode=0)
            if step == "git resolve tag object":
                return process, tag_object.encode(), b""
            if step == "git rev-parse":
                return process, release_commit.encode(), b""
            if step in {"git read release lock", "git check release frontend"}:
                oid, name = args[-1].split(":", 1)
                assert oid == release_commit
                process.returncode = int(name == missing)
                return process, locks.get(name, b""), b""
            return process, b"", b""

        with (
            patch.object(updates_module.settings, "base_dir", data_dir),
            patch.object(updates_module.settings, "app_dir", app_dir),
            patch.object(updates_module.settings, "update_trusted_signers_file", signers),
            patch.object(updates_module.settings, "update_signing_principal", "release@printops"),
            patch.object(updates_module, "_find_executable", return_value="/usr/bin/git"),
            patch.object(updates_module, "run_step", side_effect=run),
            patch.object(updates_module, "install_locked_native_dependencies", new_callable=AsyncMock) as install,
        ):
            await updates_module._perform_update("v1.0.0")

        if missing is not None:
            install.assert_not_awaited()
            assert all("reset" not in args for args, _ in calls)
            assert updates_module._update_status["status"] == "error"
            return
        install.assert_awaited_once_with(app_dir, *locks.values(), timeout=updates_module.INSTALL_STEP_TIMEOUT)
        assert updates_module._update_status["status"] == "complete"

    @pytest.mark.asyncio
    async def test_perform_update_runs_git_in_app_dir_when_data_dir_on_separate_mount(self, tmp_path):
        """Regression for #1715: when DATA_DIR is on a path separate from the
        install (e.g. WorkingDirectory=/opt/printops + DATA_DIR=/srv/printops/data),
        ``base_dir`` and the repo working tree are on different mounts. Pre-fix,
        every git subprocess (`remote get-url`, `remote set-url`, `fetch`,
        `reset --hard`) used ``cwd=base_dir`` — and git could no longer walk up
        to find ``.git`` because the data dir is not a subdir of the repo.
        Every update failed with "not a git repository". The fix routes every
        git step (and the embedded ``safe.directory`` config) through
        ``app_dir`` instead. This test pins the cwd of all four git steps so a
        future refactor that re-introduces ``base_dir`` for any of them surfaces
        loudly here instead of silently re-breaking native installs."""
        from backend.app.api.routes import updates as updates_module

        # Separate-mount layout: app_dir and data_dir are SIBLINGS, not parent/
        # child. base_dir is not under app_dir, so git cannot walk up.
        app_dir = tmp_path / "opt" / "printops"
        data_dir = tmp_path / "srv" / "printops" / "data"
        app_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        (app_dir / "requirements.txt").write_text("fastapi\n")
        signers = self._write_update_signers(tmp_path)

        calls: list[dict] = []

        async def fake_create_subprocess_exec(*args, **kwargs):
            calls.append({"args": args, "cwd": kwargs.get("cwd")})
            proc = MagicMock()
            if "get-url" in args and "origin" in args:
                proc.communicate = AsyncMock(return_value=(b"git@github.com:ichwars/PrintOps.git\n", b""))
            elif "cat-file" in args and "blob" in args:
                proc.communicate = AsyncMock(return_value=(b"locked package bytes\n", b""))
            elif "rev-parse" in args:
                proc.communicate = AsyncMock(return_value=(b"5" * 40 + b"\n", b""))
            else:
                proc.communicate = AsyncMock(return_value=(b"", b""))
            proc.returncode = 0
            return proc

        with (
            patch.object(updates_module.settings, "base_dir", data_dir),
            patch.object(updates_module.settings, "app_dir", app_dir),
            patch.object(updates_module.settings, "update_trusted_signers_file", signers),
            patch.object(updates_module.settings, "update_signing_principal", "release@printops"),
            patch.object(updates_module, "_find_executable", return_value="/usr/bin/git"),
            patch.object(updates_module, "install_locked_native_dependencies", new_callable=AsyncMock),
            patch.object(
                updates_module.asyncio,
                "create_subprocess_exec",
                side_effect=fake_create_subprocess_exec,
            ),
        ):
            await updates_module._perform_update("v0.2.4b1")

        # Every git subprocess must run in app_dir (the working tree). A
        # regression to base_dir would silently break #1715-class installs.
        git_calls = [c for c in calls if c["args"] and c["args"][0] == "/usr/bin/git"]
        assert git_calls, "no git subprocess was invoked; setup is wrong"
        wrong_cwd = [c for c in git_calls if c["cwd"] != str(app_dir)]
        assert not wrong_cwd, (
            "git subprocess ran with cwd != app_dir; #1715 would resurface. "
            f"Offending calls: {[(c['args'][1:5], c['cwd']) for c in wrong_cwd]}"
        )

        # ``safe.directory`` must equal app_dir (the repo root git discovers),
        # not the data dir — otherwise git refuses with "dubious ownership"
        # even when the cwd is technically correct.
        safe_dir_configs = [
            arg for c in git_calls for arg in c["args"] if isinstance(arg, str) and arg.startswith("safe.directory=")
        ]
        assert safe_dir_configs, "safe.directory config was never set on git calls"
        assert all(s == f"safe.directory={app_dir}" for s in safe_dir_configs), (
            f"safe.directory must point at app_dir ({app_dir}); got {safe_dir_configs}"
        )

    # --- Windows installer update_method ---
    # The Inno-Setup installer stages backend source via ``copytree`` (no
    # ``.git``) and does not bundle ``git.exe``. The git-fetch update path
    # therefore can't run on those installs — surface a distinct
    # ``update_method`` and a release-asset download link instead.

    def test_is_windows_installer_install_true_when_no_dot_git(self, tmp_path: Path):
        from backend.app.api.routes import updates as updates_module

        with (
            patch.object(updates_module.sys, "platform", "win32"),
            patch.object(updates_module.settings, "app_dir", tmp_path),
        ):
            assert updates_module._is_windows_installer_install() is True

    def test_is_windows_installer_install_false_on_dev_checkout(self, tmp_path: Path):
        """A Windows developer with a real ``git clone`` keeps the git path."""
        from backend.app.api.routes import updates as updates_module

        (tmp_path / ".git").mkdir()
        with (
            patch.object(updates_module.sys, "platform", "win32"),
            patch.object(updates_module.settings, "app_dir", tmp_path),
        ):
            assert updates_module._is_windows_installer_install() is False

    def test_is_windows_installer_install_false_off_windows(self, tmp_path: Path):
        from backend.app.api.routes import updates as updates_module

        with (
            patch.object(updates_module.sys, "platform", "linux"),
            patch.object(updates_module.settings, "app_dir", tmp_path),
        ):
            assert updates_module._is_windows_installer_install() is False

    def test_find_windows_installer_asset_prefers_versioned(self):
        from backend.app.api.routes.updates import _find_windows_installer_asset

        release = {
            "assets": [
                {"name": "printops-0.2.5b1-windows-x64-setup.exe", "browser_download_url": "https://x/v.exe"},
                {"name": "printops-windows-x64-setup.exe", "browser_download_url": "https://x/alias.exe"},
                {"name": "checksums.txt", "browser_download_url": "https://x/c.txt"},
            ],
        }
        assert _find_windows_installer_asset(release) == "https://x/v.exe"

    def test_find_windows_installer_asset_prefers_unsigned_versioned(self):
        from backend.app.api.routes.updates import _find_windows_installer_asset

        release = {
            "assets": [
                {
                    "name": "printops-1.2.7-windows-x64-setup-unsigned.exe",
                    "browser_download_url": "https://x/v-unsigned.exe",
                },
                {
                    "name": "printops-windows-x64-setup-unsigned.exe",
                    "browser_download_url": "https://x/alias-unsigned.exe",
                },
            ],
        }
        assert _find_windows_installer_asset(release) == "https://x/v-unsigned.exe"

    def test_find_windows_installer_asset_falls_back_to_alias(self):
        from backend.app.api.routes.updates import _find_windows_installer_asset

        release = {
            "assets": [
                {"name": "printops-windows-x64-setup.exe", "browser_download_url": "https://x/alias.exe"},
            ],
        }
        assert _find_windows_installer_asset(release) == "https://x/alias.exe"

    def test_find_windows_installer_asset_falls_back_to_unsigned_alias(self):
        from backend.app.api.routes.updates import _find_windows_installer_asset

        release = {
            "assets": [
                {
                    "name": "printops-windows-x64-setup-unsigned.exe",
                    "browser_download_url": "https://x/alias-unsigned.exe",
                },
            ],
        }
        assert _find_windows_installer_asset(release) == "https://x/alias-unsigned.exe"

    def test_find_windows_installer_asset_none_when_missing(self):
        from backend.app.api.routes.updates import _find_windows_installer_asset

        assert _find_windows_installer_asset({"assets": []}) is None
        assert _find_windows_installer_asset({}) is None

    @pytest.mark.asyncio
    async def test_apply_update_windows_installer_rejection(self, async_client: AsyncClient):
        """Direct POST /apply on a Windows-installer install must be rejected
        with a friendly message — the git path would error out with "git not
        found" (or worse, "not a git repository") if it ran."""
        with (
            patch("backend.app.api.routes.updates._is_ha_addon", return_value=False),
            patch("backend.app.api.routes.updates._is_docker_environment", return_value=False),
            patch(
                "backend.app.api.routes.updates._is_windows_installer_install",
                return_value=True,
            ),
        ):
            response = await async_client.post("/api/v1/updates/apply")
        result = response.json()
        assert result["success"] is False
        assert result["is_windows_installer"] is True
        assert "installer" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_check_windows_installer_returns_method_and_url(self, async_client: AsyncClient):
        """/updates/check must surface update_method=windows_installer plus
        the installer .exe URL so the frontend can render a Download button
        instead of the in-app Install button."""
        import httpx as _httpx

        fake_release = {
            # Non-prerelease tag — beta-channel filter defaults to off, so a
            # `b1` suffix would be skipped and the route would return
            # "No releases found" before reaching update_method.
            "tag_name": "v999.9.9",
            "name": "v999.9.9",
            "body": "",
            "html_url": "https://github.com/ichwars/PrintOps/releases/tag/v999.9.9",
            "published_at": "2099-01-01T00:00:00Z",
            "assets": [
                {
                    "name": "printops-999.9.9-windows-x64-setup.exe",
                    "browser_download_url": "https://github.com/ichwars/PrintOps/releases/download/v999.9.9/printops-999.9.9-windows-x64-setup.exe",
                },
            ],
        }

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return [fake_release]

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def get(self, *_, **__):
                return _Resp()

        with (
            patch.object(_httpx, "AsyncClient", _FakeClient),
            patch("backend.app.api.routes.updates._is_ha_addon", return_value=False),
            patch("backend.app.api.routes.updates._is_docker_environment", return_value=False),
            patch(
                "backend.app.api.routes.updates._is_windows_installer_install",
                return_value=True,
            ),
        ):
            response = await async_client.get("/api/v1/updates/check")
        body = response.json()
        assert "update_method" in body, f"unexpected response shape: {body}"
        assert body["update_method"] == "windows_installer"
        assert body["is_windows_installer"] is True
        assert body["installer_download_url"].endswith("printops-999.9.9-windows-x64-setup.exe")
