"""Security tests for full-backup ZIP extraction (CWE-59 symlink TOCTOU)."""

import io
import stat
import zipfile

import pytest
from fastapi import HTTPException

from backend.app.services.full_backup_files import extract_backup_zip


def _symlink_zip(target: str) -> io.BytesIO:
    """Build an in-memory ZIP whose first entry is a symlink to *target*."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16) | 0o120000
        archive.writestr(info, target)
        archive.writestr("link/pwned.txt", "escaped")
    buffer.seek(0)
    return buffer


def test_extract_rejects_symlink_entry_written_through(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(HTTPException) as error:
        extract_backup_zip(_symlink_zip(str(outside)), staging)

    assert error.value.status_code == 400
    assert "non-regular" in error.value.detail
    # Nothing may have escaped the staging directory.
    assert not (outside / "pwned.txt").exists()
    assert list(staging.iterdir()) == []


def test_extract_rejects_device_entry(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("zero")
        info.external_attr = (stat.S_IFCHR | 0o666) << 16
        archive.writestr(info, "")
    buffer.seek(0)

    with pytest.raises(HTTPException) as error:
        extract_backup_zip(buffer, staging)
    assert error.value.status_code == 400
    assert list(staging.iterdir()) == []


def test_extract_still_handles_regular_and_directory_entries(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        # Windows-produced archives carry no Unix mode bits at all.
        archive.writestr("printops.db", b"database")
        archive.writestr("icons/printer.png", b"icon-bytes")
    buffer.seek(0)

    extract_backup_zip(buffer, staging)

    assert (staging / "printops.db").read_bytes() == b"database"
    assert (staging / "icons" / "printer.png").read_bytes() == b"icon-bytes"


def test_extract_rejects_unsafe_path_before_any_landing(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("safe.txt", b"ok")
        archive.writestr("escape/../../evil.txt", b"nope")
    buffer.seek(0)

    with pytest.raises(HTTPException) as error:
        extract_backup_zip(buffer, staging)
    assert error.value.status_code == 400
    assert not (tmp_path / "evil.txt").exists()
