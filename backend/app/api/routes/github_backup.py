"""API routes for GitHub profile backup."""

import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import delete, desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes._url_safety import assert_safe_lan_service_url
from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import DB_SESSION
from backend.app.core.encryption import encrypt_secret
from backend.app.core.permissions import Permission
from backend.app.models.github_backup import GitHubBackupConfig, GitHubBackupLog
from backend.app.models.user import User
from backend.app.schemas.github_backup import (
    REF_PATTERN,
    CloudAccountCounts,
    GitHubBackupConfigCreate,
    GitHubBackupConfigResponse,
    GitHubBackupConfigUpdate,
    GitHubBackupLogResponse,
    GitHubBackupStatus,
    GitHubBackupTriggerResponse,
    GitHubCommitListResponse,
    GitHubRestorePreview,
    GitHubRestoreRequest,
    GitHubRestoreResponse,
    GitHubTestConnectionRequest,
    GitHubTestConnectionResponse,
    RestoreCategory,
)
from backend.app.services.git_providers import get_provider_backend
from backend.app.services.github_backup import github_backup_service
from backend.app.services.github_restore import github_restore_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/github-backup", tags=["github-backup"])


_PUBLIC_REPO_ERROR = (
    "Refusing to save: the target repository is not private. PrintOps backups "
    "include MQTT credentials, Home Assistant tokens, Prometheus tokens, your "
    "Bambu Cloud email, the printer access codes via K-profiles, and other "
    "settings that must not be exposed publicly. Make the repository private "
    "in your provider's UI and try again."
)
_UNKNOWN_VISIBILITY_ERROR = (
    "Refusing to save: could not confirm the target repository is private. "
    "PrintOps backups contain credentials and must never go to a public or "
    "internal-visibility repository. Verify the URL, the access token's scope, "
    "and that your provider exposes the 'private' / 'visibility' field on its "
    "repo API."
)

# The permission that owns each category's rows, required on top of
# github:restore. Backup is its own permission group, so without this a role
# holding only Backup writes — via a restore — rows it cannot write through the
# endpoint that owns them.
#
# Each entry is the permission that endpoint actually gates its writes on:
#
#   * SETTINGS   → PUT /api/v1/settings/ (settings:update)
#   * SPOOLS     → POST/PATCH /api/v1/inventory/spools (inventory:update). Spool
#     rows and their usage history both restore under this category.
#   * ARCHIVES   → archives:update_all, not archives:create. A restore writes
#     rows owned by other users — that is the whole point of carrying
#     created_by_id — and update_all is the permission that means "may write an
#     archive that is not yours". create alone would let an operator with
#     archives:create_own-shaped access seed history onto someone else.
#   * KPROFILES  → POST /api/v1/printers/{id}/kprofiles (kprofiles:update),
#     which is what the restore ultimately calls through set_kprofiles_batch.
#
# Cloud profiles are absent because they are not a restorable category
# (RestoreCategory's docstring).
_CATEGORY_WRITE_PERMISSION = {
    RestoreCategory.SETTINGS: Permission.SETTINGS_UPDATE,
    RestoreCategory.SPOOLS: Permission.INVENTORY_UPDATE,
    RestoreCategory.ARCHIVES: Permission.ARCHIVES_UPDATE_ALL,
    RestoreCategory.KPROFILES: Permission.KPROFILES_UPDATE,
}


def _validate_repository_target(repo_url: str | None) -> None:
    if not repo_url:
        raise HTTPException(422, "Repository URL is required")
    target = repo_url
    if repo_url.startswith("git@"):
        host, separator, repository = repo_url[4:].partition(":")
        if not separator or not repository:
            raise HTTPException(422, "Repository URL must include a repository path")
        target = f"https://{host}/{repository}"
    try:
        parsed = urlsplit(target)
    except ValueError as exc:
        raise HTTPException(422, "Invalid repository URL") from exc
    if parsed.username is not None:
        raise HTTPException(422, "Repository URL must not include credentials")
    try:
        assert_safe_lan_service_url(target, label="Repository URL")
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc


async def _enforce_private_repo(repo_url: str, token: str, provider: str) -> None:
    """Run a test_connection and refuse if the repo is not confirmed private.

    Used by POST and PATCH /config so a backup configuration can never be
    saved against a public repository.
    """
    _validate_repository_target(repo_url)
    result = await github_backup_service.test_connection(repo_url, token, provider=provider)
    if not result.get("success"):
        message = result.get("message") or "Connection test failed"
        raise HTTPException(status_code=400, detail=f"Cannot verify repository: {message}")
    is_private = result.get("is_private")
    if is_private is None:
        raise HTTPException(status_code=400, detail=_UNKNOWN_VISIBILITY_ERROR)
    if is_private is False:
        raise HTTPException(status_code=400, detail=_PUBLIC_REPO_ERROR)


def _credential_scope(repo_url: str, provider: str) -> tuple[str, str, str, int, str] | None:
    """Use the provider's actual API origin and mount path as the token scope."""
    try:
        api_base = urlsplit(get_provider_backend(provider).get_api_base(repo_url))
        if api_base.scheme not in {"http", "https"} or not api_base.hostname or api_base.username is not None:
            return None
        port = api_base.port if api_base.port is not None else (443 if api_base.scheme == "https" else 80)
    except ValueError:
        return None
    return provider, api_base.scheme, api_base.hostname, port, api_base.path.rstrip("/")


async def _count_cloud_accounts(db: AsyncSession) -> tuple[int, int]:
    try:
        bambu, orca = await github_backup_service.cloud_accounts(db)
        return len(bambu), len(orca)
    except Exception:
        logger.warning("Failed to count connected cloud accounts", exc_info=True)
        return 0, 0


@router.get("/cloud-accounts", response_model=CloudAccountCounts)
async def get_cloud_accounts(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Return cloud account counts available for profile backup."""
    bambu, orca = await _count_cloud_accounts(db)
    return CloudAccountCounts(bambu=bambu, orca=orca)


def _config_to_response(config: GitHubBackupConfig) -> dict:
    """Convert config model to response dict."""
    return {
        "id": config.id,
        "repository_url": config.repository_url,
        "has_token": bool(config.access_token),
        "branch": config.branch,
        "provider": config.provider,
        "allow_insecure_http": config.allow_insecure_http,
        "schedule_enabled": config.schedule_enabled,
        "schedule_type": config.schedule_type,
        "backup_kprofiles": config.backup_kprofiles,
        "backup_cloud_profiles": config.backup_cloud_profiles,
        "backup_settings": config.backup_settings,
        "backup_spools": config.backup_spools,
        "backup_archives": config.backup_archives,
        "enabled": config.enabled,
        "last_backup_at": config.last_backup_at,
        "last_backup_status": config.last_backup_status,
        "last_backup_message": config.last_backup_message,
        "last_backup_commit_sha": config.last_backup_commit_sha,
        "next_scheduled_run": config.next_scheduled_run,
        "created_at": config.created_at,
        "updated_at": config.updated_at,
    }


@router.get("/config", response_model=GitHubBackupConfigResponse | None)
async def get_config(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Get the current GitHub backup configuration."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        return None

    return _config_to_response(config)


@router.post("/config", response_model=GitHubBackupConfigResponse)
async def save_config(
    config_data: GitHubBackupConfigCreate,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Create or update GitHub backup configuration.

    Only one configuration is supported. If one exists, it will be updated.
    The target repository must be private — PrintOps backups carry MQTT
    credentials, HA/Prometheus tokens, the Bambu Cloud email, and printer
    access codes (via K-profiles), so a public repo is a hard reject.
    """
    await _enforce_private_repo(
        config_data.repository_url,
        config_data.access_token,
        config_data.provider.value,
    )

    values = config_data.model_dump(mode="json")
    values["next_scheduled_run"] = (
        github_backup_service.calculate_next_run(config_data.schedule_type.value)
        if config_data.schedule_enabled
        else None
    )
    # update().values() and the constructor bypass the encrypting property
    # differently — route the token through the encrypted column explicitly.
    token_enc = encrypt_secret(values.pop("access_token")) or ""
    config = await db.scalar(select(GitHubBackupConfig).limit(1))

    if config:
        # A full save writes the verified target and supplied credential together.
        saved = await db.scalar(
            update(GitHubBackupConfig)
            .where(GitHubBackupConfig.id == config.id)
            .values(**values, _access_token_enc=token_enc)
            .returning(GitHubBackupConfig.id)
        )
        if saved is None:
            raise HTTPException(409, "Backup configuration changed. Reload and retry.")
    else:
        config = GitHubBackupConfig(**values)
        config._access_token_enc = token_enc
        db.add(config)

    await db.commit()
    await db.refresh(config)
    logger.info("Saved Git backup config: %s", config.repository_url)

    return _config_to_response(config)


@router.patch("/config", response_model=GitHubBackupConfigResponse)
async def update_config(
    update_data: GitHubBackupConfigUpdate,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Partially update GitHub backup configuration."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=404, detail="No configuration found")

    update_dict = update_data.model_dump(mode="json", exclude_unset=True)
    if not update_dict:
        return _config_to_response(config)

    # Validate HTTP URL restriction when the URL policy is being changed. This avoids blocking unrelated autosaves
    # for legacy configs that already contain an HTTP URL.
    if "repository_url" in update_dict or "allow_insecure_http" in update_dict:
        url_to_check = update_dict.get("repository_url", config.repository_url)
        effective_allow_http = update_dict.get("allow_insecure_http", config.allow_insecure_http)
        if url_to_check and url_to_check.startswith("http://") and not effective_allow_http:
            raise HTTPException(
                status_code=422,
                detail="This URL uses HTTP instead of HTTPS. Enable 'Allow insecure HTTP' if your instance does not use TLS.",
            )

    query = update(GitHubBackupConfig).where(GitHubBackupConfig.id == config.id)
    if {"repository_url", "access_token", "provider"} & update_dict.keys():
        repo_url = update_dict.get("repository_url", config.repository_url)
        provider = update_dict.get("provider", config.provider)
        token = update_dict.get("access_token")
        if token is None:
            old_scope = _credential_scope(config.repository_url, config.provider)
            if old_scope is None or old_scope != _credential_scope(repo_url, provider):
                raise HTTPException(422, "Enter an access token for the new backup provider or server.")
            token = config.access_token
        if not token.strip():
            raise HTTPException(422, "An access token is required to verify the backup repository.")
        await _enforce_private_repo(repo_url, token, provider)
        # A concurrent save must not pair this target with a different token.
        # Compare the stored ciphertext columns — the access_token property is
        # not usable as a SQL expression.
        query = query.where(
            GitHubBackupConfig.repository_url == config.repository_url,
            GitHubBackupConfig.provider == config.provider,
            GitHubBackupConfig._access_token_enc == config._access_token_enc,
            GitHubBackupConfig.allow_insecure_http == config.allow_insecure_http,
        )
    elif "allow_insecure_http" in update_dict:
        query = query.where(GitHubBackupConfig.repository_url == config.repository_url)

    if "schedule_enabled" in update_dict or "schedule_type" in update_dict:
        schedule_enabled = update_dict.get("schedule_enabled", config.schedule_enabled)
        schedule_type = update_dict.get("schedule_type", config.schedule_type)
        update_dict["next_scheduled_run"] = (
            github_backup_service.calculate_next_run(schedule_type) if schedule_enabled else None
        )

    # Route the token through the encrypted column: update().values() would
    # resolve the raw "access_token" column name and store plaintext. A null
    # token means "keep the saved credential" (validated above).
    token_update = update_dict.pop("access_token", None)
    if token_update is not None:
        update_dict["_access_token_enc"] = encrypt_secret(token_update)

    saved = await db.scalar(query.values(**update_dict).returning(GitHubBackupConfig.id))
    if saved is None:
        raise HTTPException(409, "Backup configuration changed. Reload and retry.")
    await db.commit()
    await db.refresh(config)

    logger.info("Updated GitHub backup config: %s", config.repository_url)

    return _config_to_response(config)


@router.delete("/config")
async def delete_config(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Delete the GitHub backup configuration and all logs."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=404, detail="No configuration found")

    await db.delete(config)
    await db.commit()

    logger.info("Deleted GitHub backup config")

    return {"message": "Configuration deleted"}


@router.post("/test", response_model=GitHubTestConnectionResponse)
async def test_connection(
    request: GitHubTestConnectionRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Test Git provider connection without exposing credentials in the URL."""
    repo_url = request.repo_url.strip()
    _validate_repository_target(repo_url)
    result = await github_backup_service.test_connection(
        repo_url,
        request.token,
        provider=request.provider,
    )
    return GitHubTestConnectionResponse(**result)


@router.post("/test-stored", response_model=GitHubTestConnectionResponse)
async def test_stored_connection(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Test GitHub connection using stored configuration."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=404, detail="No configuration found")

    if not config.access_token:
        raise HTTPException(status_code=400, detail="No access token configured")

    _validate_repository_target(config.repository_url)
    test_result = await github_backup_service.test_connection(
        config.repository_url,
        config.access_token,
        provider=config.provider,
    )
    return GitHubTestConnectionResponse(**test_result)


@router.post("/run", response_model=GitHubBackupTriggerResponse)
async def trigger_backup(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Manually trigger a backup."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=404, detail="No configuration found. Configure backup first.")

    if not config.enabled:
        raise HTTPException(status_code=400, detail="Backup is disabled")

    backup_result = await github_backup_service.run_backup(config.id, trigger="manual")

    return GitHubBackupTriggerResponse(**backup_result)


@router.get("/status", response_model=GitHubBackupStatus)
async def get_status(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Get current backup status."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        return GitHubBackupStatus(
            configured=False,
            enabled=False,
            is_running=False,
            progress=None,
            last_backup_at=None,
            last_backup_status=None,
            next_scheduled_run=None,
        )

    return GitHubBackupStatus(
        configured=True,
        enabled=config.enabled,
        is_running=github_backup_service.is_running,
        restore_running=github_restore_service.is_running,
        progress=github_backup_service.progress or github_restore_service.progress,
        last_backup_at=config.last_backup_at,
        last_backup_status=config.last_backup_status,
        next_scheduled_run=config.next_scheduled_run,
    )


@router.get("/commits", response_model=GitHubCommitListResponse)
async def list_commits(
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_RESTORE),
):
    """List recent backup commits so the user can pick one to restore from."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=404, detail="No configuration found. Configure backup first.")

    commit_result = await github_restore_service.list_commits(config, limit=limit)
    return GitHubCommitListResponse(**commit_result)


@router.get("/restore/preview", response_model=GitHubRestorePreview)
async def preview_restore(
    ref: str = Query(default="HEAD", pattern=REF_PATTERN),
    db: AsyncSession = DB_SESSION,
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_RESTORE),
):
    """Report which categories a given backup commit contains."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=404, detail="No configuration found. Configure backup first.")

    preview = await github_restore_service.preview(
        db, config, ref=ref, as_admin=current_user is None or current_user.is_admin
    )
    return GitHubRestorePreview(**preview)


@router.post("/restore", response_model=GitHubRestoreResponse)
async def restore_backup(
    request: GitHubRestoreRequest,
    db: AsyncSession = DB_SESSION,
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_RESTORE),
):
    """Restore selected categories from one backup commit.

    Note there is no private-repo gate here, unlike the config endpoints: that
    check exists to stop credentials leaving the instance, and this path only
    reads. A config can only be saved against a private repo anyway.

    Every category needs the permission that owns the rows it writes, on top of
    ``github:restore`` — see ``_CATEGORY_WRITE_PERMISSION`` and the check below.
    """
    if current_user is not None:
        # Each category rewrites rows some other endpoint already owns, and
        # Backup is its own permission group — so a role holding only Backup
        # could otherwise write, through a restore, what it cannot write through
        # the endpoint that owns them. This module already makes that argument;
        # it is why the four protected auth keys are refused outright.
        #
        # current_user is None only when auth is disabled: github:restore is in
        # _APIKEY_DENIED_PERMISSIONS, so an API key never gets past the
        # dependency to reach this line.
        missing = sorted(
            {
                permission.value
                for category, permission in _CATEGORY_WRITE_PERMISSION.items()
                if category in request.categories and not current_user.has_all_permissions(permission.value)
            }
        )
        if missing:
            raise HTTPException(
                status_code=403,
                detail=f"Missing required permissions: {', '.join(missing)}",
            )

    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=404, detail="No configuration found. Configure backup first.")

    restore_result = await github_restore_service.run_restore(
        config.id,
        ref=request.ref,
        categories=request.categories,
        overwrite_existing=request.overwrite_existing,
        as_admin=current_user is None or current_user.is_admin,
    )
    return GitHubRestoreResponse(**restore_result)


@router.get("/logs", response_model=list[GitHubBackupLogResponse])
async def get_logs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Get backup logs."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        return []

    logs_result = await db.execute(
        select(GitHubBackupLog)
        .where(GitHubBackupLog.config_id == config.id)
        .order_by(desc(GitHubBackupLog.started_at))
        .offset(offset)
        .limit(limit)
    )
    logs = logs_result.scalars().all()

    return [
        GitHubBackupLogResponse(
            id=log.id,
            config_id=log.config_id,
            started_at=log.started_at,
            completed_at=log.completed_at,
            status=log.status,
            trigger=log.trigger,
            commit_sha=log.commit_sha,
            files_changed=log.files_changed,
            error_message=log.error_message,
        )
        for log in logs
    ]


@router.delete("/logs")
async def clear_logs(
    keep_last: int = Query(default=10, ge=0, le=100, description="Number of recent logs to keep"),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.GITHUB_BACKUP),
):
    """Clear backup logs, optionally keeping the most recent entries."""
    result = await db.execute(select(GitHubBackupConfig).limit(1))
    config = result.scalar_one_or_none()

    if not config:
        return {"deleted": 0, "message": "No configuration found"}

    if keep_last > 0:
        # Get IDs to keep
        keep_result = await db.execute(
            select(GitHubBackupLog.id)
            .where(GitHubBackupLog.config_id == config.id)
            .order_by(desc(GitHubBackupLog.started_at))
            .limit(keep_last)
        )
        keep_ids = [row[0] for row in keep_result.fetchall()]

        if keep_ids:
            delete_result = await db.execute(
                delete(GitHubBackupLog).where(
                    GitHubBackupLog.config_id == config.id, GitHubBackupLog.id.not_in(keep_ids)
                )
            )
        else:
            delete_result = await db.execute(delete(GitHubBackupLog).where(GitHubBackupLog.config_id == config.id))
    else:
        delete_result = await db.execute(delete(GitHubBackupLog).where(GitHubBackupLog.config_id == config.id))

    await db.commit()

    deleted_count = delete_result.rowcount
    logger.info("Deleted %s GitHub backup logs (kept %s)", deleted_count, keep_last)

    return {"deleted": deleted_count, "message": f"Deleted {deleted_count} logs"}
