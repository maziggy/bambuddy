from time import monotonic
from unittest.mock import MagicMock

import pytest
from daemon.nfc_reader import NFCReader, NFCState, capacity_refusal, choose_ndef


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

    @pytest.mark.parametrize("swap_before", ["write", "read_back"])
    def test_swapping_tags_cannot_confirm_a_write(self, swap_before):
        reader, nfc = TestWriteNtag()._reader()
        original = (TestWriteNtag.UID, 0x00)
        other = (bytes.fromhex("04AABBCCDDEEFF"), 0x00)
        selects = [original, other] if swap_before == "write" else [original, original, other]
        nfc.reactivate_card.side_effect = selects

        assert reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)[0] is False
        assert nfc.ntag_write_pages.call_count == (1 if swap_before == "read_back" else 0)

    def test_expired_start_deadline_sends_no_write(self):
        reader, nfc = TestWriteNtag()._reader()

        assert reader.write_ntag(TestChooseNdef.V1, start_deadline=monotonic() - 1)[0] is False
        nfc.ntag_write_pages.assert_not_called()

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

        assert not ok
        assert "verified" in msg

    def test_a_short_answer_leaves_it_unverified(self):
        reader, _ = TestWriteNtag()._reader(read_back=lambda written: written[:16])

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert not ok
        assert "verified" in msg

    def test_a_read_error_leaves_it_unverified(self):
        reader, _ = TestWriteNtag()._reader(read_back=RuntimeError("BUSY timeout"))

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert not ok
        assert "verified" in msg

    def test_no_answer_to_the_reselect_leaves_it_unverified(self):
        reader, nfc = TestWriteNtag()._reader()
        nfc.reactivate_card.side_effect = [(TestWriteNtag.UID, 0x00), (TestWriteNtag.UID, 0x00), None]

        ok, msg = reader.write_ntag(TestChooseNdef.V1, TestChooseNdef.V2)

        assert not ok
        assert "verified" in msg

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


class TestReadNtagOnScan:
    UID = bytes.fromhex("04A1B2C3D4E5F6")

    def _reader(self, sak=0x00):
        reader = NFCReader.__new__(NFCReader)
        reader._state = NFCState.IDLE
        reader._current_uid = None
        reader._current_sak = None
        reader._miss_count = 0
        reader._ok = True
        reader._error_count = 0
        reader._poll_count = 0
        reader._last_status_log = 0.0
        reader._init_rf = MagicMock()
        reader._nfc = MagicMock()
        reader._nfc.activate_type_a.return_value = (self.UID, sak)
        reader._nfc.reactivate_card.return_value = (self.UID, sak)
        return reader, reader._nfc

    def test_reads_bounded_ntag216_data_with_overlapping_last_window(self):
        reader, nfc = self._reader()
        raw = (b"\x03\x04\xd1\x01\x00T\xfe" + bytes(range(256)) * 4)[:872]
        cc = bytes([0xE1, 0x10, 0x6D, 0x00])

        def read_pages(start_page, num_pages):
            if start_page == 3:
                return cc
            assert num_pages % 4 == 0
            offset = (start_page - 4) * 4
            assert 0 <= offset < offset + num_pages * 4 <= len(raw)
            return raw[offset : offset + num_pages * 4]

        nfc.ntag_read_pages.side_effect = read_pages
        event, data = reader.poll()
        assert event == "tag_detected"
        assert data["tag_uid"] == self.UID.hex().upper()
        assert data["ndef_hex"] == raw.hex()
        assert nfc.ntag_read_pages.call_args_list[-1].kwargs == {"start_page": 218, "num_pages": 4}
        nfc.reactivate_card.assert_called_once()
        nfc.ntag_write_pages.assert_not_called()

    def test_blank_ntag_still_reports_uid_and_user_data(self):
        reader, nfc = self._reader()
        raw = b"\x03\x00\xfe" + bytes(141)
        nfc.ntag_read_pages.side_effect = [bytes([0xE1, 0x10, 0x12, 0x00]), raw]
        event, data = reader.poll()
        assert event == "tag_detected"
        assert data["ndef_hex"] == raw.hex()
        assert data["tag_type"] == "ntag"

    def test_unavailable_bad_or_swapped_tag_preserves_uid_only_scan(self):
        good_cc = bytes([0xE1, 0x10, 0x12, 0x00])
        for packets, reselected in (
            ([None], (self.UID, 0x00)),
            ([bytes([0xE1, 0x10, 0xFF, 0x00])], (self.UID, 0x00)),
            ([bytes([0xE1, 0x10, 0x12, 0xF0])], (self.UID, 0x00)),
            ([good_cc, b"\x03\x00"], (self.UID, 0x00)),
            ([good_cc, bytes(144)], (b"other", 0x00)),
        ):
            reader, nfc = self._reader()
            nfc.ntag_read_pages.side_effect = packets
            nfc.reactivate_card.return_value = reselected
            event, data = reader.poll()
            assert event == "tag_detected" and data["tag_uid"] == self.UID.hex().upper()
            assert "ndef_hex" not in data

    def test_mifare_classic_stays_on_its_existing_read_path(self):
        reader, nfc = self._reader(sak=0x08)
        nfc.read_bambu_tag.return_value = None
        event, data = reader.poll()
        assert event == "tag_detected" and data["tag_type"] == "mifare_classic"
        assert "ndef_hex" not in data
        nfc.read_bambu_tag.assert_called_once_with(self.UID)
        nfc.ntag_read_pages.assert_not_called()
