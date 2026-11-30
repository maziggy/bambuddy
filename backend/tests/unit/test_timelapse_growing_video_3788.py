"""A baseline read during the print holds the P1S's own video (#3788).

When the card could not be read at print start, it is read again during the
print (#3412), on the assumption that the printer writes its video only once
the print has ended. A P1S creates its AVI at the first layer and keeps
writing it, so the reading taken six minutes in held this print's video; the
completion scan then found "no new files since baseline" for 900 s and the
timelapse was never attached.

The reading now keeps each video's size, and a video that has grown since
counts as new. A baseline read at print start has no sizes and is unchanged.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from backend.app.models.archive import PrintArchive
from backend.app.utils.timelapse_baseline import baseline_names_now
from backend.tests.unit.test_timelapse_unread_baseline_3412 import (
    STARTED,
    _attached,
    _complete,
    _forget_baselines,  # noqa: F401 - autouse fixture
    _ftp,
    _seed,
)

OLD = "video_2026-11-27_09-12-40.avi"
OWN = "video_2026-11-28_07-51-43.avi"


def _avi(name: str, size: int) -> dict:
    return {"name": name, "size": size, "is_directory": False, "path": f"/timelapse/{name}"}


async def _reread_during_print(main, maker, printer, archive_id, card):
    """The start read failed; the re-read finds the card as ``card[0]``."""
    names: set[str] = set()
    main._timelapse_baselines[printer.id] = names
    main._timelapse_baselines_unread.add(printer.id)
    reading = card[0]
    card[0] = None
    task = asyncio.create_task(main._reread_unread_timelapse_baseline(printer.id, names, archive_id, STARTED))
    await asyncio.sleep(0.03)
    card[0] = reading
    await asyncio.wait_for(task, 2)
    return names


@pytest.mark.asyncio
class TestTheReporterChain:
    async def test_the_video_still_being_written_is_attached_once_it_has_grown(
        self, test_engine, tmp_path, monkeypatch
    ):
        from backend.app import main

        maker, printer, archive_id = await _seed(test_engine, baseline=[], unread=True)
        card: list[list[dict] | None] = [[_avi(OLD, 4096), _avi(OWN, 1000)]]
        _, session = _ftp(main, maker, monkeypatch, tmp_path, lambda: card[0])

        with session:
            names = await _reread_during_print(main, maker, printer, archive_id, card)
            assert names == {OLD, OWN}, "the reading holds this print's own video"
            async with maker() as db:
                archive = await db.get(PrintArchive, archive_id)
                assert archive.timelapse_baseline_sizes == {OLD: 4096, OWN: 1000}

            card[0] = [_avi(OLD, 4096), _avi(OWN, 250_000)]  # the print ends
            await _complete(main, archive_id, printer.id)

        attached = await _attached(maker, archive_id)
        assert attached is not None and OWN in attached

    async def test_after_a_restart_the_stored_sizes_do_the_same(self, test_engine, tmp_path, monkeypatch):
        from backend.app import main

        maker, printer, archive_id = await _seed(test_engine, baseline=[], unread=True)
        card: list[list[dict] | None] = [[_avi(OWN, 1000)]]
        _, session = _ftp(main, maker, monkeypatch, tmp_path, lambda: card[0])

        with session:
            await _reread_during_print(main, maker, printer, archive_id, card)
            # Bambuddy restarts: only the archive row remembers the reading.
            main._timelapse_baselines.clear()
            main._timelapse_baseline_sizes.clear()
            card[0] = [_avi(OWN, 250_000)]
            await _complete(main, archive_id, printer.id)

        attached = await _attached(maker, archive_id)
        assert attached is not None and OWN in attached

    async def test_after_a_restart_off_an_unreadable_card_the_stored_sizes_still_count(
        self, test_engine, tmp_path, monkeypatch
    ):
        """After the restart the card cannot be read either, so the baseline
        taken then is unread, and with two videos on the card it would not
        choose: the stored reading wins over it."""
        from backend.app import main

        maker, printer, archive_id = await _seed(test_engine, baseline=[], unread=True)
        card: list[list[dict] | None] = [[_avi(OLD, 4096), _avi(OWN, 1000)]]
        _, session = _ftp(main, maker, monkeypatch, tmp_path, lambda: card[0])

        with session:
            await _reread_during_print(main, maker, printer, archive_id, card)
            main._timelapse_baselines[printer.id] = set()
            main._timelapse_baselines_unread.add(printer.id)
            main._timelapse_baseline_sizes.clear()
            card[0] = [_avi(OLD, 4096), _avi(OWN, 250_000)]
            await _complete(main, archive_id, printer.id)

        attached = await _attached(maker, archive_id)
        assert attached is not None and OWN in attached

    async def test_a_video_that_did_not_grow_stays_an_old_one(self, test_engine, tmp_path, monkeypatch):
        """The other way round: the old video is not attached in place of
        nothing, the scan keeps waiting."""
        from backend.app import main

        maker, printer, archive_id = await _seed(test_engine, baseline=[], unread=True)
        card: list[list[dict] | None] = [[_avi(OLD, 4096)]]
        _, session = _ftp(main, maker, monkeypatch, tmp_path, lambda: card[0])

        with session:
            await _reread_during_print(main, maker, printer, archive_id, card)
            await _complete(main, archive_id, printer.id)

        assert await _attached(maker, archive_id) is None


@pytest.mark.asyncio
class TestABaselineReadAtStart:
    async def test_has_no_sizes_and_is_unchanged(self, test_engine, tmp_path, monkeypatch):
        """A video on the card before the print stays old whatever its size."""
        from backend.app import main

        maker, printer, archive_id = await _seed(test_engine, baseline=[OLD])
        _, session = _ftp(main, maker, monkeypatch, tmp_path, lambda: [_avi(OLD, 9999)])

        with session:
            await _complete(main, archive_id, printer.id)

        assert await _attached(maker, archive_id) is None

    async def test_a_new_print_drops_the_previous_runs_sizes(self, test_engine, tmp_path, monkeypatch):
        from backend.app import main

        maker, printer, archive_id = await _seed(test_engine, baseline=[OWN], unread=False)
        async with maker() as db:
            archive = await db.get(PrintArchive, archive_id)
            archive.timelapse_baseline_sizes = {OWN: 1000}
            await db.commit()
        main._timelapse_baseline_sizes[printer.id] = {OWN: 1000}
        _, session = _ftp(main, maker, monkeypatch, tmp_path, lambda: [_avi(OWN, 250_000)])
        monkeypatch.setattr(main, "spawn_background_task", lambda coro, name=None: coro.close())

        with session:
            await main._capture_timelapse_baseline_at_start(
                printer, printer.id, main.logging.getLogger(__name__), archive_id=archive_id
            )

        assert printer.id not in main._timelapse_baseline_sizes
        async with maker() as db:
            archive = await db.get(PrintArchive, archive_id)
            assert archive.timelapse_baseline == [OWN]
            assert archive.timelapse_baseline_sizes is None


@pytest.mark.asyncio
class TestManualScan:
    async def test_scan_for_timelapse_counts_a_grown_video_as_new(self):
        from backend.tests.unit.test_timelapse_scan_2704 import TestManualScanUsesTheBaseline, _video

        scan = TestManualScanUsesTheBaseline()
        archive = scan._archive([OLD, OWN])
        archive.timelapse_baseline_sizes = {OLD: 1000, OWN: 1000}

        result = await scan._scan(
            archive,
            [_video(OLD, 1000), _video(OWN, 250_000)],
            download=AsyncMock(return_value=b"x" * 250_000),
            delete=AsyncMock(),
        )

        assert result["status"] == "attached"
        assert result["filename"] == OWN


class TestBaselineNamesNow:
    def test_without_sizes_every_name_stands(self):
        assert baseline_names_now([OLD, OWN], None, [_avi(OWN, 5)]) == {OLD, OWN}

    def test_a_grown_video_leaves_the_baseline(self):
        assert baseline_names_now([OLD, OWN], {OLD: 1, OWN: 1}, [_avi(OLD, 1), _avi(OWN, 5)]) == {OLD}

    def test_a_name_without_a_size_or_off_the_card_stays(self):
        assert baseline_names_now([OLD, OWN], {OWN: 1}, [_avi(OLD, 7)]) == {OLD, OWN}
