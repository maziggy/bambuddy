"""Integration tests for GitHub Backup API endpoints."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from backend.app.core.encryption import encrypt_secret
from backend.app.models.github_backup import GitHubBackupConfig

BACKUP_CONFIG_URL = "/api/v1/github-backup/config"


@pytest.fixture(autouse=True)
def _mock_private_repo_check():
    """Default mock: test_connection returns success + confirmed private.

    POST /config and PATCH /config now refuse to save when the target repo
    isn't confirmed private (PrintOps backups carry credentials — see
    `_enforce_private_repo` in github_backup.py routes). The default mock
    here keeps the existing test suite green; tests that need to exercise
    the public / unknown-visibility branches override this fixture inline.
    """
    with patch(
        "backend.app.services.github_backup.github_backup_service.test_connection",
        new=AsyncMock(
            return_value={
                "success": True,
                "message": "Connection successful",
                "repo_name": "test/repo",
                "permissions": {"push": True},
                "is_private": True,
            }
        ),
    ) as m:
        yield m


class TestGitHubBackupConfigAPI:
    """Integration tests for /api/v1/github-backup endpoints."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_config_no_config(self, async_client: AsyncClient):
        """Verify getting config when none exists returns null."""
        response = await async_client.get("/api/v1/github-backup/config")
        assert response.status_code == 200
        assert response.json() is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        ("provider", "changes"),
        [
            ("gitlab", {"repository_url": "https://other.example.test/group/backup"}),
            ("gitlab", {"repository_url": "https://git.example.test:8443/group/backup"}),
            ("gitlab", {"repository_url": "http://git.example.test/group/backup", "allow_insecure_http": True}),
            ("gitlab", {"provider": "gitea"}),
            ("gitea", {"repository_url": "https://git.example.test/other-instance/group/backup"}),
        ],
    )
    async def test_target_changes_require_an_explicit_token(
        self, async_client, _mock_private_repo_check, provider, changes
    ):
        original = "https://git.example.test/group/backup"
        created = await async_client.post(
            BACKUP_CONFIG_URL,
            json={"repository_url": original, "access_token": "fixture-current", "provider": provider},
        )
        assert created.status_code == 200
        _mock_private_repo_check.reset_mock()

        rejected = await async_client.patch(BACKUP_CONFIG_URL, json=changes)

        assert rejected.status_code == 422
        _mock_private_repo_check.assert_not_awaited()
        saved = (await async_client.get(BACKUP_CONFIG_URL)).json()
        assert saved["repository_url"] == original
        assert saved["provider"] == provider

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_same_api_endpoint_preserves_access_token(self, async_client, _mock_private_repo_check):
        current = "https://git.example.test/group/backup"
        destination = "https://git.example.test:443/group/other-backup"
        created = await async_client.post(
            BACKUP_CONFIG_URL,
            json={"repository_url": current, "access_token": "fixture-current", "provider": "gitlab"},
        )
        assert created.status_code == 200
        _mock_private_repo_check.reset_mock()

        saved = await async_client.patch(BACKUP_CONFIG_URL, json={"repository_url": destination})

        assert saved.status_code == 200
        assert saved.json()["repository_url"] == destination
        _mock_private_repo_check.assert_awaited_once_with(destination, "fixture-current", provider="gitlab")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_cross_endpoint_update_uses_the_supplied_credential(self, async_client, _mock_private_repo_check):
        current = "https://git.example.test/group/backup"
        destination = "https://other.example.test/group/backup"
        created = await async_client.post(
            BACKUP_CONFIG_URL,
            json={"repository_url": current, "access_token": "fixture-current", "provider": "gitlab"},
        )
        assert created.status_code == 200
        _mock_private_repo_check.reset_mock()

        saved = await async_client.patch(
            BACKUP_CONFIG_URL, json={"repository_url": destination, "access_token": "fixture-replacement"}
        )

        assert saved.status_code == 200
        assert saved.json()["repository_url"] == destination
        _mock_private_repo_check.assert_awaited_once_with(destination, "fixture-replacement", provider="gitlab")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_interleaved_target_change_preserves_verified_pair(
        self, async_client, db_session, _mock_private_repo_check
    ):
        original = "https://git.example.test/group/backup"
        other_destination = "https://other.example.test/group/backup"
        created = await async_client.post(
            BACKUP_CONFIG_URL,
            json={"repository_url": original, "access_token": "fixture-current", "provider": "gitlab"},
        )
        assert created.status_code == 200

        async def change_configuration_during_check(*_args, **_kwargs):
            await db_session.execute(
                update(GitHubBackupConfig)
                .where(GitHubBackupConfig.id == created.json()["id"])
                .values(
                    repository_url=other_destination,
                    # access_token is an encrypting property (issue #605) — a
                    # concurrent save writes the encrypted column directly.
                    _access_token_enc=encrypt_secret("fixture-replacement"),
                )
            )
            await db_session.commit()
            return {"success": True, "is_private": True}

        _mock_private_repo_check.side_effect = change_configuration_during_check
        response = await async_client.patch(
            BACKUP_CONFIG_URL, json={"repository_url": "https://git.example.test/group/new-backup"}
        )

        assert response.status_code == 409
        assert (await async_client.get(BACKUP_CONFIG_URL)).json()["repository_url"] == other_destination

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_config(self, async_client: AsyncClient):
        """Verify GitHub backup config can be created."""
        data = {
            "repository_url": "https://github.com/test/repo",
            "access_token": "ghp_testtoken123",
            "branch": "main",
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "backup_spools": False,
            "backup_archives": False,
            "enabled": True,
        }
        response = await async_client.post("/api/v1/github-backup/config", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["repository_url"] == "https://github.com/test/repo"
        assert result["branch"] == "main"
        assert result["has_token"] is True
        assert result["enabled"] is True
        assert result["backup_spools"] is False
        assert result["backup_archives"] is False
        # Token should not be exposed in response
        assert "access_token" not in result

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_get_config_after_create(self, async_client: AsyncClient):
        """Verify getting config after creation returns the config."""
        # Create config first
        data = {
            "repository_url": "https://github.com/test/getrepo",
            "access_token": "ghp_testtoken456",
            "branch": "develop",
            "schedule_enabled": True,
            "schedule_type": "weekly",
            "backup_kprofiles": True,
            "backup_cloud_profiles": False,
            "backup_settings": True,
            "enabled": True,
        }
        await async_client.post("/api/v1/github-backup/config", json=data)

        # Get config
        response = await async_client.get("/api/v1/github-backup/config")
        assert response.status_code == 200
        result = response.json()
        assert result is not None
        assert result["repository_url"] == "https://github.com/test/getrepo"
        assert result["branch"] == "develop"
        assert result["schedule_type"] == "weekly"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_config_with_spools_and_archives(self, async_client: AsyncClient):
        """Verify config with spool and archive backup enabled."""
        data = {
            "repository_url": "https://github.com/test/spoolarchive",
            "access_token": "ghp_spooltoken",
            "branch": "main",
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": False,
            "backup_settings": False,
            "backup_spools": True,
            "backup_archives": True,
            "enabled": True,
        }
        response = await async_client.post("/api/v1/github-backup/config", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["backup_spools"] is True
        assert result["backup_archives"] is True
        assert result["backup_cloud_profiles"] is False

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_update_config_partial(self, async_client: AsyncClient):
        """Verify partial update of GitHub backup config."""
        # Create config first
        create_data = {
            "repository_url": "https://github.com/test/update",
            "access_token": "ghp_token",
            "branch": "main",
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "backup_spools": False,
            "backup_archives": False,
            "enabled": True,
        }
        await async_client.post("/api/v1/github-backup/config", json=create_data)

        # Partial update
        update_data = {
            "branch": "develop",
            "schedule_enabled": True,
        }
        response = await async_client.patch("/api/v1/github-backup/config", json=update_data)
        assert response.status_code == 200
        result = response.json()
        assert result["branch"] == "develop"
        assert result["schedule_enabled"] is True
        # Original values should be preserved
        assert result["repository_url"] == "https://github.com/test/update"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_update_config_enable_spools_and_archives(self, async_client: AsyncClient):
        """Verify partial update can enable spool and archive backup."""
        # Create config first
        create_data = {
            "repository_url": "https://github.com/test/updatetoggle",
            "access_token": "ghp_toggletoken",
            "branch": "main",
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "backup_spools": False,
            "backup_archives": False,
            "enabled": True,
        }
        await async_client.post("/api/v1/github-backup/config", json=create_data)

        # Enable spools and archives via partial update
        update_data = {
            "backup_spools": True,
            "backup_archives": True,
        }
        response = await async_client.patch("/api/v1/github-backup/config", json=update_data)
        assert response.status_code == 200
        result = response.json()
        assert result["backup_spools"] is True
        assert result["backup_archives"] is True
        # Other values preserved
        assert result["backup_kprofiles"] is True
        assert result["backup_settings"] is False

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_update_config_rejects_disabling_insecure_http_for_stored_http_url(self, async_client: AsyncClient):
        """Verify PATCH rejects leaving a stored HTTP URL without explicit insecure-HTTP allowance."""
        create_data = {
            "repository_url": "http://git.example.com/test/httprepo",
            "access_token": "gitea_token",
            "branch": "main",
            "provider": "gitea",
            "allow_insecure_http": True,
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "backup_spools": False,
            "backup_archives": False,
            "enabled": True,
        }
        create_response = await async_client.post("/api/v1/github-backup/config", json=create_data)
        assert create_response.status_code == 200

        response = await async_client.patch("/api/v1/github-backup/config", json={"allow_insecure_http": False})

        assert response.status_code == 422
        assert "Allow insecure HTTP" in response.json()["detail"]

        stored_response = await async_client.get("/api/v1/github-backup/config")
        assert stored_response.status_code == 200
        stored = stored_response.json()
        assert stored["repository_url"] == "http://git.example.com/test/httprepo"
        assert stored["allow_insecure_http"] is True

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_config(self, async_client: AsyncClient):
        """Verify GitHub backup config can be deleted."""
        # Create config first
        create_data = {
            "repository_url": "https://github.com/test/delete",
            "access_token": "ghp_deletetoken",
            "branch": "main",
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "enabled": True,
        }
        await async_client.post("/api/v1/github-backup/config", json=create_data)

        # Delete
        response = await async_client.delete("/api/v1/github-backup/config")
        assert response.status_code == 200

        # Verify it's deleted
        get_response = await async_client.get("/api/v1/github-backup/config")
        assert get_response.status_code == 200
        assert get_response.json() is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_config_not_found(self, async_client: AsyncClient):
        """Verify deleting non-existent config returns 404."""
        # Make sure no config exists
        await async_client.delete("/api/v1/github-backup/config")

        # Try to delete again
        response = await async_client.delete("/api/v1/github-backup/config")
        assert response.status_code == 404


class TestGitHubBackupPrivateRepoGuard:
    """Refuse to save a config when the target repository is not private.

    PrintOps backups contain MQTT credentials, HA/Prometheus tokens, the
    Bambu Cloud email, and printer access codes via K-profiles — they must
    never be pushed to a public or internal-visibility repository.
    """

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_config_rejects_public_repo(self, async_client: AsyncClient):
        """POST /config returns 400 when the connection test reports is_private=False."""
        with patch(
            "backend.app.services.github_backup.github_backup_service.test_connection",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "message": "Connection successful",
                    "repo_name": "test/public-repo",
                    "permissions": {"push": True},
                    "is_private": False,
                }
            ),
        ):
            response = await async_client.post(
                "/api/v1/github-backup/config",
                json={
                    "repository_url": "https://github.com/test/public-repo",
                    "access_token": "ghp_token",
                    "branch": "main",
                    "schedule_enabled": False,
                    "schedule_type": "daily",
                    "backup_kprofiles": True,
                    "backup_cloud_profiles": True,
                    "backup_settings": True,
                    "enabled": True,
                },
            )

        assert response.status_code == 400
        assert "not private" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_config_rejects_unknown_visibility(self, async_client: AsyncClient):
        """POST /config returns 400 when is_private cannot be determined (None)."""
        with patch(
            "backend.app.services.github_backup.github_backup_service.test_connection",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "message": "Connection successful",
                    "repo_name": "test/repo",
                    "permissions": {"push": True},
                    "is_private": None,
                }
            ),
        ):
            response = await async_client.post(
                "/api/v1/github-backup/config",
                json={
                    "repository_url": "https://github.com/test/repo",
                    "access_token": "ghp_token",
                    "branch": "main",
                    "schedule_enabled": False,
                    "schedule_type": "daily",
                    "backup_kprofiles": True,
                    "backup_cloud_profiles": True,
                    "backup_settings": True,
                    "enabled": True,
                },
            )

        assert response.status_code == 400
        assert "could not confirm" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_config_rejects_failed_connection(self, async_client: AsyncClient):
        """POST /config returns 400 when the connection test itself fails."""
        with patch(
            "backend.app.services.github_backup.github_backup_service.test_connection",
            new=AsyncMock(
                return_value={
                    "success": False,
                    "message": "Invalid access token",
                    "repo_name": None,
                    "permissions": None,
                    "is_private": None,
                }
            ),
        ):
            response = await async_client.post(
                "/api/v1/github-backup/config",
                json={
                    "repository_url": "https://github.com/test/repo",
                    "access_token": "bad-token",
                    "branch": "main",
                    "schedule_enabled": False,
                    "schedule_type": "daily",
                    "backup_kprofiles": True,
                    "backup_cloud_profiles": True,
                    "backup_settings": True,
                    "enabled": True,
                },
            )

        assert response.status_code == 400
        assert "invalid access token" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_patch_rejects_url_change_to_public_repo(self, async_client: AsyncClient):
        """Changing the repository_url on an existing config re-checks privacy."""
        # Initial create succeeds via the default autouse mock (private).
        await async_client.post(
            "/api/v1/github-backup/config",
            json={
                "repository_url": "https://github.com/test/private-repo",
                "access_token": "ghp_token",
                "branch": "main",
                "schedule_enabled": False,
                "schedule_type": "daily",
                "backup_kprofiles": True,
                "backup_cloud_profiles": True,
                "backup_settings": True,
                "enabled": True,
            },
        )

        # Now try to switch to a public repo — must be rejected.
        with patch(
            "backend.app.services.github_backup.github_backup_service.test_connection",
            new=AsyncMock(
                return_value={
                    "success": True,
                    "message": "Connection successful",
                    "repo_name": "test/public-repo",
                    "permissions": {"push": True},
                    "is_private": False,
                }
            ),
        ):
            response = await async_client.patch(
                "/api/v1/github-backup/config",
                json={"repository_url": "https://github.com/test/public-repo"},
            )

        assert response.status_code == 400
        assert "not private" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_patch_skips_check_for_unrelated_fields(self, async_client: AsyncClient):
        """PATCHing a non-target field (e.g. schedule) does NOT re-run the test.

        Without this, every benign toggle would trigger a live API call.
        """
        await async_client.post(
            "/api/v1/github-backup/config",
            json={
                "repository_url": "https://github.com/test/private-repo",
                "access_token": "ghp_token",
                "branch": "main",
                "schedule_enabled": False,
                "schedule_type": "daily",
                "backup_kprofiles": True,
                "backup_cloud_profiles": True,
                "backup_settings": True,
                "enabled": True,
            },
        )

        # Replace the mock with one that would fail if called — proves the
        # PATCH didn't hit test_connection for a schedule-only change.
        mock = AsyncMock(side_effect=AssertionError("test_connection should not be called"))
        with patch(
            "backend.app.services.github_backup.github_backup_service.test_connection",
            new=mock,
        ):
            response = await async_client.patch(
                "/api/v1/github-backup/config",
                json={"schedule_enabled": True},
            )

        assert response.status_code == 200
        mock.assert_not_called()


class TestGitHubBackupStatusAPI:
    """Integration tests for /api/v1/github-backup/status endpoint."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_status_no_config(self, async_client: AsyncClient):
        """Verify status when no config exists."""
        # Ensure no config
        await async_client.delete("/api/v1/github-backup/config")

        response = await async_client.get("/api/v1/github-backup/status")
        assert response.status_code == 200
        result = response.json()
        assert result["configured"] is False
        assert result["enabled"] is False
        assert result["is_running"] is False

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_status_with_config(self, async_client: AsyncClient):
        """Verify status when config exists."""
        # Create config
        create_data = {
            "repository_url": "https://github.com/test/status",
            "access_token": "ghp_statustoken",
            "branch": "main",
            "schedule_enabled": True,
            "schedule_type": "hourly",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "enabled": True,
        }
        await async_client.post("/api/v1/github-backup/config", json=create_data)

        response = await async_client.get("/api/v1/github-backup/status")
        assert response.status_code == 200
        result = response.json()
        assert result["configured"] is True
        assert result["enabled"] is True
        assert result["is_running"] is False
        assert result["next_scheduled_run"] is not None


class TestGitHubBackupLogsAPI:
    """Integration tests for /api/v1/github-backup/logs endpoints."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_logs_no_config(self, async_client: AsyncClient):
        """Verify getting logs when no config exists returns empty list."""
        # Ensure no config
        await async_client.delete("/api/v1/github-backup/config")

        response = await async_client.get("/api/v1/github-backup/logs")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_logs_with_config(self, async_client: AsyncClient):
        """Verify getting logs with config."""
        # Create config
        create_data = {
            "repository_url": "https://github.com/test/logs",
            "access_token": "ghp_logstoken",
            "branch": "main",
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "enabled": True,
        }
        await async_client.post("/api/v1/github-backup/config", json=create_data)

        response = await async_client.get("/api/v1/github-backup/logs")
        assert response.status_code == 200
        # No backups run yet, so empty list
        assert response.json() == []


class TestGitHubBackupTriggerAPI:
    """Integration tests for /api/v1/github-backup/run endpoint."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_trigger_no_config(self, async_client: AsyncClient):
        """Verify triggering backup without config returns 404."""
        # Ensure no config
        await async_client.delete("/api/v1/github-backup/config")

        response = await async_client.post("/api/v1/github-backup/run")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_trigger_disabled_config(self, async_client: AsyncClient):
        """Verify triggering backup with disabled config returns 400."""
        # Create disabled config
        create_data = {
            "repository_url": "https://github.com/test/trigger",
            "access_token": "ghp_triggertoken",
            "branch": "main",
            "schedule_enabled": False,
            "schedule_type": "daily",
            "backup_kprofiles": True,
            "backup_cloud_profiles": True,
            "backup_settings": False,
            "enabled": False,  # Disabled
        }
        await async_client.post("/api/v1/github-backup/config", json=create_data)

        response = await async_client.post("/api/v1/github-backup/run")
        assert response.status_code == 400
        assert "disabled" in response.json()["detail"].lower()


class TestGitConnectionTargets:
    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize("url", ["http://git.home.test:3000/team/backup", "git@git.home.test:team/backup.git"])
    async def test_lan_and_ssh_style_repository_urls_reach_the_provider(
        self, async_client, _mock_private_repo_check, url
    ):
        response = await async_client.post(
            "/api/v1/github-backup/test", json={"repo_url": url, "token": "connection-fixture", "provider": "gitea"}
        )
        assert response.status_code == 200, response.text
        _mock_private_repo_check.assert_awaited_once_with(url, "connection-fixture", provider="gitea")

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "http://169.254.169.254/team/backup",
            "git@100.100.100.200:team/backup.git",
            "https://0x7f000001/team/backup",
            "https://user@github.com/team/backup",
        ],
    )
    async def test_invalid_target_is_refused_before_testing_credentials(
        self, async_client, _mock_private_repo_check, url
    ):
        response = await async_client.post(
            "/api/v1/github-backup/test", json={"repo_url": url, "token": "connection-fixture"}
        )
        assert response.status_code == 422
        _mock_private_repo_check.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_config_and_stored_connection_reject_the_same_metadata_target(
        self, async_client, db_session, _mock_private_repo_check
    ):
        from backend.app.models.github_backup import GitHubBackupConfig

        url = "http://169.254.169.254/team/backup"
        response = await async_client.post(
            "/api/v1/github-backup/config",
            json={"repository_url": url, "access_token": "connection-fixture", "allow_insecure_http": True},
        )
        assert response.status_code == 422
        db_session.add(GitHubBackupConfig(repository_url=url, access_token="connection-fixture"))
        await db_session.commit()

        response = await async_client.post("/api/v1/github-backup/test-stored")
        assert response.status_code == 422
        _mock_private_repo_check.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_connection_refuses_legacy_query_credentials(self, async_client, _mock_private_repo_check):
        response = await async_client.post(
            "/api/v1/github-backup/test",
            params={"repo_url": "https://github.com/team/backup", "token": "query-fixture"},
        )
        assert response.status_code == 422
        _mock_private_repo_check.assert_not_awaited()
