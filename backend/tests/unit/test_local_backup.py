"""Unit tests for scheduled local backup service (#884)."""

import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.services.local_backup import LocalBackupService


class TestCalculateNextRun:
    """Tests for _calculate_next_run scheduling logic.

    The HH:MM picker is interpreted in the container's local timezone (TZ env
    var, UTC fallback). Each test pins TZ so the assertions don't depend on
    the test runner's environment.
    """

    def test_hourly_returns_next_full_hour(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        service = LocalBackupService()
        now = datetime(2026, 4, 12, 14, 30, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("hourly", "03:00")
        assert result.hour == 15
        assert result.minute == 0

    def test_daily_before_target_time_schedules_today_utc(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        service = LocalBackupService()
        now = datetime(2026, 4, 12, 2, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("daily", "03:00")
        assert result == datetime(2026, 4, 12, 3, 0, 0, tzinfo=timezone.utc)

    def test_daily_after_target_time_schedules_tomorrow_utc(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        service = LocalBackupService()
        now = datetime(2026, 4, 12, 4, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("daily", "03:00")
        assert result == datetime(2026, 4, 13, 3, 0, 0, tzinfo=timezone.utc)

    def test_weekly_without_a_backup_runs_at_the_next_time_utc(self, monkeypatch):
        # #3810: a first weekly backup was a week and a bit away, every start.
        monkeypatch.setenv("TZ", "UTC")
        service = LocalBackupService()
        now = datetime(2026, 4, 12, 2, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("weekly", "03:00")
        assert result == datetime(2026, 4, 12, 3, 0, 0, tzinfo=timezone.utc)

    def test_weekly_after_target_time_without_a_backup_runs_tomorrow_utc(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        service = LocalBackupService()
        now = datetime(2026, 4, 12, 4, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("weekly", "03:00")
        assert result == datetime(2026, 4, 13, 3, 0, 0, tzinfo=timezone.utc)

    def test_invalid_time_defaults_to_0300(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        service = LocalBackupService()
        now = datetime(2026, 4, 12, 2, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("daily", "invalid")
        assert result.hour == 3
        assert result.minute == 0

    def test_unknown_schedule_type_defaults_to_daily(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        service = LocalBackupService()
        now = datetime(2026, 4, 12, 2, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("every_5_min", "03:00")
        # Should fall through to daily behavior (time-based)
        assert result.hour == 3

    def test_daily_berlin_local_time_converts_to_utc(self, monkeypatch):
        """User in Europe/Berlin entering 21:00 should run at 19:00 UTC (CEST/UTC+2)."""
        monkeypatch.setenv("TZ", "Europe/Berlin")
        service = LocalBackupService()
        # Mid-June: Europe/Berlin is CEST (+02:00)
        now = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)  # 12:00 Berlin
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("daily", "21:00")
        # 21:00 Berlin (CEST, +02:00) on 2026-06-15 == 19:00 UTC same day
        assert result == datetime(2026, 6, 15, 19, 0, 0, tzinfo=timezone.utc)

    def test_daily_istanbul_local_time_converts_to_utc(self, monkeypatch):
        """The #1602 reporter: UTC+3 user entering 21:00 should run at 18:00 UTC."""
        monkeypatch.setenv("TZ", "Europe/Istanbul")
        service = LocalBackupService()
        now = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)  # 13:00 Istanbul
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("daily", "21:00")
        assert result == datetime(2026, 6, 15, 18, 0, 0, tzinfo=timezone.utc)

    def test_no_tz_env_falls_back_to_utc(self, monkeypatch):
        monkeypatch.delenv("TZ", raising=False)
        service = LocalBackupService()
        now = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("daily", "21:00")
        # No TZ → behaves as UTC: 21:00 today is in the future of 10:00, so today
        assert result == datetime(2026, 6, 15, 21, 0, 0, tzinfo=timezone.utc)

    def test_unrecognised_tz_falls_back_to_utc(self, monkeypatch):
        monkeypatch.setenv("TZ", "Not/A_Real_Zone")
        service = LocalBackupService()
        now = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            result = service._calculate_next_run("daily", "21:00")
        assert result == datetime(2026, 6, 15, 21, 0, 0, tzinfo=timezone.utc)

    def test_zoneinfo_completely_unavailable_falls_back_to_stdlib_utc(self, monkeypatch):
        """Windows installer ships an embedded Python without the IANA tz DB
        (no system tzdata, no ``tzdata`` PyPI package). Even ``ZoneInfo("UTC")``
        raises ``ZoneInfoNotFoundError`` then, and /api/local-backup/status
        500s. The fallback must catch that and return ``datetime.timezone.utc``
        so scheduling still works without the DB.
        """
        from zoneinfo import ZoneInfoNotFoundError

        # The resolver moved to utils/local_time in #2539, when the smart-plug
        # energy history needed the same local day boundary. local_backup still
        # calls it, so this still guards the behaviour local_backup depends on.
        from backend.app.utils import local_time as tz_module

        monkeypatch.delenv("TZ", raising=False)

        def _always_missing(_key):
            raise ZoneInfoNotFoundError("no tz database on this platform")

        monkeypatch.setattr(tz_module, "ZoneInfo", _always_missing)
        assert tz_module.local_zone() is timezone.utc

    def test_dst_spring_forward_gap_does_not_crash(self, monkeypatch):
        """Europe/Berlin spring-forward 2026-03-29 jumps 02:00 → 03:00 local;
        02:30 wall-clock does not exist. ``replace(hour=2, minute=30)`` should
        still normalise to a valid UTC instant via astimezone, not raise.
        """
        monkeypatch.setenv("TZ", "Europe/Berlin")
        service = LocalBackupService()
        # 2026-03-29 00:30 UTC == 01:30 Berlin (CET, just before the gap)
        now = datetime(2026, 3, 29, 0, 30, 0, tzinfo=timezone.utc)
        with patch("backend.app.services.local_backup.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            # 02:30 local is in the non-existent gap on that day.
            result = service._calculate_next_run("daily", "02:30")
        # Result must be a UTC-aware datetime — exact value depends on
        # zoneinfo's gap normalisation; we just guarantee no crash and that
        # the run is in the future of ``now``.
        assert result.tzinfo == timezone.utc
        assert result > now


class TestPruneBackups:
    """Tests for backup retention pruning."""

    def test_prune_keeps_retention_count(self, tmp_path):
        service = LocalBackupService()
        # Create 5 backup files
        for i in range(5):
            f = tmp_path / f"bambuddy-backup-20260412-{i:06d}.zip"
            f.write_text(f"backup{i}")
        service._prune_backups(tmp_path, retention=3)
        remaining = list(tmp_path.glob("bambuddy-backup-*.zip"))
        assert len(remaining) == 3

    def test_prune_noop_when_under_retention(self, tmp_path):
        service = LocalBackupService()
        for i in range(2):
            f = tmp_path / f"bambuddy-backup-20260412-{i:06d}.zip"
            f.write_text(f"backup{i}")
        service._prune_backups(tmp_path, retention=5)
        remaining = list(tmp_path.glob("bambuddy-backup-*.zip"))
        assert len(remaining) == 2

    def test_prune_only_touches_matching_files(self, tmp_path):
        service = LocalBackupService()
        # Create backup files and a non-backup file
        for i in range(3):
            f = tmp_path / f"bambuddy-backup-20260412-{i:06d}.zip"
            f.write_text(f"backup{i}")
        other = tmp_path / "other_file.txt"
        other.write_text("keep me")
        service._prune_backups(tmp_path, retention=1)
        assert other.exists()
        remaining = list(tmp_path.glob("bambuddy-backup-*.zip"))
        assert len(remaining) == 1

    def test_prune_removes_what_a_crash_left_mid_write(self, tmp_path):
        """Nothing else matches a .part, so it would stay in the folder for good."""
        service = LocalBackupService()
        backup = tmp_path / "bambuddy-backup-20260412-000000.zip"
        backup.write_text("backup")
        leftover = tmp_path / ".bambuddy-backup-20260411-000000.zip.part"
        leftover.write_text("half a backup")
        service._prune_backups(tmp_path, retention=5)
        assert backup.exists()
        assert not leftover.exists()


class TestResolveBackupFile:
    """Tests for backup file resolution with path traversal protection."""

    def test_valid_filename(self, tmp_path):
        service = LocalBackupService()
        f = tmp_path / "bambuddy-backup-20260412-120000.zip"
        f.write_text("data")
        result = service.resolve_backup_file(str(tmp_path), "bambuddy-backup-20260412-120000.zip")
        assert result == f

    def test_path_traversal_blocked(self, tmp_path):
        service = LocalBackupService()
        result = service.resolve_backup_file(str(tmp_path), "../etc/passwd")
        assert result is None

    def test_backslash_blocked(self, tmp_path):
        service = LocalBackupService()
        result = service.resolve_backup_file(str(tmp_path), "..\\etc\\passwd")
        assert result is None

    def test_dotdot_blocked(self, tmp_path):
        service = LocalBackupService()
        result = service.resolve_backup_file(str(tmp_path), "..bambuddy-backup.zip")
        assert result is None

    def test_wrong_prefix_blocked(self, tmp_path):
        service = LocalBackupService()
        f = tmp_path / "evil-file.zip"
        f.write_text("data")
        result = service.resolve_backup_file(str(tmp_path), "evil-file.zip")
        assert result is None

    def test_nonexistent_file(self, tmp_path):
        service = LocalBackupService()
        result = service.resolve_backup_file(str(tmp_path), "bambuddy-backup-20260412-120000.zip")
        assert result is None


class TestDeleteBackup:
    """Tests for backup deletion."""

    def test_delete_valid_backup(self, tmp_path):
        service = LocalBackupService()
        f = tmp_path / "bambuddy-backup-20260412-120000.zip"
        f.write_text("data")
        result = service.delete_backup(str(tmp_path), "bambuddy-backup-20260412-120000.zip")
        assert result["success"] is True
        assert not f.exists()

    def test_delete_nonexistent_backup(self, tmp_path):
        service = LocalBackupService()
        result = service.delete_backup(str(tmp_path), "bambuddy-backup-20260412-120000.zip")
        assert result["success"] is False

    def test_delete_path_traversal_blocked(self, tmp_path):
        service = LocalBackupService()
        result = service.delete_backup(str(tmp_path), "../important.zip")
        assert result["success"] is False


class TestListBackups:
    """Tests for backup listing."""

    def test_list_empty_dir(self, tmp_path):
        service = LocalBackupService()
        result = service.list_backups(str(tmp_path))
        assert result == []

    def test_list_nonexistent_dir(self):
        service = LocalBackupService()
        result = service.list_backups("/nonexistent/path/12345")
        assert result == []

    def test_list_only_matching_files(self, tmp_path):
        service = LocalBackupService()
        (tmp_path / "bambuddy-backup-20260412-120000.zip").write_text("a")
        (tmp_path / "bambuddy-backup-20260412-130000.zip").write_text("bb")
        (tmp_path / "other-file.txt").write_text("ccc")
        result = service.list_backups(str(tmp_path))
        assert len(result) == 2
        assert all(r["filename"].startswith("bambuddy-backup-") for r in result)

    def test_list_sorted_newest_first(self, tmp_path):
        import time

        service = LocalBackupService()
        f1 = tmp_path / "bambuddy-backup-20260412-120000.zip"
        f1.write_text("a")
        time.sleep(0.05)
        f2 = tmp_path / "bambuddy-backup-20260412-130000.zip"
        f2.write_text("b")
        result = service.list_backups(str(tmp_path))
        assert result[0]["filename"] == "bambuddy-backup-20260412-130000.zip"

    def test_list_includes_size(self, tmp_path):
        service = LocalBackupService()
        (tmp_path / "bambuddy-backup-20260412-120000.zip").write_bytes(b"x" * 1024)
        result = service.list_backups(str(tmp_path))
        assert result[0]["size"] == 1024


class TestGetStatus:
    """Tests for status reporting."""

    def test_initial_status(self):
        service = LocalBackupService()
        status = service.get_status()
        assert status["is_running"] is False
        assert status["last_backup_at"] is None
        assert status["last_status"] is None
        assert status["last_missing_files"] == 0
        assert status["next_run"] is None


class TestRunBackupDiagnosis:
    """A failed backup has to name its cause, not just quote errno (#2544).

    ``[Errno 30] Read-only file system`` reads like a broken NAS mount. It is
    usually our own systemd unit: ProtectSystem=strict makes every path outside
    the install / data / log dirs read-only for the service, while the operator's
    shell writes to that same NAS share happily.
    """

    @pytest.mark.asyncio
    async def test_read_only_output_dir_is_diagnosed_as_the_sandbox(self, tmp_path, monkeypatch):
        from backend.app.services import backup_path as backup_path_module

        monkeypatch.setattr(backup_path_module, "systemd_unit_name", lambda: "bambuddy.service")

        service = LocalBackupService()
        settings = {"path": str(tmp_path / "nasbackup"), "retention": 5}

        with patch(
            "backend.app.api.routes.settings.create_backup_zip",
            side_effect=OSError(30, "Read-only file system"),
        ):
            result = await service.run_backup(settings)

        assert result["success"] is False
        assert result["diagnosis"]["code"] == "sandboxed"
        assert "ProtectSystem=strict" in result["message"]
        assert "ReadWritePaths=" in result["diagnosis"]["remedy"]
        # And the status the UI polls carries the same explanation, not the errno.
        assert "ProtectSystem=strict" in service.get_status()["last_message"]

    @pytest.mark.asyncio
    async def test_a_non_os_failure_still_reports_plainly(self, tmp_path):
        service = LocalBackupService()
        settings = {"path": str(tmp_path), "retention": 5}

        with patch(
            "backend.app.api.routes.settings.create_backup_zip",
            side_effect=ValueError("database is locked"),
        ):
            result = await service.run_backup(settings)

        assert result["success"] is False
        assert "database is locked" in result["message"]
        assert "diagnosis" not in result


class TestCheckPath:
    """The path is probed when it is saved, not first exercised at 03:00."""

    def test_writable_path_reports_ok(self, tmp_path):
        service = LocalBackupService()
        result = service.check_path(str(tmp_path / "backups"))
        assert result["writable"] is True
        assert result["code"] == "ok"

    def test_unwritable_path_reports_the_remedy(self, tmp_path, monkeypatch):
        from backend.app.services import backup_path as backup_path_module

        monkeypatch.setattr(backup_path_module, "systemd_unit_name", lambda: "bambuddy.service")

        def refuse(*_args, **_kwargs):
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(backup_path_module.tempfile, "NamedTemporaryFile", refuse)

        service = LocalBackupService()
        result = service.check_path(str(tmp_path))

        assert result["writable"] is False
        assert result["code"] == "sandboxed"
        assert str(tmp_path) in result["remedy"]


def _at(now: datetime, schedule: str, time: str, last: datetime | None) -> datetime:
    service = LocalBackupService()
    with patch("backend.app.services.local_backup.datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        return service._calculate_next_run(schedule, time, last)


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


class TestScheduleFromTheLastBackup:
    """#3810: the next run follows the last backup, so a restart can't push it out."""

    @pytest.fixture(autouse=True)
    def _utc_zone(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")

    def test_weekly_backup_runs_a_week_after_the_last(self):
        assert _at(_utc(2026, 4, 14, 10), "weekly", "03:00", _utc(2026, 4, 12, 3, 1)) == _utc(2026, 4, 19, 3)

    def test_restarts_every_few_days_no_longer_push_it_out(self):
        last = _utc(2026, 4, 12, 3, 1)
        # Each start works it out again, and each lands on the same day.
        for restart in (_utc(2026, 4, 12, 17), _utc(2026, 4, 15, 12), _utc(2026, 4, 18, 20)):
            assert _at(restart, "weekly", "03:00", last) == _utc(2026, 4, 19, 3), restart

    def test_an_overdue_backup_runs_at_the_next_backup_time(self):
        assert _at(_utc(2026, 4, 12, 10), "weekly", "03:00", _utc(2026, 4, 1, 3)) == _utc(2026, 4, 13, 3)

    def test_a_manual_backup_in_the_day_keeps_the_next_morning(self):
        assert _at(_utc(2026, 4, 12, 15), "daily", "03:00", _utc(2026, 4, 12, 14)) == _utc(2026, 4, 13, 3)

    def test_a_daily_backup_is_not_run_twice_in_a_night(self):
        # Just after the 03:00 run wrote its file: tomorrow, not in a minute.
        assert _at(_utc(2026, 4, 12, 3, 2), "daily", "03:00", _utc(2026, 4, 12, 3, 1)) == _utc(2026, 4, 13, 3)

    def test_hourly_runs_the_next_full_hour_after_the_last(self):
        assert _at(_utc(2026, 4, 12, 14, 1), "hourly", "03:00", _utc(2026, 4, 12, 14, 0, 5)) == _utc(2026, 4, 12, 15)

    def test_a_slow_hourly_backup_keeps_the_next_hour(self):
        # Started at 11:00, its file finished at 11:35: 12:00 still runs.
        assert _at(_utc(2026, 4, 12, 11, 35), "hourly", "03:00", _utc(2026, 4, 12, 11, 35)) == _utc(2026, 4, 12, 12)

    def test_a_file_dated_in_the_future_does_not_hold_backups_off(self):
        # A NAS clock ahead, or a copied file: at most one interval, not until then.
        future = _utc(2027, 4, 12, 3)
        assert _at(_utc(2026, 4, 12, 10), "daily", "03:00", future) == _utc(2026, 4, 13, 3)


class TestSchedulerAcrossRestarts:
    def _settings(self, tmp_path, schedule="weekly", time="03:00"):
        return {"enabled": True, "schedule": schedule, "time": time, "retention": 5, "path": str(tmp_path)}

    def _backup_file(self, tmp_path, when: datetime) -> None:
        f = tmp_path / "bambuddy-backup-20260412-030100.zip"
        f.write_bytes(b"zip")
        import os

        os.utime(f, (when.timestamp(), when.timestamp()))

    @pytest.mark.asyncio
    async def test_a_restart_plans_from_the_backup_on_disk(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        last = datetime.now(timezone.utc) - timedelta(days=3)
        self._backup_file(tmp_path, last)
        service = LocalBackupService()
        with patch.object(service, "_load_settings", AsyncMock(return_value=self._settings(tmp_path))):
            await service._seed_next_run()
        # About four days away (a week after the last backup), not seven or more.
        assert timedelta(days=3) < service._next_run - datetime.now(timezone.utc) < timedelta(days=5)
        # The status shows the last backup again after a restart.
        status = service.get_status()
        assert abs(datetime.fromisoformat(status["last_backup_at"]) - last) < timedelta(seconds=1)
        assert status["last_status"] == "success"

    @pytest.mark.asyncio
    async def test_changing_the_schedule_plans_again(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        self._backup_file(tmp_path, datetime.now(timezone.utc) - timedelta(days=3))
        service = LocalBackupService()
        load = AsyncMock(return_value=self._settings(tmp_path))
        with patch.object(service, "_load_settings", load):
            await service._seed_next_run()
            weekly = service._next_run
            # Switched to daily: overdue now, so the next 03:00, not the weekly date.
            load.return_value = self._settings(tmp_path, schedule="daily")
            await service._check_scheduled_backup()
        assert service._next_run < weekly
        assert service._next_run - datetime.now(timezone.utc) <= timedelta(days=1)

    @pytest.mark.asyncio
    async def test_run_now_moves_the_next_run(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        self._backup_file(tmp_path, datetime.now(timezone.utc) - timedelta(days=5))
        service = LocalBackupService()
        settings = self._settings(tmp_path)
        with patch.object(service, "_load_settings", AsyncMock(return_value=settings)):
            await service._seed_next_run()
        before = service._next_run

        async def fake_zip(output_path, wait):
            out = output_path / "bambuddy-backup-20260412-120000.zip"
            out.write_bytes(b"zip")
            return out, out.name, []

        with patch("backend.app.api.routes.settings.create_backup_zip", side_effect=fake_zip):
            result = await service.run_backup(settings)
        assert result["success"] is True
        # A week after this backup, not two days after the one before it.
        assert service._next_run > before
        assert service._next_run - datetime.now(timezone.utc) > timedelta(days=6)
