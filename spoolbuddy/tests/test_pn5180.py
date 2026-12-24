"""Tests for daemon.pn5180 — ISO 14443-3 cascade levels in activate_type_a() (#3258).

The PN5180 is replaced by a fake of its register and transceive commands with
one tag in the field, so the real anticollision and SELECT sequence runs.
"""

import importlib
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SEL = (0x93, 0x95, 0x97)
CT = 0x88

UID_4 = bytes.fromhex("1A2B3C4D")  # Bambu tag: MIFARE Classic 1K, single-size UID
UID_7 = bytes.fromhex("04ECE673D32A81")  # NTAG215 from #3258, double-size UID
UID_10 = bytes.fromhex("04112233445566778899")  # triple-size UID


def _bcc(part: bytes) -> int:
    return part[0] ^ part[1] ^ part[2] ^ part[3]


def _cascade_parts(uid: bytes) -> list[bytes]:
    """The four UID bytes a tag answers at each cascade level (ISO 14443-3)."""
    if len(uid) == 4:
        return [uid]
    if len(uid) == 7:
        return [bytes([CT]) + uid[:3], uid[3:]]
    return [bytes([CT]) + uid[:3], bytes([CT]) + uid[3:6], uid[6:]]


class FakeChip:
    """Register and transceive commands of a PN5180 with one Type A tag in the field.

    The tag answers WUPA/REQA, then anticollision and SELECT of the cascade level
    it is at, and nothing else. Like a real tag, it ignores an anticollision
    frame sent with CRC and a SELECT sent without one.
    """

    def __init__(self, uid: bytes, sak: int, parts: list[bytes] | None = None, bad_bcc_level=None, gone_at_level=None):
        self.parts = parts if parts is not None else _cascade_parts(uid)
        self.sak = sak
        self.bad_bcc_level = bad_bcc_level
        self.gone_at_level = gone_at_level
        self.regs = {0x00: 0, 0x12: 0, 0x19: 0}
        self.frames: list[bytes] = []
        self.level = None  # cascade level the tag is at; None until woken
        self.response = b""

    # -- PN5180 commands --

    def write_reg(self, reg, val):
        self.regs[reg] = val

    def write_reg_or(self, reg, mask):
        self.regs[reg] = self.regs.get(reg, 0) | mask

    def write_reg_and(self, reg, mask):
        self.regs[reg] = self.regs.get(reg, 0) & mask

    def read_reg(self, reg):
        if reg == 0x13:  # RX_STATUS: received length in bits 0-8
            return len(self.response)
        return self.regs.get(reg, 0)

    def read_data(self, length):
        return self.response[:length]

    def send_data(self, data, valid_bits=0x00):
        frame = bytes(data)
        self.frames.append(frame)
        self.response = self._answer(frame)

    # -- tag --

    def _answer(self, frame: bytes) -> bytes:
        crc = bool(self.regs[0x19] & 0x01) and bool(self.regs[0x12] & 0x01)
        if frame in (b"\x52", b"\x26"):
            self.level = 0
            return b"\x44\x00"  # ATQA
        if self.level is None or self.level >= len(self.parts) or self.level == self.gone_at_level:
            return b""
        if frame[0] != SEL[self.level]:
            return b""
        part = self.parts[self.level]
        bcc = _bcc(part)
        if frame[1:] == b"\x20":
            if crc:
                return b""
            return part + bytes([bcc ^ 0xFF if self.level == self.bad_bcc_level else bcc])
        if frame[1:] == b"\x70" + part + bytes([bcc]):
            if not crc:
                return b""
            self.level += 1
            return bytes([0x04 if self.level < len(self.parts) else self.sak])
        return b""


@pytest.fixture
def pn5180_mod(monkeypatch):
    """daemon.pn5180 imported without gpiod/spidev, its sleeps skipped."""
    monkeypatch.setitem(sys.modules, "gpiod", MagicMock())
    monkeypatch.setitem(sys.modules, "spidev", MagicMock())
    monkeypatch.delitem(sys.modules, "daemon.pn5180", raising=False)
    mod = importlib.import_module("daemon.pn5180")
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: 0.0))
    return mod


@pytest.fixture
def read_tag_mod(monkeypatch):
    """scripts/read_tag.py, the Read Tag diagnostic, imported without gpiod/spidev, its sleeps skipped."""
    monkeypatch.setitem(sys.modules, "gpiod", MagicMock())
    monkeypatch.setitem(sys.modules, "spidev", MagicMock())
    spec = importlib.util.spec_from_file_location(
        "spoolbuddy_read_tag", Path(__file__).resolve().parents[1] / "scripts" / "read_tag.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: 0.0))
    return mod


def _reader(mod, chip: FakeChip):
    """A PN5180 whose register and transceive commands go to ``chip``."""
    nfc = mod.PN5180.__new__(mod.PN5180)
    for name in ("write_reg", "write_reg_or", "write_reg_and", "read_reg", "read_data", "send_data"):
        setattr(nfc, name, getattr(chip, name))
    for name in ("reset", "load_rf_config", "rf_on", "rf_off"):
        setattr(nfc, name, lambda *_args: None)
    return nfc


def _sels(chip: FakeChip) -> list[int]:
    return [frame[0] for frame in chip.frames if len(frame) > 1]


class TestActivateTypeA:
    def test_single_size_uid_stops_at_level_1(self, pn5180_mod):
        chip = FakeChip(UID_4, sak=0x08)

        assert _reader(pn5180_mod, chip).activate_type_a() == (UID_4, 0x08)
        assert chip.frames == [
            b"\x52",
            b"\x93\x20",
            b"\x93\x70" + UID_4 + bytes([_bcc(UID_4)]),
        ]

    def test_double_size_uid_is_read_to_level_2(self, pn5180_mod):
        """An NTAG reports all seven bytes and its final SAK, not 88 + three bytes."""
        chip = FakeChip(UID_7, sak=0x00)

        uid, sak = _reader(pn5180_mod, chip).activate_type_a()

        assert uid.hex().upper() == "04ECE673D32A81"
        assert sak == 0x00
        level2 = UID_7[3:]
        assert chip.frames[-2:] == [b"\x95\x20", b"\x95\x70" + level2 + bytes([_bcc(level2)])]

    def test_triple_size_uid_is_read_to_level_3(self, pn5180_mod):
        chip = FakeChip(UID_10, sak=0x00)

        assert _reader(pn5180_mod, chip).activate_type_a() == (UID_10, 0x00)
        assert _sels(chip) == [0x93, 0x93, 0x95, 0x95, 0x97, 0x97]

    def test_double_size_mifare_classic_keeps_its_final_sak(self, pn5180_mod):
        chip = FakeChip(UID_7, sak=0x08)

        assert _reader(pn5180_mod, chip).activate_type_a() == (UID_7, 0x08)

    def test_crc_is_off_for_each_anticollision_and_on_for_each_select(self, pn5180_mod):
        """The fake tag ignores frames with the wrong CRC setting, so a full read proves it."""
        chip = FakeChip(UID_10, sak=0x00)

        assert _reader(pn5180_mod, chip).activate_type_a() is not None
        assert chip.level == 3

    def test_bad_bcc_at_level_2_is_no_tag(self, pn5180_mod):
        chip = FakeChip(UID_7, sak=0x00, bad_bcc_level=1)

        assert _reader(pn5180_mod, chip).activate_type_a() is None
        assert b"\x95\x20" in chip.frames
        assert not any(frame.startswith(b"\x95\x70") for frame in chip.frames)

    def test_no_answer_at_level_2_is_no_tag(self, pn5180_mod):
        """A tag that leaves the field after level 1 is not reported as 88 + three bytes."""
        chip = FakeChip(UID_7, sak=0x00, gone_at_level=1)

        assert _reader(pn5180_mod, chip).activate_type_a() is None

    def test_incomplete_sak_without_cascade_tag_is_no_tag(self, pn5180_mod):
        chip = FakeChip(UID_7, sak=0x00, parts=[UID_7[:4], UID_7[3:]])

        assert _reader(pn5180_mod, chip).activate_type_a() is None
        assert 0x95 not in _sels(chip)

    def test_uid_still_incomplete_after_level_3_is_no_tag(self, pn5180_mod):
        part = bytes([CT, 0x01, 0x02, 0x03])
        chip = FakeChip(UID_10, sak=0x00, parts=[part, part, part, part])

        assert _reader(pn5180_mod, chip).activate_type_a() is None
        assert _sels(chip) == [0x93, 0x93, 0x95, 0x95, 0x97, 0x97]


class TestNfcReaderPoll:
    def test_ntag_is_reported_with_its_full_uid(self, pn5180_mod):
        from daemon.nfc_reader import NFCReader

        reader = NFCReader()
        reader._nfc = _reader(pn5180_mod, FakeChip(UID_7, sak=0x00))

        event, data = reader.poll()

        assert event == "tag_detected"
        assert data["tag_uid"] == "04ECE673D32A81"
        assert data["sak"] == 0x00
        assert data["tag_type"] == "ntag"
        # NTAGs are not Bambu tags: no block read, nothing for the backend to decode (#2685)
        assert data["raw_blocks"] is None

    def test_bambu_tag_is_reported_with_its_data_blocks(self, pn5180_mod):
        """A MIFARE Classic poll sends the blocks read_bambu_tag() read, as hex, for the backend to decode (#2685)."""
        from daemon.nfc_reader import NFCReader

        reader = NFCReader()
        reader._nfc = _reader(pn5180_mod, FakeChip(UID_4, sak=0x08))
        # Whatever blocks the driver is told to read; block 9 holds the tray UUID
        tray_uuid = bytes.fromhex("36B6C12DB3DA4A39A50C275F510BD399")
        reader._nfc.read_bambu_tag = MagicMock(
            side_effect=lambda uid: {
                block: tray_uuid if block == 9 else bytes([block]) * 16 for block in pn5180_mod.BAMBU_BLOCKS
            }
        )

        event, data = reader.poll()

        assert event == "tag_detected"
        assert data["tag_type"] == "mifare_classic"
        reader._nfc.read_bambu_tag.assert_called_once_with(UID_4)
        # Block 6 (temperatures) included, not just the blocks the tray UUID needs
        assert sorted(data["raw_blocks"], key=int) == ["1", "2", "4", "5", "6", "9"]
        assert data["raw_blocks"]["6"] == "06" * 16
        assert data["raw_blocks"]["9"] == "36B6C12DB3DA4A39A50C275F510BD399"
        assert data["tray_uuid"] == "36B6C12DB3DA4A39A50C275F510BD399"

    def test_failed_bambu_read_sends_no_blocks(self, pn5180_mod):
        from daemon.nfc_reader import NFCReader

        reader = NFCReader()
        reader._nfc = _reader(pn5180_mod, FakeChip(UID_4, sak=0x08))
        reader._nfc.read_bambu_tag = MagicMock(return_value=None)

        event, data = reader.poll()

        assert event == "tag_detected"
        assert data["raw_blocks"] is None
        assert data["tray_uuid"] is None

    @pytest.mark.parametrize(
        "error",
        [TimeoutError("PN5180 BUSY timeout"), OSError(5, "Input/output error")],
        ids=["busy-timeout", "spi-error"],
    )
    def test_reader_fault_during_bambu_read_still_reports_the_tag(self, pn5180_mod, error, caplog):
        """A fault in read_bambu_tag() must not escape poll() and stop nfc_poll_loop (#3377)."""
        from daemon.nfc_reader import NFCReader, NFCState

        reader = NFCReader()
        reader._nfc = _reader(pn5180_mod, FakeChip(UID_4, sak=0x08))
        reader._nfc.read_bambu_tag = MagicMock(side_effect=error)

        with caplog.at_level("WARNING", logger="daemon.nfc_reader"):
            event, data = reader.poll()

        assert event == "tag_detected"
        assert data["tag_uid"] == UID_4.hex().upper()
        assert data["tag_type"] == "mifare_classic"
        # Matched by UID instead; the tag stays present, so it isn't reported again
        assert data["tray_uuid"] is None
        assert reader.state == NFCState.TAG_PRESENT
        assert any("Bambu tag read failed for " + UID_4.hex().upper() in r.getMessage() for r in caplog.records)


class TestReadTagDiagnostic:
    """The Read Tag diagnostic has its own activate_type_a() and shows the UID the daemon reports."""

    @pytest.mark.parametrize(
        ("uid", "sak"), [(UID_4, 0x08), (UID_7, 0x00), (UID_10, 0x00)], ids=["4-byte", "7-byte", "10-byte"]
    )
    def test_the_full_uid_is_read(self, read_tag_mod, uid, sak):
        chip = FakeChip(uid, sak=sak)

        assert _reader(read_tag_mod, chip).activate_type_a() == (uid, sak)

    def test_a_tag_gone_at_level_2_is_no_tag(self, read_tag_mod):
        chip = FakeChip(UID_7, sak=0x00, gone_at_level=1)

        assert _reader(read_tag_mod, chip).activate_type_a() is None


# --- read_bambu_tag retries (#3377) ---

BAMBU_UID = bytes.fromhex("8659A1B2")


def _sectors(mod) -> int:
    return len({block // 4 for block in mod.BAMBU_BLOCKS})


def _make_reader(mod, auth_results, reactivate_results=None):
    """A PN5180 with the hardware calls mocked out; auth_results feeds mfc_authenticate."""
    reader = mod.PN5180.__new__(mod.PN5180)
    reader.write_reg = MagicMock()
    reader.write_reg_and = MagicMock()
    reader.mfc_authenticate = MagicMock(side_effect=auth_results)
    reader.mfc_read_block = MagicMock(side_effect=lambda block: bytes([block]) * 16)
    if reactivate_results is None:
        reader.reactivate_card = MagicMock(return_value=(BAMBU_UID, 0x08))
    else:
        reader.reactivate_card = MagicMock(side_effect=reactivate_results)
    return reader


class TestReadBambuTagReselectRetry:
    def test_failed_initial_reselect_is_retried(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [True] * _sectors(mod), reactivate_results=[None, (BAMBU_UID, 0x08)])
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert sorted(blocks) == mod.BAMBU_BLOCKS
        assert reader.reactivate_card.call_count == 2
        assert reader.mfc_authenticate.call_count == _sectors(mod)

    def test_gives_up_when_the_card_never_reselects(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [], reactivate_results=[None] * mod.BAMBU_READ_ATTEMPTS)
        assert reader.read_bambu_tag(BAMBU_UID) is None
        assert reader.reactivate_card.call_count == mod.BAMBU_READ_ATTEMPTS
        reader.mfc_authenticate.assert_not_called()

    def test_a_different_tag_is_not_read(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [], reactivate_results=[(bytes.fromhex("12E97229"), 0x08)])
        assert reader.read_bambu_tag(BAMBU_UID) is None
        assert reader.reactivate_card.call_count == 1
        reader.mfc_authenticate.assert_not_called()


class TestReadBambuTagAuthRetry:
    def test_first_try_success_does_not_reselect(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [True] * _sectors(mod))
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert sorted(blocks) == mod.BAMBU_BLOCKS
        assert reader.mfc_authenticate.call_count == _sectors(mod)
        assert reader.reactivate_card.call_count == 1  # only the initial reset

    def test_transient_failure_is_retried_after_reselect(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [False] + [True] * _sectors(mod))
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert sorted(blocks) == mod.BAMBU_BLOCKS
        assert blocks[9] == bytes([9]) * 16
        assert reader.mfc_authenticate.call_count == _sectors(mod) + 1
        assert reader.reactivate_card.call_count == 2  # initial reset + one re-select

    def test_gives_up_after_all_attempts_fail(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [False] * mod.BAMBU_READ_ATTEMPTS)
        assert reader.read_bambu_tag(BAMBU_UID) is None
        assert reader.mfc_authenticate.call_count == mod.BAMBU_READ_ATTEMPTS
        assert reader.reactivate_card.call_count == mod.BAMBU_READ_ATTEMPTS
        reader.mfc_read_block.assert_not_called()

    def test_failed_reselect_skips_to_next_attempt(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(
            mod,
            [False] + [True] * _sectors(mod),
            reactivate_results=[(BAMBU_UID, 0x08), None, (BAMBU_UID, 0x08)],
        )
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert sorted(blocks) == mod.BAMBU_BLOCKS
        # The attempt whose re-select failed never tried to authenticate
        assert reader.mfc_authenticate.call_count == _sectors(mod) + 1
        assert reader.reactivate_card.call_count == 3

    def test_a_reselect_onto_a_different_tag_is_not_used(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(
            mod,
            [False] + [True] * _sectors(mod),
            reactivate_results=[(BAMBU_UID, 0x08), (bytes.fromhex("12E97229"), 0x08), (BAMBU_UID, 0x08)],
        )
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert sorted(blocks) == mod.BAMBU_BLOCKS
        assert reader.mfc_authenticate.call_count == _sectors(mod) + 1
        assert reader.reactivate_card.call_count == 3

    def test_failure_in_later_sector_is_retried(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [True, False, False, True, True])
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert sorted(blocks) == mod.BAMBU_BLOCKS
        retried_blocks = [c.args[0] for c in reader.mfc_authenticate.call_args_list[1:4]]
        assert all(block // 4 == 1 for block in retried_blocks)


def _flaky_reads(bad_reads):
    """mfc_read_block that returns bad_reads[block] (popped in order) before the real data."""

    def read(block):
        if bad_reads.get(block):
            return bad_reads[block].pop(0)
        return bytes([block]) * 16

    return read


class TestReadBambuTagBlockRetry:
    def test_every_block_is_read_twice(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [True] * _sectors(mod))
        reader.read_bambu_tag(BAMBU_UID)
        reads = [c.args[0] for c in reader.mfc_read_block.call_args_list]
        assert reads == [block for block in mod.BAMBU_BLOCKS for _ in range(2)]

    def test_failed_block_read_redoes_the_sector(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [True] * (_sectors(mod) + 1))
        reader.mfc_read_block.side_effect = _flaky_reads({9: [None]})
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert blocks[9] == bytes([9]) * 16
        assert reader.reactivate_card.call_count == 2  # initial reset + one re-select
        assert reader.mfc_authenticate.call_count == _sectors(mod) + 1
        assert reader.mfc_authenticate.call_args_list[-1].args[0] == 9

    def test_a_corrupted_read_is_not_returned(self, pn5180_mod):
        mod = pn5180_mod
        """Two reads that disagree are retried, never passed on (#3377: a wrong tray UUID)."""
        corrupted = bytes.fromhex("ABF589198C443E7722AAF1B987B46D7E")
        reader = _make_reader(mod, [True] * (_sectors(mod) + 1))
        reader.mfc_read_block.side_effect = _flaky_reads({9: [corrupted]})
        blocks = reader.read_bambu_tag(BAMBU_UID)
        assert blocks[9] == bytes([9]) * 16
        assert reader.mfc_authenticate.call_count == _sectors(mod) + 1

    def test_gives_up_when_a_block_never_reads(self, pn5180_mod):
        mod = pn5180_mod
        reader = _make_reader(mod, [True] * (_sectors(mod) + mod.BAMBU_READ_ATTEMPTS))
        reader.mfc_read_block.side_effect = _flaky_reads({4: [None] * mod.BAMBU_READ_ATTEMPTS})
        assert reader.read_bambu_tag(BAMBU_UID) is None
        assert reader.reactivate_card.call_count == mod.BAMBU_READ_ATTEMPTS


class TestMfcReadBlockStatus:
    """mfc_read_block() accepts a frame only when RX_STATUS shows 16 bytes and nothing else (#3377).

    The values are the ones measured on a real SpoolBuddy (PN5180, genuine Bambu tag):
    every good read gave RX_STATUS 0x010; a tag's NAK gave 0x18000; no answer gave 0.
    """

    @staticmethod
    def _reader(mod, rx_status: int):
        reader = mod.PN5180.__new__(mod.PN5180)
        reader.write_reg = MagicMock()
        reader.write_reg_or = MagicMock()
        reader.set_transceive_mode = MagicMock()
        reader.send_data = MagicMock()
        reader.read_reg = MagicMock(return_value=rx_status)
        reader.read_data = MagicMock(return_value=bytes(range(16)))
        return reader

    def test_good_read_returns_the_block(self, pn5180_mod):
        reader = self._reader(pn5180_mod, 0x00000010)
        assert reader.mfc_read_block(4) == bytes(range(16))
        reader.read_reg.assert_called_once_with(0x13)
        reader.read_data.assert_called_once_with(16)

    @pytest.mark.parametrize(
        "rx_status",
        [0x00018000, 0x00000000, 0x00000008, 0x00018010, 0x00000210],
        ids=["tag-nak", "no-answer", "short-frame", "16-bytes-with-error-bits", "16-bytes-with-a-frame-bit"],
    )
    def test_anything_but_a_clean_16_byte_frame_is_a_failed_read(self, pn5180_mod, rx_status):
        reader = self._reader(pn5180_mod, rx_status)
        assert reader.mfc_read_block(4) is None
        reader.read_data.assert_not_called()


class BusyLines:
    """GPIO lines of a PN5180 whose BUSY is HIGH during the given [start, end) spans, on a fake clock."""

    def __init__(self, mod, monkeypatch, busy=()):
        self.mod = mod
        self.busy = list(busy)
        self.now = 0.0
        self.nss_low_at: list[float] = []
        self.rst_at: list[tuple[float, object]] = []
        monkeypatch.setattr(mod, "time", types.SimpleNamespace(sleep=self._sleep, monotonic=lambda: self.now))

    def _sleep(self, seconds):
        self.now += seconds

    def get_value(self, pin):
        assert pin == self.mod.BUSY_PIN
        high = any(start <= self.now < end for start, end in self.busy)
        value = self.mod.gpiod.line.Value
        return value.ACTIVE if high else value.INACTIVE

    def set_value(self, pin, value):
        if pin == self.mod.NSS_PIN and value == self.mod.gpiod.line.Value.INACTIVE:
            self.nss_low_at.append(self.now)
        if pin == self.mod.RST_PIN:
            self.rst_at.append((self.now, value))

    def reader(self):
        nfc = self.mod.PN5180.__new__(self.mod.PN5180)
        nfc._lines = self
        nfc._spi = MagicMock()
        nfc._spi.xfer2 = lambda data: [0] * len(data)
        return nfc


class TestBusyHandshake:
    """#4044: BUSY LOW before a frame, and only a short wait for BUSY HIGH after a command."""

    def test_a_command_already_done_does_not_wait_10_ms(self, pn5180_mod, monkeypatch):
        lines = BusyLines(pn5180_mod, monkeypatch)

        lines.reader().write_reg(0x03, 0xFFFFFFFF)

        assert lines.now < 0.002

    def test_a_command_still_running_is_waited_for(self, pn5180_mod, monkeypatch):
        lines = BusyLines(pn5180_mod, monkeypatch, busy=[(0.0005, 0.030)])

        lines.reader().write_reg(0x03, 0xFFFFFFFF)

        assert 0.030 <= lines.now < 0.032

    def test_nss_goes_low_only_once_busy_is_low(self, pn5180_mod, monkeypatch):
        lines = BusyLines(pn5180_mod, monkeypatch, busy=[(0.0, 0.020)])

        lines.reader().write_reg(0x03, 0xFFFFFFFF)

        assert len(lines.nss_low_at) == 1
        assert lines.nss_low_at[0] >= 0.020

    def test_reading_the_response_waits_for_busy_low_too(self, pn5180_mod, monkeypatch):
        lines = BusyLines(pn5180_mod, monkeypatch, busy=[(0.0, 0.020)])

        lines.reader()._read_response(4)

        assert lines.nss_low_at[0] >= 0.020

    def test_busy_stuck_high_is_a_timeout_and_sends_nothing(self, pn5180_mod, monkeypatch):
        lines = BusyLines(pn5180_mod, monkeypatch, busy=[(0.0, float("inf"))])

        with pytest.raises(TimeoutError):
            lines.reader().write_reg(0x03, 0xFFFFFFFF)

        assert lines.nss_low_at == []


class TestReset:
    """The reset waits are short, but keep the datasheet's minimums and the wait for BUSY LOW (#4044)."""

    def test_the_datasheet_times_are_kept(self, pn5180_mod, monkeypatch):
        lines = BusyLines(pn5180_mod, monkeypatch)

        lines.reader().reset()

        value = pn5180_mod.gpiod.line.Value
        (low_at, low), (high_at, high) = lines.rst_at
        assert (low, high) == (value.INACTIVE, value.ACTIVE)
        assert high_at - low_at >= 10e-6  # t_reset, Table 129
        assert lines.now - high_at >= 2.5e-3  # t_boot, Table 141

    def test_a_reader_still_booting_is_waited_for(self, pn5180_mod, monkeypatch):
        lines = BusyLines(pn5180_mod, monkeypatch, busy=[(0.0, 0.300)])

        lines.reader().reset()

        assert lines.now >= 0.300


class TestNtagReadWholeFrame:
    """An NTAG READ is answered with 16 data and 2 CRC bytes; fetching only 16
    left the PN5180 answering zeros until a reset, so the next select failed (#4096)."""

    @staticmethod
    def _reader(mod, rx_len: int):
        reader = mod.PN5180.__new__(mod.PN5180)
        reader.write_reg = MagicMock()
        reader.write_reg_or = MagicMock()
        reader.write_reg_and = MagicMock()
        reader.set_transceive_mode = MagicMock()
        reader.send_data = MagicMock()
        reader.read_reg = MagicMock(side_effect=lambda reg: rx_len if reg == 0x13 else 0)
        reader.read_data = MagicMock(side_effect=lambda n: bytes(range(n)))
        return reader

    def test_the_whole_frame_is_fetched_and_the_crc_dropped(self, pn5180_mod):
        reader = self._reader(pn5180_mod, 18)
        assert reader.ntag_read_pages(4, 4) == bytes(range(16))
        reader.read_data.assert_called_once_with(18)

    def test_several_reads_each_fetch_their_frame(self, pn5180_mod):
        reader = self._reader(pn5180_mod, 18)
        assert reader.ntag_read_pages(4, 8) == bytes(range(16)) * 2
        assert [c.args for c in reader.read_data.call_args_list] == [(18,), (18,)]

    @pytest.mark.parametrize("rx_len", [0, 15, 19, 511])
    def test_a_length_that_is_no_read_answer_is_refused(self, pn5180_mod, rx_len):
        reader = self._reader(pn5180_mod, rx_len)
        assert reader.ntag_read_pages(4, 4) is None
        reader.read_data.assert_not_called()
