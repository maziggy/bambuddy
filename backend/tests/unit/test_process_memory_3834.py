"""Bambuddy opts its own process out of transparent huge pages (#3834)."""

from unittest.mock import MagicMock

import pytest

from backend.app.utils import process_memory
from backend.app.utils.process_memory import PR_SET_THP_DISABLE, disable_transparent_huge_pages


@pytest.fixture
def libc(monkeypatch):
    fake = MagicMock()
    fake.prctl.return_value = 0
    monkeypatch.setattr(process_memory.sys, "platform", "linux")
    monkeypatch.setattr(process_memory.ctypes, "CDLL", lambda *a, **k: fake)
    return fake


def test_sets_thp_disable_on_linux(libc):
    assert disable_transparent_huge_pages() is True
    libc.prctl.assert_called_once_with(PR_SET_THP_DISABLE, 1, 0, 0, 0)


def test_constant_matches_linux_prctl_h():
    assert PR_SET_THP_DISABLE == 41


def test_refused_call_is_reported_not_raised(libc):
    libc.prctl.return_value = -1
    assert disable_transparent_huge_pages() is False


def test_missing_libc_does_not_stop_startup(monkeypatch):
    monkeypatch.setattr(process_memory.sys, "platform", "linux")

    def no_libc(*a, **k):
        raise OSError("no libc")

    monkeypatch.setattr(process_memory.ctypes, "CDLL", no_libc)
    assert disable_transparent_huge_pages() is False


def test_skipped_off_linux(libc, monkeypatch):
    monkeypatch.setattr(process_memory.sys, "platform", "darwin")
    assert disable_transparent_huge_pages() is False
    libc.prctl.assert_not_called()


@pytest.mark.skipif(not process_memory.sys.platform.startswith("linux"), reason="Linux only")
def test_real_kernel_turns_thp_off_for_the_process():
    """The real call, measured: /proc/self/status reports THP_enabled 0."""
    if not disable_transparent_huge_pages():
        pytest.skip("kernel refused PR_SET_THP_DISABLE")
    with open("/proc/self/status") as status:
        lines = [line for line in status if line.startswith("THP_enabled:")]
    if not lines:
        pytest.skip("kernel does not report THP_enabled")
    assert lines[0].split()[1] == "0"


@pytest.mark.skipif(not process_memory.sys.platform.startswith("linux"), reason="Linux only")
def test_importing_the_app_turns_thp_off(tmp_path):
    """The app does it at import, before it allocates much."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[3]
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'thp.db'}",
        "DATA_DIR": str(tmp_path),
        "LOG_DIR": str(tmp_path),
    }
    # The setting is inherited, so clear what this test process may have set.
    code = (
        "import ctypes\n"
        "ctypes.CDLL(None).prctl(41, 0, 0, 0, 0)\n"
        "import backend.app.main\n"
        "print([l.split()[1] for l in open('/proc/self/status') if l.startswith('THP_enabled:')])"
    )
    probe = subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, capture_output=True, text=True, timeout=120)
    assert probe.returncode == 0, probe.stderr[-2000:]
    reported = probe.stdout.strip().splitlines()[-1]
    if reported == "[]":
        pytest.skip("kernel does not report THP_enabled")
    assert reported == "['0']"
