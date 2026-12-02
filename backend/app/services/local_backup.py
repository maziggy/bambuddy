"""Scheduled local backup service.

Creates ZIP snapshots of the full Bambuddy data (database + data directories)
on a configurable schedule with retention management.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from backend.app.core.config import settings as app_settings
from backend.app.core.database import async_session
from backend.app.models.settings import Settings
from backend.app.services.backup_path import classify_backup_dir_error, probe_backup_dir

# The TZ-env resolution used to live here. It moved to utils/local_time when the
# smart-plug energy history (#2539) needed the same local day boundary. Re-exported
# under the old private name so existing importers keep working.
from backend.app.utils.local_time import local_zone as _local_zone

logger = logging.getLogger(__name__)

SCHEDULE_INTERVALS = {
    "hourly": 3600,
    "daily": 86400,
    "weekly": 604800,
}


def _default_backup_dir() -> Path:
    return app_settings.base_dir / "backups"


class LocalBackupService:
    """Manages scheduled local backup snapshots with retention."""

    def __init__(self):
        self._scheduler_task: asyncio.Task | None = None
        self._check_interval = 60
        self._running: bool = False
        self._last_backup_at: str | None = None
        self._last_status: str | None = None
        self._last_message: str | None = None
        self._last_missing_files: int = 0
        self._next_run: datetime | None = None
        # The settings _next_run was worked out for: a change re-plans it.
        self._planned_for: tuple[str, str, str] | None = None

    async def start_scheduler(self):
        """Start the background scheduler loop."""
        if self._scheduler_task is not None:
            return
        logger.info("Starting local backup scheduler")
        # Seed next_run from settings so the first check has a target
        await self._seed_next_run()
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    def stop_scheduler(self):
        """Stop the scheduler."""
        if self._scheduler_task:
            self._scheduler_task.cancel()
            self._scheduler_task = None
            logger.info("Stopped local backup scheduler")

    async def _scheduler_loop(self):
        """Main scheduler loop — checks for due backups every minute."""
        while True:
            try:
                await asyncio.sleep(self._check_interval)
                await self._check_scheduled_backup()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error in local backup scheduler: %s", e)
                await asyncio.sleep(60)

    async def _seed_next_run(self):
        """Load settings and plan the first run from the last backup on disk."""
        try:
            settings = await self._load_settings()
            last = self._newest_backup_at(settings["path"])
            if last is not None and self._last_backup_at is None:
                # The status lives in memory; after a restart the newest backup
                # file is the last one that worked.
                self._last_backup_at = last.isoformat()
                self._last_status = "success"
            if settings.get("enabled"):
                self._plan(settings)
        except Exception as e:
            logger.debug("Could not seed local backup next_run: %s", e)

    def _plan(self, settings: dict) -> None:
        """Work out the next run from the settings and the newest backup file.

        Nothing about the schedule is kept across a restart, so the last backup
        is read from the backup folder: worked out from the start time instead,
        a weekly backup was always a week or more away and never ran on an
        install restarted at least once a week (#3810).
        """
        self._next_run = self._calculate_next_run(
            settings["schedule"], settings["time"], self._newest_backup_at(settings["path"])
        )
        self._planned_for = (settings["schedule"], settings["time"], settings["path"])

    def _newest_backup_at(self, path_setting: str) -> datetime | None:
        """When the newest backup in the backup folder was written, if any."""
        try:
            times = [f.stat().st_mtime for f in self._resolve_backup_dir(path_setting).glob("bambuddy-backup-*.zip")]
        except OSError:
            return None
        return datetime.fromtimestamp(max(times), tz=timezone.utc) if times else None

    async def _load_settings(self) -> dict:
        """Read local backup settings from the DB."""
        async with async_session() as db:
            keys = [
                "local_backup_enabled",
                "local_backup_schedule",
                "local_backup_time",
                "local_backup_retention",
                "local_backup_path",
            ]
            result = await db.execute(select(Settings).where(Settings.key.in_(keys)))
            rows = {r.key: r.value for r in result.scalars().all()}
        return {
            "enabled": rows.get("local_backup_enabled", "false").lower() == "true",
            "schedule": rows.get("local_backup_schedule", "daily"),
            "time": rows.get("local_backup_time", "03:00"),
            "retention": int(rows.get("local_backup_retention", "5")),
            "path": rows.get("local_backup_path", ""),
        }

    async def _check_scheduled_backup(self):
        """Check if a scheduled backup is due and run it."""
        settings = await self._load_settings()
        if not settings["enabled"]:
            self._next_run = None
            return

        now = datetime.now(timezone.utc)

        # Nothing planned yet, or the schedule, time or folder was changed.
        if self._next_run is None or self._planned_for != (settings["schedule"], settings["time"], settings["path"]):
            self._plan(settings)
            return

        if self._next_run <= now:
            logger.info("Running scheduled local backup")
            await self.run_backup(settings)
            self._plan(settings)

    def _calculate_next_run(
        self, schedule_type: str, time_str: str = "03:00", last_backup: datetime | None = None
    ) -> datetime:
        """Calculate the next scheduled run time.

        For hourly: a full hour (timezone-agnostic).
        For daily/weekly: an occurrence of the configured HH:MM, interpreted
        in the container's local timezone (TZ env var, UTC fallback). Returns
        a UTC-aware datetime for storage / comparison against ``now``.

        Without a previous backup it is the next such time. After one, it is
        the first such time once an interval (hour, day, week) has passed since
        it, less some slack so a backup that took a few minutes, or a manual one
        earlier in the day, does not push the next one a whole interval out. A
        backup already overdue runs at the next such time.
        """
        now_utc = datetime.now(timezone.utc)
        earliest = now_utc
        if last_backup is not None:
            interval = timedelta(seconds=SCHEDULE_INTERVALS.get(schedule_type, SCHEDULE_INTERVALS["daily"]))
            # Hourly: the full hour after the last backup, however long it took
            # (the file is dated when it is finished). Daily and weekly: half a
            # day early is still on time.
            slack = interval - timedelta(minutes=1) if schedule_type == "hourly" else timedelta(hours=12)
            # A file dated in the future (a clock ahead, a copied file) must not
            # hold the schedule off until then.
            earliest = max(now_utc, min(last_backup, now_utc) + interval - slack)

        if schedule_type == "hourly":
            # The full hour after ``earliest``
            return earliest.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)

        # Parse HH:MM time
        try:
            parts = time_str.strip().split(":")
            hour = int(parts[0])
            minute = int(parts[1]) if len(parts) > 1 else 0
        except (ValueError, IndexError):
            hour, minute = 3, 0

        local_tz = _local_zone()
        now_local = earliest.astimezone(local_tz)
        # Next occurrence of HH:MM local time after ``earliest``, that day or the next.
        # ``fold=0`` resolves the ambiguous wall-clock window at DST fall-back
        # to the earlier instance (consistent with cron's behaviour). On the
        # spring-forward gap the synthesized local time will normalise to the
        # next valid instant when converted to UTC.
        next_local = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
        if next_local <= now_local:
            next_local += timedelta(days=1)

        return next_local.astimezone(timezone.utc)

    def _resolve_backup_dir(self, path_setting: str) -> Path:
        """Resolve the backup output directory from settings."""
        if path_setting.strip():
            return Path(path_setting.strip())
        return _default_backup_dir()

    def check_path(self, path_setting: str) -> dict:
        """Probe the configured output directory with a real write.

        Called when the path is saved and when the backup card is opened, so a
        directory the service cannot write to is caught there and then instead
        of at 03:00 for a week (#2544).
        """
        return probe_backup_dir(self._resolve_backup_dir(path_setting))

    async def run_backup(self, settings: dict | None = None) -> dict:
        """Run a backup now. Returns {success, message, filename}."""
        if self._running:
            return {"success": False, "message": "Backup already in progress"}

        self._running = True
        try:
            if settings is None:
                settings = await self._load_settings()

            backup_dir = self._resolve_backup_dir(settings["path"])

            try:
                backup_dir.mkdir(parents=True, exist_ok=True)

                from backend.app.api.routes.settings import create_backup_zip

                # Waits for a backup download that is running, rather than
                # staging a second copy of the archive next to it.
                zip_path, filename, copy_warnings = await create_backup_zip(output_path=backup_dir, wait=True)
            except OSError as e:
                # A raw "[Errno 30] Read-only file system" sends people off to check
                # folder permissions, which is exactly where the answer is not (#2544).
                diagnosis = classify_backup_dir_error(e, backup_dir)
                self._last_backup_at = datetime.now(timezone.utc).isoformat()
                self._last_status = "failed"
                self._last_message = diagnosis["message"]
                self._last_missing_files = 0
                logger.error("Local backup failed: %s (%s)", diagnosis["message"], diagnosis["detail"])
                return {"success": False, "message": diagnosis["message"], "diagnosis": diagnosis}

            # Prune old backups
            retention = max(1, settings["retention"])
            self._prune_backups(backup_dir, retention)

            self._last_backup_at = datetime.now(timezone.utc).isoformat()
            if copy_warnings:
                # A usable ZIP, but not a clean success: files are missing from it.
                message = (
                    f"Backup created, but {len(copy_warnings)} file(s) could not be copied: "
                    f"{', '.join(copy_warnings[:5])}"
                )
                self._last_status = "warning"
                self._last_message = message
                self._last_missing_files = len(copy_warnings)
                logger.warning("Local backup %s: %s", zip_path, message)
                self._replan_after_run(settings)
                return {
                    "success": True,
                    "message": message,
                    "filename": filename,
                    "missing_files": len(copy_warnings),
                }

            self._last_status = "success"
            self._last_message = filename
            # Set with the status, never on its own: reset at the start of a run,
            # the last 'warning' read "(not copied: 0)" for as long as it ran.
            self._last_missing_files = 0
            logger.info("Local backup created: %s", zip_path)
            self._replan_after_run(settings)
            return {"success": True, "message": "Backup created", "filename": filename}

        except Exception as e:
            self._last_backup_at = datetime.now(timezone.utc).isoformat()
            self._last_status = "failed"
            self._last_message = str(e)
            self._last_missing_files = 0
            logger.error("Local backup failed: %s", e, exc_info=True)
            return {"success": False, "message": f"Backup failed: {e}"}
        finally:
            self._running = False

    def _replan_after_run(self, settings: dict) -> None:
        """A new backup file moves the next run, a manual one too (#3810)."""
        if settings.get("enabled"):
            self._plan(settings)

    def _prune_backups(self, backup_dir: Path, retention: int):
        """Delete oldest backups exceeding the retention count, and crash leftovers.

        A .part a crash left behind matches nothing that would ever delete it.
        This runs after a backup finished and only one runs at a time, so any
        .part still here belongs to no running backup.
        """
        backups = sorted(
            backup_dir.glob("bambuddy-backup-*.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old_backup in [*backups[retention:], *backup_dir.glob(".bambuddy-backup-*.zip.part")]:
            try:
                old_backup.unlink()
                logger.info("Pruned old backup: %s", old_backup.name)
            except OSError as e:
                logger.warning("Could not delete old backup %s: %s", old_backup.name, e)

    def get_status(self) -> dict:
        """Return current scheduler status."""
        return {
            "is_running": self._running,
            "last_backup_at": self._last_backup_at,
            "last_status": self._last_status,
            "last_message": self._last_message,
            "last_missing_files": self._last_missing_files,
            "next_run": self._next_run.isoformat() if self._next_run else None,
        }

    def resolve_backup_file(self, path_setting: str, filename: str) -> Path | None:
        """Resolve a backup filename to a full path, with safety checks."""
        if "/" in filename or "\\" in filename or ".." in filename:
            return None
        if not filename.startswith("bambuddy-backup-") or not filename.endswith(".zip"):
            return None
        backup_dir = self._resolve_backup_dir(path_setting)
        target = (
            backup_dir / filename
        )  # SEC-PATH-OK: filename rejected above on /, \\, .., plus startswith "bambuddy-backup-" + endswith ".zip" gate
        if not target.exists():
            return None
        return target

    def list_backups(self, path_setting: str) -> list[dict]:
        """List backup ZIP files in the backup directory."""
        backup_dir = self._resolve_backup_dir(path_setting)
        if not backup_dir.exists():
            return []

        backups = []
        for f in sorted(backup_dir.glob("bambuddy-backup-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
            stat = f.stat()
            backups.append(
                {
                    "filename": f.name,
                    "size": stat.st_size,
                    "created_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                }
            )
        return backups

    def delete_backup(self, path_setting: str, filename: str) -> dict:
        """Delete a specific backup file. Returns {success, message}."""
        # Path traversal protection
        if "/" in filename or "\\" in filename or ".." in filename:
            return {"success": False, "message": "Invalid filename"}

        backup_dir = self._resolve_backup_dir(path_setting)
        target = (
            backup_dir / filename
        )  # SEC-PATH-OK: filename rejected above on /, \\, .., plus startswith "bambuddy-backup-" + endswith ".zip" gate below

        if not target.exists():
            return {"success": False, "message": "Backup not found"}
        if not target.name.startswith("bambuddy-backup-") or not target.name.endswith(".zip"):
            return {"success": False, "message": "Invalid backup file"}

        try:
            target.unlink()
            return {"success": True, "message": "Backup deleted"}
        except OSError as e:
            return {"success": False, "message": f"Could not delete: {e}"}


local_backup_service = LocalBackupService()
