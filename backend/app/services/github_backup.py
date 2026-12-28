"""GitHub backup service for printer profiles.

Handles scheduled and on-demand backups of K-profiles and cloud profiles to GitHub.
"""

import asyncio
import base64
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath

import httpx
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.database import async_session
from backend.app.core.logging_filters import redact_refused_headers
from backend.app.core.paths import resolve_data_dir
from backend.app.models.archive import PrintArchive
from backend.app.models.commercial_document import (
    CommercialDocument,
    CommercialDocumentLine,
    DocumentArtifact,
    DocumentNumberReservation,
    DocumentRelation,
    DocumentSnapshot,
)
from backend.app.models.document_audit import DocumentAuditEvent
from backend.app.models.document_configuration import (
    ConfigurationPublication,
    CustomerDocumentPreference,
    DocumentBasicPolicy,
    DocumentConfiguration,
    DocumentContentPolicy,
    DocumentTextBlock,
    DunningPolicy,
    DunningStage,
    EInvoicePolicy,
    PaymentPolicy,
    TaxPolicy,
)
from backend.app.models.document_layout import (
    DocumentLayoutAsset,
    DocumentLayoutAssetLink,
    DocumentLayoutAuditReceipt,
    DocumentLayoutConfiguration,
    DocumentLayoutPublication,
    LayoutFooterRules,
    LayoutHeaderRules,
    LayoutNotesRules,
    LayoutPageRules,
    LayoutPositionRules,
    LayoutTechnicalRules,
    LayoutTitleRules,
    LayoutTotalsRules,
    LayoutTypographyRules,
)
from backend.app.models.github_backup import GitHubBackupConfig, GitHubBackupLog
from backend.app.models.number_sequence import NumberSequence
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_usage_history import SpoolUsageHistory
from backend.app.models.user import User
from backend.app.services.git_providers.factory import get_provider_backend
from backend.app.services.github_restore_settings import is_git_backup_setting_key
from backend.app.services.printer_manager import printer_manager
from backend.app.services.secret_fields import (
    SECRET_PLACEHOLDER,
    URL_USERINFO_PATTERN,
    is_secret_setting_key,
    mask_slicer_preset,
)

logger = logging.getLogger(__name__)

_BAMBU_PRESET_TYPES = {
    "filament": "filament",
    "printer": "printer",
    "print": "process",
}
_BAMBU_DETAIL_MAX_RETRIES = 3
_BAMBU_DETAIL_THROTTLE_SECONDS = 0.25
_LEGACY_CLOUD_PROFILE_PATHS = (
    "cloud_profiles/filament.json",
    "cloud_profiles/printer.json",
    "cloud_profiles/process.json",
)


def _is_bambu_detail_retryable(exc: Exception) -> bool:
    text = str(exc).lower()
    return "429" in text or "rate limit" in text or "too many requests" in text


def _bambu_preset_record(setting_id: str, our_type: str, entry: dict, detail: dict) -> dict:
    return {
        "setting_id": str(setting_id),
        "name": detail.get("name") or entry.get("name") or "Unknown",
        "type": our_type,
        "version": detail.get("version") or entry.get("version"),
        "updated_time": entry.get("updated_time"),
        "base_id": detail.get("base_id"),
        "filament_id": detail.get("filament_id"),
        "setting": mask_slicer_preset(detail.get("setting") or {}),
    }


# Schedule intervals in seconds
SCHEDULE_INTERVALS = {
    "hourly": 3600,
    "daily": 86400,
    "weekly": 604800,
}

_PROVIDER_DISPLAY_NAMES = {
    "github": "GitHub",
    "gitlab": "GitLab",
    "gitea": "Gitea",
    "forgejo": "Forgejo",
}


def _redact_provider_result(result: dict) -> dict:
    return {key: redact_refused_headers(value) if isinstance(value, str) else value for key, value in result.items()}


class GitHubBackupService:
    """Service for backing up profiles to GitHub."""

    def __init__(self):
        self._scheduler_task: asyncio.Task | None = None
        self._check_interval = 60  # Check every minute for scheduled runs
        self._running_backup: bool = False
        self._backup_progress: str | None = None
        self._http_client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=60.0)
        return self._http_client

    async def start_scheduler(self):
        """Start the background scheduler loop."""
        if self._scheduler_task is not None:
            return
        logger.info("Starting GitHub backup scheduler")
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    def stop_scheduler(self):
        """Stop the scheduler."""
        if self._scheduler_task:
            self._scheduler_task.cancel()
            self._scheduler_task = None
            logger.info("Stopped GitHub backup scheduler")

    async def _scheduler_loop(self):
        """Main scheduler loop - checks for due backups."""
        while True:
            try:
                await asyncio.sleep(self._check_interval)
                await self._check_scheduled_backups()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in GitHub backup scheduler")
                await asyncio.sleep(60)

    async def _check_scheduled_backups(self):
        """Check if any scheduled backups are due."""
        async with async_session() as db:
            result = await db.execute(
                select(GitHubBackupConfig).where(
                    GitHubBackupConfig.enabled == True,  # noqa: E712
                    GitHubBackupConfig.schedule_enabled == True,  # noqa: E712
                )
            )
            configs = result.scalars().all()

            now = datetime.now(timezone.utc)
            for config in configs:
                # Handle both naive (from DB) and aware datetimes
                next_run = config.next_scheduled_run
                if next_run and next_run.tzinfo is None:
                    next_run = next_run.replace(tzinfo=timezone.utc)
                if next_run and next_run <= now:
                    logger.info("Running scheduled backup for config %s", config.id)
                    await self.run_backup(config.id, trigger="scheduled")

    def calculate_next_run(self, schedule_type: str, from_time: datetime | None = None) -> datetime:
        """Calculate the next scheduled run time."""
        now = from_time or datetime.now(timezone.utc)
        interval = SCHEDULE_INTERVALS.get(schedule_type, SCHEDULE_INTERVALS["daily"])
        return now + timedelta(seconds=interval)

    async def test_connection(self, repo_url: str, token: str, provider: str = "github") -> dict:
        """Test connection and permissions for the given provider."""
        backend = get_provider_backend(provider)
        client = await self._get_client()
        return _redact_provider_result(await backend.test_connection(repo_url, token, client))

    async def run_backup(self, config_id: int, trigger: str = "manual") -> dict:
        """Run a backup operation.

        Args:
            config_id: ID of the backup configuration
            trigger: "manual" or "scheduled"

        Returns:
            dict with success, message, log_id, commit_sha, files_changed
        """
        # Everything from here to `self._running_backup = True` must stay
        # await-free. Both flags are plain bools and both callers are coroutines
        # on one event loop, so with no suspension point in between the loop
        # cannot run the restore service's mirror-image region (see
        # github_restore.run_restore) in the gap — whichever gets here first sets
        # its flag before the other can read it. Adding an `await` inside this
        # block reintroduces the check-then-set race and lets a backup and a
        # restore run at once.
        if self._running_backup:
            return {"success": False, "message": "A backup is already running", "log_id": None}

        # Imported locally to avoid a module-level import cycle — the restore
        # service imports this module's singleton to take the mirror-image lock.
        # A restore rewrites the same tables this collector reads and publishes
        # K-profiles to the same printers, so the two must not interleave.
        # (A local `import` of an already-loaded module is not a suspension
        # point, so it does not break the await-free rule above.)
        from backend.app.services.github_restore import github_restore_service

        if github_restore_service.is_running:
            return {
                "success": False,
                "message": "A restore is currently running. Wait for it to finish before backing up.",
                "log_id": None,
            }

        self._running_backup = True
        log_id = None

        try:
            async with async_session() as db:
                # Get config
                result = await db.execute(select(GitHubBackupConfig).where(GitHubBackupConfig.id == config_id))
                config = result.scalar_one_or_none()

                if not config:
                    return {"success": False, "message": "Configuration not found", "log_id": None}

                if not config.enabled:
                    return {"success": False, "message": "Backup is disabled", "log_id": None}

                # Defense in depth: re-verify the repo is private before each
                # push. The save endpoint already enforces this on every config
                # change, but a user can flip a repo from private to public in
                # GitHub's UI between configuration and the next scheduled run.
                test_result = await self.test_connection(
                    config.repository_url, config.access_token, provider=config.provider
                )
                if not test_result.get("success") or test_result.get("is_private") is not True:
                    visibility_note = (
                        "the target repository is no longer private"
                        if test_result.get("is_private") is False
                        else "could not confirm the target repository is private"
                    )
                    abort_message = (
                        f"Backup aborted: {visibility_note}. PrintOps backups carry credentials "
                        "and are refused for any non-private target. Make the repository private "
                        "to resume scheduled backups."
                    )
                    log = GitHubBackupLog(
                        config_id=config_id,
                        status="failed",
                        trigger=trigger,
                        completed_at=datetime.now(timezone.utc),
                        error_message=abort_message,
                    )
                    db.add(log)
                    config.last_backup_at = datetime.now(timezone.utc)
                    config.last_backup_status = "failed"
                    config.last_backup_message = abort_message
                    if config.schedule_enabled:
                        config.next_scheduled_run = self.calculate_next_run(config.schedule_type)
                    await db.commit()
                    await db.refresh(log)
                    logger.warning(
                        "Backup aborted for config %s: repo not private (is_private=%r, success=%r)",
                        config_id,
                        test_result.get("is_private"),
                        test_result.get("success"),
                    )
                    return {
                        "success": False,
                        "message": abort_message,
                        "log_id": log.id,
                    }

                # Create log entry
                log = GitHubBackupLog(config_id=config_id, status="running", trigger=trigger)
                db.add(log)
                await db.commit()
                await db.refresh(log)
                log_id = log.id

                try:
                    # Collect backup data
                    self._backup_progress = "Collecting profiles..."
                    backup_data = await self._collect_backup_data(db, config)

                    if not backup_data:
                        # No data to backup
                        log.status = "skipped"
                        log.completed_at = datetime.now(timezone.utc)
                        log.error_message = "No data to backup"
                        config.last_backup_at = datetime.now(timezone.utc)
                        config.last_backup_status = "skipped"
                        config.last_backup_message = "No data to backup"
                        if config.schedule_enabled:
                            config.next_scheduled_run = self.calculate_next_run(config.schedule_type)
                        await db.commit()
                        return {
                            "success": True,
                            "message": "No data to backup",
                            "log_id": log_id,
                            "commit_sha": None,
                            "files_changed": 0,
                        }

                    provider_name = _PROVIDER_DISPLAY_NAMES.get(config.provider, config.provider)
                    self._backup_progress = f"Pushing to {provider_name}..."
                    push_result = _redact_provider_result(await self._push_to_provider(config, backup_data))

                    # Update log and config
                    log.status = push_result["status"]
                    log.completed_at = datetime.now(timezone.utc)
                    log.commit_sha = push_result.get("commit_sha")
                    log.files_changed = push_result.get("files_changed", 0)
                    log.error_message = push_result.get("error")

                    config.last_backup_at = datetime.now(timezone.utc)
                    config.last_backup_status = push_result["status"]
                    config.last_backup_message = push_result.get("message", "")
                    config.last_backup_commit_sha = push_result.get("commit_sha")

                    if config.schedule_enabled:
                        config.next_scheduled_run = self.calculate_next_run(config.schedule_type)

                    await db.commit()

                    return {
                        "success": push_result["status"] in ("success", "skipped"),
                        "message": push_result.get("message", "Backup completed"),
                        "log_id": log_id,
                        "commit_sha": push_result.get("commit_sha"),
                        "files_changed": push_result.get("files_changed", 0),
                    }

                except Exception as e:
                    logger.exception("Backup failed")
                    error = redact_refused_headers(str(e))
                    log.status = "failed"
                    log.completed_at = datetime.now(timezone.utc)
                    log.error_message = error

                    config.last_backup_at = datetime.now(timezone.utc)
                    config.last_backup_status = "failed"
                    config.last_backup_message = error

                    if config.schedule_enabled:
                        config.next_scheduled_run = self.calculate_next_run(config.schedule_type)

                    await db.commit()
                    return {
                        "success": False,
                        "message": error,
                        "log_id": log_id,
                        "commit_sha": None,
                        "files_changed": 0,
                    }

        finally:
            self._running_backup = False
            self._backup_progress = None

    async def _collect_backup_data(self, db: AsyncSession, config: GitHubBackupConfig) -> dict:
        """Collect data to backup based on config settings.

        Returns dict with structure:
        {
            "backup_metadata.json": {...},
            "kprofiles/{serial}/{nozzle}.json": {...},
            "cloud_profiles/bambu/{account}/{filament,printer,process}.json": {...},
            "settings/app_settings.json": {...},
        }
        """
        files: dict[str, dict | list] = {}

        # Metadata file (no timestamps - git tracks file history)
        metadata = {
            "version": "1.0",
            "backup_type": "printops_profiles",
            "contents": {
                "kprofiles": config.backup_kprofiles,
                "cloud_profiles": config.backup_cloud_profiles,
                "settings": config.backup_settings,
                "commercial_documents": config.backup_settings,
                "spools": config.backup_spools,
                "archives": config.backup_archives,
            },
        }
        files["backup_metadata.json"] = metadata

        # Collect K-profiles from all connected printers
        if config.backup_kprofiles:
            self._backup_progress = "Collecting K-profiles from printers..."
            await self._collect_kprofiles(db, files)

        # Collect cloud profiles
        if config.backup_cloud_profiles:
            self._backup_progress = "Collecting cloud profiles from Bambu Cloud..."
            for legacy_path in _LEGACY_CLOUD_PROFILE_PATHS:
                files[legacy_path] = None
            cloud_summary = await self._collect_cloud_profiles(db, files)
            collected = bool(cloud_summary.get("bambu"))
            metadata["contents"]["cloud_profiles"] = collected
            if collected:
                metadata["cloud_profiles"] = cloud_summary

        # Collect app settings
        if config.backup_settings:
            self._backup_progress = "Collecting app settings..."
            await self._collect_settings(db, files)
            self._backup_progress = "Collecting commercial document evidence..."
            await self._collect_commercial_evidence(db, files)

        # Collect spool inventory
        if config.backup_spools:
            self._backup_progress = "Collecting spool inventory..."
            await self._collect_spools(db, files)

        # Collect print archives
        if config.backup_archives:
            self._backup_progress = "Collecting print archives..."
            await self._collect_archives(db, files)

        return files

    async def _collect_kprofiles(self, db: AsyncSession, files: dict):
        """Collect K-profiles from all connected printers."""
        result = await db.execute(select(Printer).where(Printer.is_active == True))  # noqa: E712
        printers = result.scalars().all()

        nozzle_diameters = ["0.2", "0.4", "0.6", "0.8"]

        for printer in printers:
            client = printer_manager.get_client(printer.id)
            if not client or not client.state.connected:
                continue

            serial = printer.serial_number
            printer_profiles = {}

            for nozzle in nozzle_diameters:
                try:
                    profiles = await client.get_kprofiles(nozzle_diameter=nozzle)
                    if profiles:
                        profile_data = {
                            "version": "1.0",
                            "printer_name": printer.name,
                            "printer_serial": serial,
                            "nozzle_diameter": nozzle,
                            "profiles": [
                                {
                                    "slot_id": p.slot_id,
                                    "name": p.name,
                                    "k_value": p.k_value,
                                    "filament_id": p.filament_id,
                                    "nozzle_id": p.nozzle_id,
                                    "extruder_id": p.extruder_id,
                                    "setting_id": p.setting_id,
                                    "n_coef": p.n_coef,
                                }
                                for p in profiles
                            ],
                        }
                        files[f"kprofiles/{serial}/{nozzle}.json"] = profile_data
                        printer_profiles[nozzle] = len(profiles)
                except Exception as e:
                    logger.warning("Failed to get K-profiles for printer %s nozzle %s: %s", serial, nozzle, e)

            if printer_profiles:
                logger.info("Collected K-profiles for %s: %s", serial, printer_profiles)

    async def cloud_accounts(self, db: AsyncSession) -> tuple[list[tuple[str, User | None]], list]:
        """Enumerate connected cloud accounts as backup account keys.

        Bambu Cloud credentials may live globally (auth off) and/or on user
        rows (auth on). Read both so auth toggles do not silently drop profiles.
        """
        from backend.app.api.routes.cloud import get_stored_token

        bambu: list[tuple[str, User | None]] = []
        global_token, _, _ = await get_stored_token(db, None)
        if global_token:
            bambu.append(("global", None))

        result = await db.execute(select(User).where(User._cloud_token_enc.isnot(None)))
        for user in result.scalars().all():
            bambu.append((f"user-{user.id}", user))

        return bambu, []

    async def _collect_cloud_profiles(self, db: AsyncSession, files: dict) -> dict:
        """Collect Bambu Cloud profiles from every connected account."""
        summary: dict = {"bambu": {}}
        bambu_accounts, _ = await self.cloud_accounts(db)
        if not bambu_accounts:
            logger.warning("Cloud profiles are enabled for backup, but no Bambu Cloud account is connected")
            return summary

        for account_key, user in bambu_accounts:
            counts = await self._collect_bambu_profiles(db, files, account_key, user)
            if counts:
                summary["bambu"][account_key] = counts

        if not summary["bambu"]:
            logger.warning(
                "Cloud profiles are enabled and %d Bambu Cloud account(s) are connected, but no presets were collected",
                len(bambu_accounts),
            )
        else:
            logger.info("Collected Bambu Cloud profiles: %s", summary["bambu"])
        return summary

    async def _fetch_bambu_setting_detail_with_retry(self, cloud, setting_id: str, account_key: str) -> dict:
        """Fetch one preset detail with light pacing and retry for Bambu rate limits."""
        delay = _BAMBU_DETAIL_THROTTLE_SECONDS
        for attempt in range(1, _BAMBU_DETAIL_MAX_RETRIES + 1):
            try:
                detail = await cloud.get_setting_detail(setting_id)
                if delay > 0:
                    await asyncio.sleep(delay)
                return detail
            except Exception as exc:
                if not _is_bambu_detail_retryable(exc) or attempt >= _BAMBU_DETAIL_MAX_RETRIES:
                    raise
                logger.warning(
                    "Bambu Cloud preset detail fetch was rate limited for %s on %s; retrying attempt %d/%d",
                    setting_id,
                    account_key,
                    attempt + 1,
                    _BAMBU_DETAIL_MAX_RETRIES,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                delay *= 2
        raise RuntimeError(f"Could not fetch Bambu Cloud preset {setting_id}")

    async def _collect_bambu_profiles(
        self,
        db: AsyncSession,
        files: dict,
        account_key: str,
        user: User | None,
    ) -> dict:
        """Collect one Bambu Cloud account's private custom presets."""
        from backend.app.api.routes.cloud import build_authenticated_cloud

        cloud = await build_authenticated_cloud(db, user=user)
        if cloud is None or not cloud.is_authenticated:
            if cloud is not None:
                await cloud.close()
            logger.info("Bambu Cloud not authenticated for %s, skipping", account_key)
            return {}

        counts: dict = {}
        try:
            settings = await cloud.get_slicer_settings()
            if not isinstance(settings, dict) or not settings:
                logger.warning("Bambu Cloud returned no slicer settings for %s", account_key)
                return {}

            failures: list[str] = []
            for api_key, our_type in _BAMBU_PRESET_TYPES.items():
                type_data = settings.get(api_key)
                if not isinstance(type_data, dict):
                    continue
                private = type_data.get("private")
                if not isinstance(private, list) or not private:
                    continue

                profiles = []
                for entry in private:
                    setting_id = entry.get("setting_id") or entry.get("id")
                    if not setting_id:
                        continue
                    try:
                        detail = await self._fetch_bambu_setting_detail_with_retry(cloud, str(setting_id), account_key)
                    except Exception as e:
                        failures.append(str(setting_id))
                        logger.warning(
                            "Failed to fetch Bambu Cloud preset %s (%s) for %s: %s",
                            setting_id,
                            entry.get("name", "unnamed"),
                            account_key,
                            e,
                        )
                        continue
                    profiles.append(_bambu_preset_record(str(setting_id), our_type, entry, detail))

                if failures:
                    raise RuntimeError(
                        f"Could not complete Bambu Cloud profile backup for {account_key}; "
                        f"failed preset detail fetches: {', '.join(failures)}"
                    )

                if profiles:
                    files[f"cloud_profiles/bambu/{account_key}/{our_type}.json"] = {
                        "version": "2.0",
                        "cloud": "bambu",
                        "type": our_type,
                        "profiles": profiles,
                    }
                    counts[our_type] = len(profiles)

            return counts
        finally:
            await cloud.close()

    async def _collect_settings(self, db: AsyncSession, files: dict):
        """Collect app settings."""
        result = await db.execute(select(Settings))
        settings = result.scalars().all()

        settings_data = {}
        for setting in settings:
            if not is_git_backup_setting_key(setting.key):
                continue
            if is_secret_setting_key(setting.key):
                # Retain only credential presence for restore checks on dependent toggles.
                settings_data[setting.key] = SECRET_PLACEHOLDER if (setting.value or "").strip() else setting.value
            elif not URL_USERINFO_PATTERN.search(setting.value or ""):
                settings_data[setting.key] = setting.value

        files["settings/app_settings.json"] = {
            "version": "1.0",
            "settings": settings_data,
        }

    @staticmethod
    def _evidence_value(value):
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, bytes):
            return {"encoding": "base64", "content": base64.b64encode(value).decode("ascii")}
        return value

    async def _collect_commercial_evidence(self, db: AsyncSession, files: dict) -> None:
        """Collect portable relational and binary evidence for private Git backups."""
        models = (
            NumberSequence,
            DocumentConfiguration,
            DocumentBasicPolicy,
            PaymentPolicy,
            DunningPolicy,
            DunningStage,
            DocumentTextBlock,
            DocumentContentPolicy,
            TaxPolicy,
            EInvoicePolicy,
            CustomerDocumentPreference,
            ConfigurationPublication,
            DocumentLayoutConfiguration,
            LayoutPageRules,
            LayoutTypographyRules,
            LayoutHeaderRules,
            LayoutTitleRules,
            LayoutPositionRules,
            LayoutTotalsRules,
            LayoutTechnicalRules,
            LayoutNotesRules,
            LayoutFooterRules,
            DocumentLayoutAsset,
            DocumentLayoutAssetLink,
            DocumentLayoutPublication,
            DocumentLayoutAuditReceipt,
            CommercialDocument,
            CommercialDocumentLine,
            DocumentRelation,
            DocumentSnapshot,
            DocumentArtifact,
            DocumentNumberReservation,
            DocumentAuditEvent,
        )
        table_counts: dict[str, int] = {}

        def table_value(model, row, column):
            value = getattr(row, column.name)
            is_storage_path = (model is DocumentArtifact and column.name == "storage_path") or (
                model is DocumentLayoutAsset and column.name == "storage_key"
            )
            if is_storage_path and value is not None:
                raw_path = str(value)
                posix_path = PurePosixPath(raw_path)
                windows_path = PureWindowsPath(raw_path)
                if (
                    posix_path.is_absolute()
                    or windows_path.is_absolute()
                    or ".." in posix_path.parts
                    or ".." in windows_path.parts
                ):
                    return None
            if model is DocumentArtifact and column.name == "content":
                return None
            return self._evidence_value(value)

        artifacts: list[DocumentArtifact] = []
        layout_assets: list[DocumentLayoutAsset] = []
        for model in models:
            rows = list((await db.execute(select(model))).scalars().all())
            if model is DocumentArtifact:
                artifacts = rows
            elif model is DocumentLayoutAsset:
                layout_assets = rows
            table_counts[model.__tablename__] = len(rows)
            files[f"documents/tables/{model.__tablename__}.json"] = {
                "schema_version": 1,
                "table": model.__tablename__,
                "rows": [
                    {column.name: table_value(model, row, column) for column in model.__table__.columns} for row in rows
                ],
            }

        from backend.app.services.local_backup import _ruleset_manifest

        binary_entries: dict[str, dict] = {}

        def add_binary(path: str, content: bytes, **metadata) -> None:
            digest = sha256(content).hexdigest()
            files[path] = content
            expected_hash = metadata.get("database_sha256")
            binary_entries[path] = {
                "path": path,
                "sha256": digest,
                "size": len(content),
                "integrity_status": ("valid" if expected_hash is None or expected_hash == digest else "invalid"),
                **metadata,
            }

        files[".gitattributes"] = b"documents/binary/** -text\n"
        data_root = resolve_data_dir().resolve()
        for artifact in artifacts:
            content: bytes | None = None
            suffix = ""
            if artifact.storage_path:
                source = (data_root / artifact.storage_path).resolve()
                if source.is_relative_to(data_root) and source.is_file():
                    content = source.read_bytes()
                    suffix = source.suffix
            elif artifact.content is not None:
                content = bytes(artifact.content)
            if content is None:
                continue
            if not suffix:
                suffix = {
                    "application/pdf": ".pdf",
                    "application/xml": ".xml",
                    "text/xml": ".xml",
                }.get(artifact.content_type, ".bin")
            binary_path = f"documents/binary/artifacts/{artifact.id}-{artifact.sha256}{suffix.lower()}"
            add_binary(
                binary_path,
                content,
                evidence_type="document_artifact",
                database_id=artifact.id,
                document_id=artifact.document_id,
                kind=artifact.kind,
                content_type=artifact.content_type,
                database_sha256=artifact.sha256,
                source_storage_path=artifact.storage_path,
            )

        for asset in layout_assets:
            source = (data_root / asset.storage_key).resolve()
            if not source.is_relative_to(data_root) or not source.is_file():
                continue
            suffix = Path(asset.original_name).suffix.lower() or source.suffix.lower() or ".bin"
            binary_path = f"documents/binary/layout-assets/{asset.id}-{asset.sha256}{suffix}"
            add_binary(
                binary_path,
                source.read_bytes(),
                evidence_type="layout_asset",
                database_id=asset.id,
                business_profile_id=asset.business_profile_id,
                asset_type=asset.asset_type,
                database_sha256=asset.sha256,
                source_storage_path=asset.storage_key,
            )

        validation_root = data_root / "document-validation-reports"
        if validation_root.is_dir():
            for source in sorted(path for path in validation_root.rglob("*") if path.is_file()):
                content = source.read_bytes()
                digest = sha256(content).hexdigest()
                suffix = source.suffix.lower() or ".bin"
                binary_path = f"documents/binary/validation-reports/{digest}{suffix}"
                if binary_path not in binary_entries:
                    add_binary(
                        binary_path,
                        content,
                        evidence_type="validation_report",
                        source_storage_path=source.relative_to(data_root).as_posix(),
                    )

        files["documents/ruleset-manifest.json"] = _ruleset_manifest()
        files["documents/evidence-manifest.json"] = {
            "schema_version": 1,
            "tables": table_counts,
            "artifact_storage": "content-addressed/binary",
            "integrity_status": (
                "valid" if all(entry["integrity_status"] == "valid" for entry in binary_entries.values()) else "invalid"
            ),
            "file_count": len(binary_entries),
            "counts_by_type": {
                evidence_type: sum(entry["evidence_type"] == evidence_type for entry in binary_entries.values())
                for evidence_type in sorted({entry["evidence_type"] for entry in binary_entries.values()})
            },
            "files": [binary_entries[path] for path in sorted(binary_entries)],
        }

    async def _collect_spools(self, db: AsyncSession, files: dict):
        """Collect spool inventory data."""
        result = await db.execute(select(Spool))
        spools = result.scalars().all()

        if not spools:
            return

        spool_list = []
        for s in spools:
            spool_data = {
                "id": s.id,
                "material": s.material,
                "subtype": s.subtype,
                "color_name": s.color_name,
                "rgba": s.rgba,
                "brand": s.brand,
                "label_weight": s.label_weight,
                "core_weight": s.core_weight,
                "weight_used": s.weight_used,
                "weight_used_baseline": s.weight_used_baseline,
                "weight_locked": s.weight_locked,
                "slicer_filament": s.slicer_filament,
                "slicer_filament_name": s.slicer_filament_name,
                "nozzle_temp_min": s.nozzle_temp_min,
                "nozzle_temp_max": s.nozzle_temp_max,
                "note": s.note,
                "cost_per_kg": s.cost_per_kg,
                "tag_uid": s.tag_uid,
                "tray_uuid": s.tray_uuid,
                "data_origin": s.data_origin,
                "tag_type": s.tag_type,
                "archived_at": str(s.archived_at) if s.archived_at else None,
                "last_used": s.last_used.isoformat() if s.last_used else None,
                "last_dried_at": s.last_dried_at.isoformat() if s.last_dried_at else None,
                "last_dried_temp": s.last_dried_temp,
                "last_dried_hours": s.last_dried_hours,
                "created_at": str(s.created_at) if s.created_at else None,
            }
            spool_list.append(spool_data)

        files["spools/inventory.json"] = {
            "version": "1.0",
            "spools": spool_list,
        }

        # Collect usage history
        usage_result = await db.execute(select(SpoolUsageHistory))
        usages = usage_result.scalars().all()

        if usages:
            usage_list = []
            for u in usages:
                usage_list.append(
                    {
                        "id": u.id,
                        "spool_id": u.spool_id,
                        "spoolman_spool_id": u.spoolman_spool_id,
                        "printer_id": u.printer_id,
                        "print_name": u.print_name,
                        "archive_id": u.archive_id,
                        "weight_used": u.weight_used,
                        "percent_used": u.percent_used,
                        "status": u.status,
                        "cost": u.cost,
                        "created_at": str(u.created_at) if u.created_at else None,
                    }
                )
            files["spools/usage_history.json"] = {
                "version": "1.0",
                "usage_history": usage_list,
            }

        logger.info("Collected %d spools and %d usage records", len(spool_list), len(usages))

    async def _collect_archives(self, db: AsyncSession, files: dict):
        """Collect print archive metadata (no binary files)."""
        result = await db.execute(select(PrintArchive))
        archives = result.scalars().all()

        # The natural key for an owner. created_by_id alone is only meaningful on
        # the instance that wrote it: restoring onto a rebuilt instance — this
        # feature's main use case — renumbers the users table, so a live id can
        # land on a different person. username is unique on users, so the restore
        # can resolve on it and treat a rename as unknown rather than guess.
        # One query for the map; archives outnumber users by orders of magnitude.
        user_names = dict((await db.execute(select(User.id, User.username))).all())

        archive_list = []
        for a in archives:
            archive_data = {
                "id": a.id,
                "printer_id": a.printer_id,
                "project_id": a.project_id,
                "plate_id": a.plate_id,
                "filename": a.filename,
                "file_size": a.file_size,
                "content_hash": a.content_hash,
                "print_name": a.print_name,
                "print_time_seconds": a.print_time_seconds,
                "filament_used_grams": a.filament_used_grams,
                "filament_type": a.filament_type,
                "filament_color": a.filament_color,
                "layer_height": a.layer_height,
                "total_layers": a.total_layers,
                "nozzle_diameter": a.nozzle_diameter,
                "bed_temperature": a.bed_temperature,
                "nozzle_temperature": a.nozzle_temperature,
                "sliced_for_model": a.sliced_for_model,
                "status": a.status,
                "started_at": str(a.started_at) if a.started_at else None,
                "completed_at": str(a.completed_at) if a.completed_at else None,
                "makerworld_url": a.makerworld_url,
                "designer": a.designer,
                "external_url": a.external_url,
                "is_favorite": a.is_favorite,
                "tags": a.tags,
                "notes": a.notes,
                "cost": a.cost,
                "failure_reason": a.failure_reason,
                "quantity": a.quantity,
                "energy_kwh": a.energy_kwh,
                "energy_cost": a.energy_cost,
                "created_at": str(a.created_at) if a.created_at else None,
                # Soft-deleted archives are collected too — their row is kept on
                # purpose so the stats endpoint keeps counting their filament and
                # energy (see archive_service.soft_delete_archive). Recording
                # deleted_at is what lets a restore put them back the way they
                # were instead of resurrecting them as visible archives.
                "deleted_at": str(a.deleted_at) if a.deleted_at else None,
                # Who owns the archive, for the same reason deleted_at is here:
                # it is not decoration, it is what the access check runs on.
                # _ensure_archive_visible (api/routes/archives.py) fails closed on
                # a NULL created_by_id and the list paths filter on it, so a
                # restored row without it is invisible to everyone but an admin —
                # while the restore reports it restored.
                "created_by_id": a.created_by_id,
                # Preferred over the id on restore; the id stays as the fallback
                # for an owner whose row has since gone. Null when the archive
                # has no owner, or when it points at a user row that no longer
                # exists locally — the same "absent is not null" rule the restore
                # applies, so a backup can't claim an owner it cannot name.
                "created_by_username": user_names.get(a.created_by_id),
            }
            archive_list.append(archive_data)

        files["archives/print_history.json"] = {
            "version": "1.0",
            "archives": archive_list,
        }

        await self._collect_archive_runs(db, files, user_names)
        logger.info("Collected %d print archives", len(archive_list))

    async def _collect_archive_runs(self, db: AsyncSession, files: dict, user_names: dict):
        from backend.app.models.print_log import INCLUDE_OPEN_RUNS, PrintLogEntry

        printer_serials = dict((await db.execute(select(Printer.id, Printer.serial_number))).all())
        runs = await db.scalars(
            select(PrintLogEntry).order_by(PrintLogEntry.id).execution_options(**{INCLUDE_OPEN_RUNS: True})
        )
        fields = (
            "archive_id",
            "status",
            "print_name",
            "printer_name",
            "plate_id",
            "duration_seconds",
            "duration_unmeasured",
            "filament_type",
            "filament_color",
            "filament_used_grams",
            "cost",
            "energy_kwh",
            "energy_cost",
            "failure_reason",
            "quantity",
            "confirm_requested",
            "good_quantity",
            "reject_quantity",
            "user_verdict_source",
        )
        files["archives/print_runs.json"] = {
            "version": "1.0",
            "runs": [
                {
                    **{key: getattr(run, key) for key in fields},
                    "printer_serial": printer_serials.get(run.printer_id),
                    "created_by_username": user_names.get(run.created_by_id),
                    "started_at": str(run.started_at) if run.started_at is not None else None,
                    "completed_at": str(run.completed_at) if run.completed_at is not None else None,
                    "created_at": str(run.created_at) if run.created_at is not None else None,
                    "user_verdict_at": str(run.user_verdict_at) if run.user_verdict_at is not None else None,
                }
                for run in runs
            ],
        }

    async def _push_to_provider(self, config: GitHubBackupConfig, files: dict) -> dict:
        """Push files to the configured Git provider."""
        backend = get_provider_backend(config.provider)
        client = await self._get_client()
        return await backend.push_files(
            repo_url=config.repository_url,
            token=config.access_token,
            branch=config.branch,
            files=files,
            client=client,
        )

    @property
    def is_running(self) -> bool:
        """Check if a backup is currently running."""
        return self._running_backup

    @property
    def progress(self) -> str | None:
        """Get current backup progress message."""
        return self._backup_progress

    async def get_logs(self, config_id: int, limit: int = 50, offset: int = 0) -> list[GitHubBackupLog]:
        """Get backup logs for a configuration."""
        async with async_session() as db:
            result = await db.execute(
                select(GitHubBackupLog)
                .where(GitHubBackupLog.config_id == config_id)
                .order_by(desc(GitHubBackupLog.started_at))
                .offset(offset)
                .limit(limit)
            )
            return list(result.scalars().all())


# Singleton instance
github_backup_service = GitHubBackupService()
