"""The timelapse scan asks the printer as little as it can (#4008).

An X2D has only /timelapse of the four candidate directories, and its file
service hung inside the bursts the scan made: one connection per directory,
the three missing ones asked for again every 30 s for 15 minutes, and the
next print's baseline walking the card alongside the last print's scan.
"""

import asyncio
import ftplib  # nosec B402 -- tests construct real ftplib error types
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.app.services import bambu_ftp
from backend.app.services.bambu_ftp import FileListResult

pytestmark = pytest.mark.asyncio

IP = "192.168.50.78"


class FakeClient:
    """A printer whose card holds *dirs*; any other path answers 550."""

    connects = 0
    listed: list[str] = []
    dirs: dict[str, list[dict]] = {}
    drop_at: str | None = None
    refused: set[str] = set()
    connect_ok = True
    handshake_blocked = bambu_ftp.BambuFTPClient.handshake_blocked

    def __init__(self, *args, **kwargs):
        pass

    def connect(self):
        type(self).connects += 1
        return type(self).connect_ok

    def list_files(self, path, raise_on_error=False):
        type(self).listed.append(path)
        if path == type(self).drop_at:
            raise OSError("connection reset")
        if path in type(self).refused:
            raise ftplib.error_perm("530 Not logged in.")
        if path not in type(self).dirs:
            raise ftplib.error_perm("550 Failed to change directory.")
        return type(self).dirs[path]

    def disconnect(self):
        pass


@pytest.fixture
def card():
    FakeClient.connects = 0
    FakeClient.listed = []
    FakeClient.dirs = {"/timelapse": []}
    FakeClient.drop_at = None
    FakeClient.refused = set()
    FakeClient.connect_ok = True
    with patch.object(bambu_ftp, "BambuFTPClient", FakeClient):
        yield FakeClient


def _video(name):
    return {"name": name, "is_directory": False, "size": 10, "path": f"/timelapse/{name}"}


class TestOneConnection:
    async def test_all_directories_are_listed_over_one_connection(self, card):
        card.dirs = {"/timelapse": [_video("a.mp4")]}

        results = await bambu_ftp.list_directories_result_async(IP, "code", ["/timelapse", "/record", "/recording"])

        assert card.connects == 1
        assert card.listed == ["/timelapse", "/record", "/recording"]
        assert results["/timelapse"].available and results["/timelapse"].files == [_video("a.mp4")]
        assert results["/record"].missing and not results["/record"].available
        assert results["/recording"].missing

    async def test_a_dropped_connection_ends_the_walk_unread(self, card):
        card.drop_at = "/record"

        results = await bambu_ftp.list_directories_result_async(IP, "code", ["/timelapse", "/record", "/recording"])

        assert card.listed == ["/timelapse", "/record"]
        assert results["/timelapse"].available
        for path in ("/record", "/recording"):
            # Not known missing: the card was not read there.
            assert not results[path].available and not results[path].missing

    async def test_only_a_550_says_the_directory_is_missing(self, card):
        card.refused = {"/record"}

        results = await bambu_ftp.list_directories_result_async(IP, "code", ["/record", "/recording"])

        assert not results["/record"].missing and not results["/record"].available
        assert results["/recording"].missing

    async def test_no_connection_reads_nothing(self, card):
        card.connect_ok = False

        results = await bambu_ftp.list_directories_result_async(IP, "code", ["/timelapse", "/record"])

        assert card.listed == []
        assert all(not r.available and not r.missing for r in results.values())


class TestMissingDirectoriesAreNotAskedAgain:
    def _printer(self, main, monkeypatch, sdcard=True):
        status = SimpleNamespace(sdcard=sdcard, sdcard_reported=True)
        monkeypatch.setattr(main.printer_manager, "get_status", lambda _pid: status)
        return SimpleNamespace(id=41, ip_address=IP, access_code="code", model="X2D"), status

    async def test_the_x2d_card_is_one_listing_a_round(self, card, monkeypatch):
        from backend.app import main

        printer, _ = self._printer(main, monkeypatch)

        for _ in range(3):
            assert await main._list_timelapse_videos(printer) == ([], None)

        assert card.connects == 3
        assert card.listed == list(main._TIMELAPSE_DIRECTORIES) + ["/timelapse", "/timelapse"]

    async def test_the_baseline_shares_what_the_scan_learnt(self, card, monkeypatch):
        from backend.app import main

        printer, _ = self._printer(main, monkeypatch)
        await main._list_timelapse_videos(printer)
        card.listed = []

        assert await main._read_timelapse_baseline(printer) == (set(), True)
        assert card.listed == ["/timelapse"]

    async def test_a_directory_that_failed_is_asked_again(self, card, monkeypatch):
        """Only a 550 is an answer about the card."""
        from backend.app import main

        printer, _ = self._printer(main, monkeypatch)
        card.drop_at = "/timelapse/video"
        await main._list_timelapse_videos(printer)
        card.drop_at = None
        card.listed = []

        await main._list_timelapse_videos(printer)

        assert card.listed == list(main._TIMELAPSE_DIRECTORIES)

    async def test_a_new_card_is_walked_in_full(self, card, monkeypatch):
        from backend.app import main

        printer, status = self._printer(main, monkeypatch)
        await main._list_timelapse_videos(printer)
        status.sdcard = False
        await main._list_timelapse_videos(printer)
        status.sdcard = True
        card.dirs = {"/record": [_video("b.avi")]}
        card.listed = []

        videos, path = await main._list_timelapse_videos(printer)

        assert path == "/record" and [v["name"] for v in videos] == ["b.avi"]
        assert card.listed == list(main._TIMELAPSE_DIRECTORIES)

    async def test_a_new_card_is_walked_in_full_by_the_baseline_too(self, card, monkeypatch):
        from backend.app import main

        printer, status = self._printer(main, monkeypatch)
        await main._read_timelapse_baseline(printer)
        status.sdcard = False
        await main._read_timelapse_baseline(printer)
        status.sdcard = True
        card.listed = []

        await main._read_timelapse_baseline(printer)

        assert card.listed == list(main._TIMELAPSE_DIRECTORIES)

    async def test_a_card_with_no_timelapse_directory_is_read_without_asking(self, card, monkeypatch):
        from backend.app import main

        printer, _ = self._printer(main, monkeypatch)
        card.dirs = {}
        assert await main._read_timelapse_baseline(printer) == (set(), True)
        connects = card.connects

        assert await main._read_timelapse_baseline(printer) == (set(), True)
        assert card.connects == connects


class TestNoParallelWalk:
    async def test_the_baseline_waits_for_the_scan_on_the_same_printer(self, monkeypatch):
        """The last print's scan and the next print's baseline used to walk
        the card side by side, in the burst a print start already makes."""
        from backend.app import main

        status = SimpleNamespace(sdcard=True, sdcard_reported=True)
        monkeypatch.setattr(main.printer_manager, "get_status", lambda _pid: status)
        printer = SimpleNamespace(id=42, ip_address=IP, access_code="code", model="X2D")
        running = 0
        most = 0

        async def _list(ip, code, paths, timeout=30.0, socket_timeout=None, printer_model=None):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.05)
            running -= 1
            return {p: FileListResult(files=[], available=True) for p in paths}

        monkeypatch.setattr(bambu_ftp, "list_directories_result_async", _list)

        await asyncio.gather(main._list_timelapse_videos(printer), main._read_timelapse_baseline(printer))

        assert most == 1

    async def test_a_listing_that_tripped_the_cool_off_stops_the_one_waiting(self, monkeypatch):
        from backend.app import main

        status = SimpleNamespace(sdcard=True, sdcard_reported=True)
        monkeypatch.setattr(main.printer_manager, "get_status", lambda _pid: status)
        printer = SimpleNamespace(id=43, ip_address=IP, access_code="code", model="X2D")
        calls = 0

        async def _list(ip, code, paths, timeout=30.0, socket_timeout=None, printer_model=None):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            bambu_ftp._record_ftps_stall(ip, "listing timed out")
            return {p: FileListResult(files=[], available=False, timed_out=True) for p in paths}

        monkeypatch.setattr(bambu_ftp, "list_directories_result_async", _list)

        scan, baseline = await asyncio.gather(
            main._list_timelapse_videos(printer), main._read_timelapse_baseline(printer)
        )

        assert calls == 1
        assert baseline == (set(), False)
