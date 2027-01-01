"""Tests for daemon.nfc_reader — tag presence, NTAG writes, and tray UUID and raw blocks from Bambu tag blocks."""

import asyncio
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from daemon import nfc_reader
from daemon.config import Config
from daemon.main import nfc_poll_loop
from daemon.nfc_reader import (
    MISS_THRESHOLD,
    NFCReader,
    NFCState,
    _extract_tray_uuid,
    _raw_blocks,
    capacity_refusal,
    choose_ndef,
)

# Measured on a real spool: block 9 equals the tray_uuid the AMS reports (#984).
BLOCK9 = bytes.fromhex("9E0B0717BEE94D7887EB1D8DFD1A14F3")
# Block 4 of a "PLA Matte" spool -- what the old blocks 4+5 read sent as tray_uuid.
BLOCK4_PLA_MATTE = b"PLA Matte" + b"\x00" * 7


class TestExtractTrayUuid:
    def test_reads_block_9(self):
        blocks = {1: b"\x01" * 16, 2: b"\x02" * 16, 4: BLOCK4_PLA_MATTE, 5: b"\x00" * 16, 9: BLOCK9}
        assert _extract_tray_uuid(blocks) == "9E0B0717BEE94D7887EB1D8DFD1A14F3"

    def test_ignores_blocks_4_and_5(self):
        """Without block 9 there is no tray UUID, never the filament type from block 4."""
        blocks = {4: BLOCK4_PLA_MATTE, 5: b"\x00" * 16}
        assert _extract_tray_uuid(blocks) is None

    def test_all_zero_block_9_is_no_uuid(self):
        assert _extract_tray_uuid({9: b"\x00" * 16}) is None

    def test_short_block_9_is_no_uuid(self):
        assert _extract_tray_uuid({9: b"\x9e\x0b"}) is None

    def test_empty_blocks(self):
        assert _extract_tray_uuid({}) is None


class TestRawBlocks:
    def test_blocks_as_uppercase_hex_keyed_by_block_number(self):
        assert _raw_blocks({9: BLOCK9, 4: BLOCK4_PLA_MATTE}) == {
            "4": "504C41204D6174746500000000000000",
            "9": "9E0B0717BEE94D7887EB1D8DFD1A14F3",
        }

    def test_empty_blocks(self):
        assert _raw_blocks({}) == {}


class TestChooseNdef:
    """#3500: OpenTag3D v2 only where the tag has room for it."""

    V1 = b"\x03" + bytes(128)  # 129 bytes, fits every NTAG
    V2 = b"\x03" + bytes(188)  # 189 bytes, more than an NTAG213 holds

    def test_ntag215_gets_v2(self):
        assert choose_ndef(bytes([0xE1, 0x10, 0x3E, 0x00]), self.V1, self.V2) == (self.V2, "v2")

    def test_ntag216_gets_v2(self):
        assert choose_ndef(bytes([0xE1, 0x10, 0x6D, 0x00]), self.V1, self.V2) == (self.V2, "v2")

    def test_ntag213_gets_v1(self):
        assert choose_ndef(bytes([0xE1, 0x10, 0x12, 0x00]), self.V1, self.V2) == (self.V1, "v1")

    def test_a_cc_that_is_not_ndef_gets_v1(self):
        assert choose_ndef(bytes([0x00, 0x00, 0x3E, 0x00]), self.V1, self.V2) == (self.V1, "v1")

    def test_an_unread_cc_gets_v1(self):
        assert choose_ndef(None, self.V1, self.V2) == (self.V1, "v1")
        assert choose_ndef(b"\xe1", self.V1, self.V2) == (self.V1, "v1")


class TestWriteNtag:
    UID = bytes.fromhex("04A1B2C3D4E5F6")

    NTAG215_CC = bytes([0xE1, 0x10, 0x3E, 0x00])

    def _reader(
        self,
        cc: bytes | None = NTAG215_CC,
        read_error: Exception | None = None,
        read_back=None,
    ):
        """A reader over a fake PN5180 whose tag keeps what is written to it.

        *read_back* replaces what reading the written pages returns: a
        callable taking the written bytes, or an exception to raise.
        """
        reader = NFCReader.__new__(NFCReader)
        reader._state = NFCState.TAG_PRESENT
        reader._current_uid = self.UID.hex().upper()
        reader._current_sak = 0x00
        nfc = MagicMock()
        nfc.reactivate_card.return_value = (self.UID, 0x00)
        tag = bytearray()

        def write_pages(start_page, data):
            tag[:] = data + bytes(-len(data) % 4)
            return True

        def read_pages(start_page, num_pages):
            if start_page == 3:
                if read_error is not None:
                    raise read_error
                return cc
            if isinstance(read_back, Exception):
                raise read_back
            if read_back is not None:
                return read_back(bytes(tag))
            return bytes(tag[: num_pages * 4])

        nfc.ntag_read_pages.side_effect = read_pages
        nfc.ntag_write_pages.side_effect = write_pages
        reader._nfc = nfc
        return reader, nfc

    def _written(self, nfc) -> bytes:
        return nfc.ntag_write_pages.call_args.kwargs["data"]

    def test_an_ntag215_is_written_v2(self):
        reader, nfc = self._reader(cc=bytes([0xE1, 0x10, 0x3E, 0x00]))

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert ok
        assert "v2" in msg
        assert nfc.ntag_read_pages.call_args_list[0].kwargs == {"start_page": 3, "num_pages": 1}
        assert self._written(nfc) == TestChooseNdef.V2
        assert nfc.ntag_write_pages.call_args.kwargs["start_page"] == 4

    def test_an_ntag213_is_written_v1(self):
        reader, nfc = self._reader(cc=bytes([0xE1, 0x10, 0x12, 0x00]))

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert ok
        assert "v1" in msg
        assert self._written(nfc) == TestChooseNdef.V1

    def test_a_failed_cc_read_writes_v1(self):
        reader, nfc = self._reader(read_error=RuntimeError("BUSY timeout"))

        ok, _ = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert ok
        assert self._written(nfc) == TestChooseNdef.V1

    def test_without_v2_the_capacity_is_still_checked(self):
        # #3076: v1 alone is checked against the tag's size too.
        reader, nfc = self._reader(cc=bytes([0xE1, 0x10, 0x06, 0x00]))  # 48 bytes

        ok, msg = reader.write_ntag(TestChooseNdef.V1)

        assert not ok
        assert msg == "Tag too small: 129 bytes to write, 48 bytes of space"
        nfc.ntag_write_pages.assert_not_called()

    def test_a_tag_without_an_ndef_cc_is_refused(self):
        # A blank MIFARE Ultralight reports SAK 0x00 like an NTAG, but has no
        # NDEF Capability Container (#3076).
        reader, nfc = self._reader(cc=bytes(4))

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert not ok
        assert "Not an NDEF-formatted NTAG" in msg
        nfc.ntag_write_pages.assert_not_called()

    def test_v1_that_fits_an_ntag213_is_written(self):
        reader, nfc = self._reader(cc=bytes([0xE1, 0x10, 0x12, 0x00]))  # 144 bytes

        ok, _ = reader.write_ntag(TestChooseNdef.V1)

        assert ok
        assert self._written(nfc) == TestChooseNdef.V1


class TestWriteNtagReadBack:
    """#3076: the PN5180 can't see the tag's ACK, so the pages are read back."""

    def test_matching_data_is_a_verified_write(self):
        reader, nfc = TestWriteNtag()._reader()

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2)")
        # Read from page 4 over the whole payload, after a fresh select.
        assert nfc.ntag_read_pages.call_args_list[-1].kwargs == {"start_page": 4, "num_pages": 48}
        assert nfc.reactivate_card.call_count == 3

    def test_other_data_fails_the_write_and_names_the_page(self):
        def corrupt_page_9(written: bytes) -> bytes:
            data = bytearray(written)
            data[20] ^= 0xFF  # page 4 + 20 // 4
            return bytes(data)

        reader, _ = TestWriteNtag()._reader(read_back=corrupt_page_9)

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert not ok
        assert msg == "Verification failed at page 9: the tag holds other data"

    def test_no_answer_to_the_read_back_leaves_it_unverified(self):
        reader, _ = TestWriteNtag()._reader(read_back=lambda written: None)

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2, not verified)")

    def test_a_short_answer_leaves_it_unverified(self):
        reader, _ = TestWriteNtag()._reader(read_back=lambda written: written[:16])

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2, not verified)")

    def test_a_read_error_leaves_it_unverified(self):
        reader, _ = TestWriteNtag()._reader(read_back=RuntimeError("BUSY timeout"))

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2, not verified)")

    def test_no_answer_to_the_reselect_leaves_it_unverified(self):
        reader, nfc = TestWriteNtag()._reader()
        reader._init_rf = MagicMock()
        uid = (TestWriteNtag.UID, 0x00)
        nfc.reactivate_card.side_effect = [uid, uid] + [None] * nfc_reader.WRITE_SELECT_ATTEMPTS

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2, not verified)")
        # The read-back's select is tried like the ones before the write (#4096).
        assert nfc.reactivate_card.call_count == 2 + nfc_reader.WRITE_SELECT_ATTEMPTS


class TestWriteNtagReadBackRetry:
    """A read-back can get a short answer from an RF glitch, and the READ has no
    receive CRC: it is read again after a reset and a fresh select (#4096)."""

    def _reader(self, answers):
        """The read-back answers with ``answers`` in turn: "ok", "short", "none", "error" or "other"."""
        queue = list(answers)

        def read_back(written: bytes):
            answer = queue.pop(0)
            if answer == "error":
                raise RuntimeError("BUSY timeout")
            if answer == "other":
                data = bytearray(written)
                data[20] ^= 0xFF  # page 9
                return bytes(data)
            return {"ok": written, "short": written[:1], "none": None}[answer]

        reader, nfc = TestWriteNtag()._reader(read_back=read_back)
        reader._init_rf = MagicMock()
        return reader, nfc

    def test_a_short_answer_then_a_good_one_is_verified(self):
        reader, nfc = self._reader(["short", "ok"])

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2)")
        # A reset and a fresh select before the second read.
        assert reader._init_rf.call_count == 1
        assert nfc.reactivate_card.call_count == 4

    def test_other_data_then_a_match_is_verified(self):
        reader, _ = self._reader(["other", "ok"])

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2)")

    def test_other_data_every_time_fails_the_write(self):
        reader, _ = self._reader(["other"] * nfc_reader.READ_BACK_ATTEMPTS)

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (False, "Verification failed at page 9: the tag holds other data")

    def test_other_data_and_no_complete_answer_is_not_verified(self):
        reader, _ = self._reader(["other", "short", "other"])

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2, not verified)")

    def test_no_complete_answer_every_time_is_not_verified(self):
        reader, nfc = self._reader(["short", "none", "error"])

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2, not verified)")
        assert reader._init_rf.call_count == nfc_reader.READ_BACK_ATTEMPTS - 1

    def test_another_tag_at_the_read_back_stops_it(self):
        reader, nfc = self._reader(["ok"])
        uid = (TestWriteNtag.UID, 0x00)
        nfc.reactivate_card.side_effect = [uid, uid, (bytes.fromhex("04FFFFFFFFFFFF"), 0x00)]

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2, not verified)")
        assert [c.kwargs.get("start_page") for c in nfc.ntag_read_pages.call_args_list] == [3]

    def test_a_failed_write_is_reported_as_such(self):
        reader, nfc = TestWriteNtag()._reader()
        nfc.ntag_write_pages.side_effect = None
        nfc.ntag_write_pages.return_value = False

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (False, "Write failed")


class TestCapacityRefusal:
    def test_an_ntag213_holds_144_bytes(self):
        cc = bytes([0xE1, 0x10, 0x12, 0x00])
        assert capacity_refusal(cc, 144) is None
        assert capacity_refusal(cc, 145) == "Tag too small: 145 bytes to write, 144 bytes of space"

    def test_a_cc_that_is_not_ndef_is_refused(self):
        assert capacity_refusal(bytes([0x00, 0x00, 0x3E, 0x00]), 10) is not None

    def test_an_unread_cc_proves_nothing(self):
        assert capacity_refusal(None, 500) is None
        assert capacity_refusal(b"\xe1", 500) is None


class DeafReader:
    """A PN5180 that, after a try without an answer, hears nothing until it is reset (#4044)."""

    UID = bytes.fromhex("04A1B2C3D4E5F6")

    def __init__(self, misses=(), errors=(), removed_at=None):
        self.misses = misses  # numbers of the tries the tag on the reader does not answer
        self.errors = errors  # numbers of the tries that raise
        self.removed_at = removed_at  # number of the first try without a tag
        self.tries = 0
        self.resets = 0
        self.deaf = False

    def reset(self):
        self.resets += 1
        self.deaf = False

    def load_rf_config(self, _tx, _rx):
        pass

    def rf_on(self):
        pass

    def rf_off(self):
        pass

    def set_transceive_mode(self):
        pass

    def activate_type_a(self):
        self.tries += 1
        if self.tries in self.errors:
            raise TimeoutError("BUSY timeout")
        gone = self.removed_at is not None and self.tries >= self.removed_at
        if self.deaf or gone or self.tries in self.misses:
            self.deaf = True
            return None
        # Neither an NTAG nor a Bambu tag: nothing to read, so each tag is
        # reported on the poll that finds it (an NTAG is read first, #3657)
        return self.UID, 0x20


def _polling(nfc: DeafReader, monkeypatch) -> NFCReader:
    monkeypatch.setattr(nfc_reader, "time", types.SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: 0.0))
    reader = NFCReader()  # no hardware in the tests, so it starts without a reader
    reader._nfc = nfc
    reader._ok = True
    return reader


class TestMissWithTagPresent:
    """#4044: one missed answer must not report a tag as removed that still lies on the reader."""

    def test_a_single_miss_keeps_the_tag(self, monkeypatch):
        reader = _polling(DeafReader(misses=(3,)), monkeypatch)

        events = [reader.poll()[0] for _ in range(10)]

        assert events == ["tag_detected"] + ["none"] * 9
        assert reader.state == NFCState.TAG_PRESENT

    def test_the_reader_is_reset_only_after_a_miss(self, monkeypatch):
        nfc = DeafReader(misses=(3,))
        reader = _polling(nfc, monkeypatch)

        resets = []
        for _ in range(5):
            reader.poll()
            resets.append(nfc.resets)

        # Try 1 finds the tag (idle poll), try 3 misses, so only try 4 starts with a reset
        assert resets == [1, 1, 1, 2, 2]

    def test_a_removed_tag_is_still_reported_after_the_same_number_of_misses(self, monkeypatch):
        reader = _polling(DeafReader(removed_at=2), monkeypatch)

        events = [reader.poll()[0] for _ in range(1 + MISS_THRESHOLD)]

        assert events == ["tag_detected"] + ["none"] * (MISS_THRESHOLD - 1) + ["tag_removed"]
        assert reader.state == NFCState.IDLE

    def test_a_failed_reset_after_a_miss_does_not_escape_poll(self, monkeypatch):
        nfc = DeafReader(misses=(2,))
        reader = _polling(nfc, monkeypatch)
        reader.poll()
        reader.poll()
        nfc.reset = MagicMock(side_effect=TimeoutError("BUSY timeout"))

        assert reader.poll() == ("none", None)


class TestPollLoopAfterAnError:
    """#4044: one reader error stopped the search until the service was restarted."""

    async def _run(self, nfc, until) -> AsyncMock:
        api = AsyncMock()
        config = Config(
            backend_url="http://localhost:5000",
            api_key="test-key",
            device_id="dev-1",
            hostname="test-host",
            nfc_poll_interval=0.0,
        )

        async def _inline_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch("daemon.main.asyncio.to_thread", _inline_to_thread):
            task = asyncio.create_task(nfc_poll_loop(config, api, {"nfc": nfc, "display": MagicMock()}))
            for _ in range(50):
                await asyncio.sleep(0)
                if until(api):
                    break
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        return api

    @pytest.mark.asyncio
    async def test_the_tag_is_found_after_a_reader_error(self, monkeypatch):
        nfc = DeafReader(errors=(1,))
        reader = _polling(nfc, monkeypatch)
        nfc.close = MagicMock()

        api = await self._run(reader, lambda api: api.tag_scanned.await_count)

        api.tag_scanned.assert_awaited_once()
        assert api.tag_scanned.await_args.kwargs["tag_uid"] == DeafReader.UID.hex().upper()
        assert reader.ok

    def test_ok_is_false_until_a_poll_succeeds_again(self, monkeypatch):
        reader = _polling(DeafReader(errors=(1,)), monkeypatch)

        reader.poll()
        assert not reader.ok
        assert reader.available

        reader.poll()
        assert reader.ok

    def test_with_a_tag_present_the_poll_after_an_error_starts_with_a_full_reset(self, monkeypatch):
        nfc = DeafReader(errors=(3,))
        reader = _polling(nfc, monkeypatch)
        reader._init_rf = MagicMock(wraps=reader._init_rf)

        full_resets = []
        for _ in range(5):
            reader.poll()
            full_resets.append(reader._init_rf.call_count)

        # Try 1 finds the tag (idle poll), try 3 fails, so only try 4 starts with a full reset
        assert full_resets == [1, 1, 1, 2, 2]
        assert reader.state == NFCState.TAG_PRESENT

    @pytest.mark.asyncio
    async def test_without_a_reader_nothing_is_polled(self):
        reader = NFCReader()
        reader._nfc = None
        reader.poll = MagicMock()

        await self._run(reader, lambda api: False)

        assert not reader.available
        reader.poll.assert_not_called()


class TestBrokenReader:
    """#4044: a reader that stays broken is polled on, but rarely, and doesn't flood the log."""

    HOUR = 3600.0

    class Clock:
        def __init__(self):
            self.now = 1000.0

        def sleep(self, seconds):
            self.now += seconds

        def monotonic(self):
            return self.now

    BUSY_STUCK = ("reset", "activate_type_a")  # every command times out
    ACTIVATION_ONLY = ("activate_type_a",)  # the reset still works

    def _broken(self, monkeypatch, calls: tuple[str, ...], tag_present: bool):
        """A reader whose *calls* start to time out."""
        clock = self.Clock()
        nfc = DeafReader()
        reader = _polling(nfc, monkeypatch)
        monkeypatch.setattr(nfc_reader, "time", clock)
        if tag_present:
            assert reader.poll()[0] == "tag_detected"
        failed_at: list[float] = []

        def fail(*_args):
            clock.sleep(2.0)
            failed_at.append(clock.now)
            raise TimeoutError("BUSY timeout")

        working = {name: getattr(nfc, name) for name in calls}

        def repair():
            for name, call in working.items():
                setattr(nfc, name, call)

        for name in calls:
            setattr(nfc, name, fail)
        return clock, nfc, reader, failed_at, repair

    @staticmethod
    def _poll_for(clock, reader, seconds) -> list[str]:
        """What nfc_poll_loop does: poll, then wait the poll interval."""
        events = []
        end = clock.now + seconds
        while clock.now < end:
            events.append(reader.poll()[0])
            clock.sleep(0.3)
        return events

    @pytest.mark.parametrize("tag_present", [False, True], ids=["idle", "tag-present"])
    @pytest.mark.parametrize("calls", [BUSY_STUCK, ACTIVATION_ONLY], ids=["busy-stuck", "activation-only"])
    def test_an_hour_with_a_broken_reader_logs_little(self, monkeypatch, caplog, calls, tag_present):
        clock, _nfc, reader, failed_at, _repair = self._broken(monkeypatch, calls, tag_present)

        caplog.clear()
        with caplog.at_level("WARNING", logger="daemon.nfc_reader"):
            events = self._poll_for(clock, reader, self.HOUR)

        assert set(events) == {"none"}
        assert not reader.ok
        # Retried about every 30 s, not every 2.3 s, with a warning for the first and every 10th
        assert 100 < len(failed_at) < 130
        assert len(caplog.records) == 1 + len(failed_at) // nfc_reader.ERROR_LOG_INTERVAL

    def test_the_wait_grows_only_while_errors_keep_coming(self, monkeypatch):
        clock, _nfc, reader, failed_at, _repair = self._broken(monkeypatch, self.BUSY_STUCK, tag_present=False)

        self._poll_for(clock, reader, 300)

        waits = [later - earlier - 2.0 for earlier, later in zip(failed_at, failed_at[1:], strict=False)]
        # The first retries come at the poll interval, so a single error costs no time
        assert all(wait < 0.5 for wait in waits[: nfc_reader.ERROR_FAST_RETRIES])
        slow = waits[nfc_reader.ERROR_FAST_RETRIES :]
        for wait, expected in zip(slow, [1, 2, 4, 8, 16, 30, 30], strict=False):
            assert expected <= wait <= expected + 0.5

    def test_a_reader_that_comes_back_finds_the_tag_and_starts_over(self, monkeypatch, caplog):
        clock, nfc, reader, failed_at, repair = self._broken(monkeypatch, self.BUSY_STUCK, tag_present=False)
        self._poll_for(clock, reader, 600)

        repair()
        assert "tag_detected" in self._poll_for(clock, reader, nfc_reader.ERROR_RETRY_MAX_S + 1)
        assert reader.ok

        # The next error is logged again and retried at the normal rate
        nfc.errors = (nfc.tries + 1,)
        with caplog.at_level("WARNING", logger="daemon.nfc_reader"):
            caplog.clear()
            reader.poll()
            assert not reader.ok
            assert [r.getMessage() for r in caplog.records] == ["NFC poll error: BUSY timeout"]
            clock.sleep(0.3)
            reader.poll()
        assert reader.ok
        assert reader.state == NFCState.TAG_PRESENT


class TestWriteNtagSelect:
    """A select before a write can get no answer even right after a reset (#4096)."""

    def test_a_select_without_an_answer_is_tried_again(self):
        reader, nfc = TestWriteNtag()._reader()
        reader._init_rf = MagicMock()
        uid = (TestWriteNtag.UID, 0x00)
        nfc.reactivate_card.side_effect = [None, uid, None, None, uid, uid]

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (True, "Write successful (OpenTag3D v2)")
        assert reader._init_rf.call_count == 3

    def test_it_gives_up_after_the_last_try(self):
        reader, nfc = TestWriteNtag()._reader()
        reader._init_rf = MagicMock()
        nfc.reactivate_card.return_value = None

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (False, "Failed to reactivate card for write")
        assert nfc.reactivate_card.call_count == nfc_reader.WRITE_SELECT_ATTEMPTS
        nfc.ntag_write_pages.assert_not_called()

    def test_another_tag_at_the_second_select_stops_the_write(self):
        reader, nfc = TestWriteNtag()._reader()
        nfc.reactivate_card.side_effect = [(TestWriteNtag.UID, 0x00), (bytes.fromhex("04FFFFFFFFFFFF"), 0x00)]

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert (ok, msg) == (False, "Tag UID changed during write")
        nfc.ntag_write_pages.assert_not_called()
