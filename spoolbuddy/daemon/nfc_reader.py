"""NFC reader wrapper with state machine for tag presence detection."""

import logging
import time
from dataclasses import dataclass
from enum import Enum, auto

logger = logging.getLogger(__name__)

# Selects before an NTAG write; one can get no answer even right after a reset (#4096).
WRITE_SELECT_ATTEMPTS = 5
# Reads of the written pages; one can get a short answer from an RF glitch (#4096).
READ_BACK_ATTEMPTS = 3

MISS_THRESHOLD = 3  # Consecutive misses before declaring tag removed

# A reader that stays broken (BUSY stuck HIGH, no power, an SPI fault) is still
# polled, as it may come back. The first errors in a row are retried at the normal
# rate, then the wait doubles from 1 s up to the maximum, and only the first error
# and every Nth after it are logged (#4044).
ERROR_FAST_RETRIES = 3
ERROR_RETRY_MAX_S = 30.0
ERROR_LOG_INTERVAL = 10

# The most the backend takes as ndef_hex (#3657): an NTAG216's 888 bytes of
# user memory (its CC reports 872 for the data area)
MAX_NDEF_AREA = 888
# NULL TLVs this long with nothing after them: an erased tag, not padding
NDEF_NULL_RUN = 32
# Tries per 4-page NDEF read: a plain READ, then reset and re-select (#3657)
NDEF_READ_ATTEMPTS = 4
# Selects before the first NDEF read, with a full RF init in between, as before
# a write: one can get no answer even right after the scan found the tag (#3657)
NDEF_SELECT_ATTEMPTS = 5
# A tag whose NDEF data was not read completely is read again on the next polls
# for this long after it arrived, before it is reported without it (#3657)
NDEF_READ_WINDOW_S = 3.0
# TLV types of an NTAG data area (NFC Forum Type 2): NULL, Lock Control,
# Memory Control, NDEF Message, proprietary, Terminator
_KNOWN_TLVS = frozenset((0x00, 0x01, 0x02, 0x03, 0xFD, 0xFE))


class NFCState(Enum):
    IDLE = auto()
    TAG_PRESENT = auto()


class NFCReader:
    def __init__(self):
        self._nfc = None
        self._state = NFCState.IDLE
        self._current_uid: str | None = None
        self._current_sak: int | None = None
        self._miss_count = 0
        self._ok = False
        self._error_count = 0  # consecutive failed polls
        self._retry_at = 0.0  # no poll before this time while errors keep coming
        self._poll_count = 0
        self._last_status_log = 0.0
        # Set once an NDEF read needed a reset to get past its first READ: this
        # reader then resets before every further READ instead of trying a
        # plain one first (#3657)
        self._ndef_reset_first = False
        self._report_pending = False  # the tag present has not been reported yet
        self._arrived_at = 0.0  # when the tag present was first found

        try:
            from .pn5180 import PN5180

            self._nfc = PN5180()
            self._init_rf()
            self._ok = True
            logger.info("NFC reader initialized")
        except Exception as e:
            logger.warning("NFC not available: %s", e)

    def _init_rf(self):
        """Full RF initialization sequence."""
        _rf_init(self._nfc)

    def _poll_failed(self, error: Exception) -> tuple[str, dict | None]:
        """Count a reader error, back off while they keep coming, and log one now and then."""
        self._error_count += 1
        self._ok = False

        slow_retries = self._error_count - ERROR_FAST_RETRIES
        if slow_retries > 0:
            delay = min(2.0 ** min(slow_retries - 1, 10), ERROR_RETRY_MAX_S)
            self._retry_at = time.monotonic() + delay

        if self._error_count == 1:
            logger.warning("NFC poll error: %s", error)
        elif self._error_count % ERROR_LOG_INTERVAL == 0:
            logger.warning("NFC reader still failing after %d tries: %s", self._error_count, error)
        return "none", None

    @property
    def available(self) -> bool:
        """Whether there is a reader to poll, also while `ok` is False after an error."""
        return self._nfc is not None

    @property
    def reader_type(self) -> str:
        """Return NFC reader hardware type."""
        return "PN5180" if self._nfc is not None else "Unknown"

    @property
    def connection(self) -> str:
        """Return NFC reader connection type."""
        return "SPI" if self._nfc is not None else "None"

    @property
    def ok(self) -> bool:
        return self._ok

    @property
    def state(self) -> NFCState:
        return self._state

    @property
    def current_uid(self) -> str | None:
        return self._current_uid

    def close(self):
        try:
            self._nfc.rf_off()
            self._nfc.close()
        except Exception:
            pass

    @property
    def current_sak(self) -> int | None:
        return self._current_sak

    def write_ntag(self, data: bytes, data_v2: bytes | None = None) -> tuple[bool, str]:
        """Write raw NDEF bytes to currently present NTAG tag.

        *data* is OpenTag3D v1, which fits every NTAG. *data_v2* (OpenTag3D
        2.004, #3500) is written instead when the tag's Capability Container
        says it has room for it; v2 does not fit an NTAG213.

        The Capability Container is read first: a tag whose CC is not NDEF
        (a blank MIFARE Ultralight also answers with SAK 0x00) or whose data
        area is smaller than the payload is refused rather than written past
        its end (#3076). Afterwards the pages are read back, since the PN5180
        cannot see the tag's ACK: data that reads back different fails the
        write. A read-back that gets no answer leaves it "not verified".

        Requires tag in TAG_PRESENT state with SAK=0x00.
        Returns (success, message).
        """
        if self._state != NFCState.TAG_PRESENT:
            return False, "No tag present"
        if self._current_sak not in (0x00, 0x04):
            return False, f"Not an NTAG (SAK=0x{self._current_sak:02X})"
        if not self._nfc:
            return False, "NFC reader not available"

        try:
            # Reactivate card before writing
            error = self._select_for_write()
            if error:
                return False, error

            # Page 3 is the Capability Container; READ returns pages 3-6.
            try:
                cc_pages = self._nfc.ntag_read_pages(start_page=3, num_pages=1)
            except Exception as e:
                logger.warning("Could not read the tag's Capability Container: %s", e)
                cc_pages = None

            version = "v1"
            if data_v2 is not None:
                data, version = choose_ndef(cc_pages, data, data_v2)
            refusal = capacity_refusal(cc_pages, len(data))
            if refusal:
                logger.warning("NTAG write refused for tag %s: %s", self._current_uid, refusal)
                return False, refusal

            # A fresh select before writing, as the write path always had.
            error = self._select_for_write()
            if error:
                return False, error

            # Write starting at page 4
            if not self._nfc.ntag_write_pages(start_page=4, data=data):
                return False, "Write failed"

            verified, mismatch = self._verify_written(data)
            if verified is False:
                return False, mismatch
            note = "" if verified else ", not verified"
            logger.info(
                "NTAG write successful%s: %d bytes (OpenTag3D %s) to tag %s",
                note,
                len(data),
                version,
                self._current_uid,
            )
            return True, f"Write successful (OpenTag3D {version}{note})"
        except Exception as e:
            logger.error("NTAG write error: %s", e)
            return False, f"Write error: {e}"

    def _select_for_write(self) -> str | None:
        """Select the tag before a write. None when the tag on the reader answered, else why not (#4096).

        A select can get no answer even right after a reset, so it is tried up
        to ``WRITE_SELECT_ATTEMPTS`` times with a full RF init (which resets the
        chip) in between. Another tag on the reader stops the write.
        """
        for attempt in range(WRITE_SELECT_ATTEMPTS):
            if attempt:
                self._init_rf()
            result = self._nfc.reactivate_card()
            if result is None:
                continue
            if attempt:
                logger.info("NTAG select before writing succeeded on try %d", attempt + 1)
            uid_bytes, _sak = result
            if uid_bytes.hex().upper() != self._current_uid:
                return "Tag UID changed during write"
            return None
        return "Failed to reactivate card for write"

    def _verify_written(self, data: bytes) -> tuple[bool | None, str]:
        """Read the written pages back and compare (#3076).

        (True, "") when they match, (False, where) when they differ, (None, "")
        when the tag could not be read back. The PN5180 used to get no answer
        to a READ right after a batch write, so the tag is selected afresh
        first, as before a write. A read can still get a short answer, and a
        reply that comes without its CRC can't be checked, so a glitch can also
        look like other data: each read is tried up to ``READ_BACK_ATTEMPTS`` times with a
        reset and a fresh select in between (#4096). Other data fails the write
        only when every read shows it; no complete read proves nothing either
        way, and the write keeps counting as done.
        """
        padded = data + bytes(-len(data) % 4)
        mismatches = 0
        mismatch = ""
        for attempt in range(READ_BACK_ATTEMPTS):
            if attempt:
                self._init_rf()
            error = self._select_for_write()
            if error:
                logger.warning("NTAG read-back stopped: %s", error)
                return None, ""
            try:
                read = self._nfc.ntag_read_pages(start_page=4, num_pages=len(padded) // 4)
            except Exception as e:
                logger.warning("NTAG read-back failed (try %d): %s", attempt + 1, e)
                continue
            if read is None or len(read) < len(padded):
                logger.warning("NTAG read-back got no complete answer (try %d)", attempt + 1)
                continue
            page = next(
                (4 + off // 4 for off in range(0, len(padded), 4) if read[off : off + 4] != padded[off : off + 4]),
                None,
            )
            if page is None:
                if attempt:
                    logger.info("NTAG read-back matched on try %d", attempt + 1)
                return True, ""
            off = (page - 4) * 4
            logger.warning(
                "NTAG read-back mismatch at page %d (try %d): wrote %s, read %s",
                page,
                attempt + 1,
                padded[off : off + 4].hex(),
                read[off : off + 4].hex(),
            )
            mismatches += 1
            mismatch = f"Verification failed at page {page}: the tag holds other data"
        if mismatches == READ_BACK_ATTEMPTS:
            return False, mismatch
        logger.warning("NTAG read-back got no complete answer; the write is not verified")
        return None, ""

    def poll(self) -> tuple[str, dict | None]:
        """Poll for tag. Returns (event_type, event_data).

        event_type: "none", "tag_detected", "tag_removed"
        """
        now = time.monotonic()
        if now < self._retry_at:
            return "none", None
        self._poll_count += 1

        # Periodic status log (every 60s)
        if now - self._last_status_log >= 60.0:
            logger.info(
                "NFC status: state=%s, polls=%d, errors=%d, ok=%s",
                self._state.name,
                self._poll_count,
                self._error_count,
                self._ok,
            )
            self._last_status_log = now

        if self._state == NFCState.IDLE or self._miss_count > 0 or self._error_count > 0:
            # Full hardware reset before every idle poll. Each activate_type_a()
            # call that returns None corrupts the PN5180 state — subsequent calls
            # silently fail even when a tag is present. Only a full RST pin toggle
            # recovers the reader. With a tag present the same goes after a miss
            # or an error: with only the light RF cycle the remaining tries would
            # miss as well, and a tag still lying there would be reported as
            # removed (#4044).
            try:
                self._init_rf()
            except Exception as e:
                # Without the reset there is nothing to ask for a tag
                return self._poll_failed(e)
        else:
            # Tag present: light RF cycle to reset card from ACTIVE back to IDLE
            # state after previous SELECT, so it responds to the next WUPA/REQA.
            try:
                self._nfc.rf_off()
                time.sleep(0.003)
                self._nfc.rf_on()
                time.sleep(0.010)
            except Exception:
                pass  # Will be caught by activate_type_a() error handling below

        try:
            result = self._nfc.activate_type_a()
        except Exception as e:
            return self._poll_failed(e)

        # Successful poll — clear error streak
        if self._error_count > 0:
            logger.info("NFC reader recovered after %d errors", self._error_count)
        self._error_count = 0
        self._retry_at = 0.0
        self._ok = True

        if result is not None:
            uid_bytes, sak = result
            uid_hex = uid_bytes.hex().upper()
            self._miss_count = 0

            if self._state == NFCState.IDLE or self._report_pending:
                if self._state == NFCState.IDLE or uid_hex != self._current_uid:
                    self._arrived_at = time.monotonic()
                self._state = NFCState.TAG_PRESENT
                self._current_uid = uid_hex
                self._current_sak = sak
                self._report_pending = True

                # Try reading Bambu tag data
                tray_uuid = None
                raw_blocks = None
                tag_type = "mifare_classic" if sak in (0x08, 0x18) else "ntag" if sak in (0x00, 0x04) else "unknown"

                if sak in (0x08, 0x18):
                    # A reader fault mid-read (a BUSY timeout, an SPI error) must
                    # not escape poll() and stop the loop: report the tag without
                    # its tray UUID, so matching falls back to the UID (#3377)
                    try:
                        blocks = self._nfc.read_bambu_tag(uid_bytes)
                    except Exception as e:
                        logger.warning("Bambu tag read failed for %s: %s", uid_hex, e)
                        blocks = None
                    if blocks:
                        tray_uuid = _extract_tray_uuid(blocks)
                        raw_blocks = _raw_blocks(blocks)

                # An NTAG's NDEF message, for the backend to decode OpenTag3D,
                # OpenSpool and FilaMan tags (#3657). As for a Bambu read, a
                # reader fault only costs the tag data, never the scan.
                ndef_hex = None
                if tag_type == "ntag":
                    stats = NdefReadStats(reset_first=self._ndef_reset_first)
                    try:
                        area = read_ndef_area(self._nfc, uid_bytes, stats)
                    except Exception as e:
                        logger.warning("NDEF read failed for %s: %s", uid_hex, e)
                        area = None
                    finally:
                        if stats.reads or stats.resets:
                            # Some PN5180s answer nothing after an NTAG READ
                            # until a hardware reset, and the light RF cycle of
                            # the next poll doesn't clear that: without this the
                            # tag would read as removed, then found again, and
                            # a write right after the scan couldn't select it.
                            try:
                                self._init_rf()
                            except Exception as e:
                                logger.warning("NFC reset after the NDEF read failed: %s", e)
                    self._ndef_reset_first = stats.reset_first
                    if area:
                        ndef_hex = area.hex().upper()
                    logger.log(
                        logging.INFO if stats.resets or stats.errors or not stats.complete else logging.DEBUG,
                        "NDEF read of %s: %d bytes, %d selects, %d READs, %d reader resets, %d errors",
                        uid_hex,
                        len(area or b""),
                        stats.selects,
                        stats.reads,
                        stats.resets,
                        stats.errors,
                    )
                    if not stats.complete:
                        waited = time.monotonic() - self._arrived_at
                        if waited < NDEF_READ_WINDOW_S:
                            # Not reported yet: the next poll reads it again. If it
                            # leaves first, its removal is not reported either.
                            return "none", None
                        logger.warning(
                            "NDEF data of %s not fully read in %.1f s, reporting it as it is", uid_hex, waited
                        )

                self._report_pending = False
                logger.info("Tag detected: %s (SAK=0x%02X, type=%s)", uid_hex, sak, tag_type)
                return "tag_detected", {
                    "tag_uid": uid_hex,
                    "sak": sak,
                    "tag_type": tag_type,
                    "tray_uuid": tray_uuid,
                    "raw_blocks": raw_blocks,
                    "ndef_hex": ndef_hex,
                }

            # Tag still present — no event
            return "none", None

        # No tag found
        if self._state == NFCState.TAG_PRESENT:
            self._miss_count += 1
            if self._miss_count >= MISS_THRESHOLD:
                old_uid = self._current_uid
                reported = not self._report_pending
                self._report_pending = False
                self._state = NFCState.IDLE
                self._current_uid = None
                self._current_sak = None
                self._miss_count = 0
                logger.info("Tag removed: %s%s", old_uid, "" if reported else " (before it was reported)")
                if not reported:
                    return "none", None
                return "tag_removed", {"tag_uid": old_uid}

        return "none", None


def _extract_tray_uuid(blocks: dict[int, bytes]) -> str | None:
    """Extract tray_uuid from Bambu MIFARE Classic data blocks.

    The tray UUID is the 16 raw bytes of block 9, as 32 uppercase hex chars.
    Both tags of a spool carry the same value, and it is what the AMS reports
    as tray_uuid. Blocks 4-5 hold the filament type ("PLA Matte"), not the UUID:
    reading them made every spool of one type share an id (#984).
    """
    data = blocks.get(9)
    if not data or len(data) < 16:
        return None
    uuid_str = data[:16].hex().upper()
    if uuid_str == "0" * 32:
        return None
    return uuid_str


def capacity_refusal(cc_pages: bytes | None, size: int) -> str | None:
    """Why *size* bytes can't go onto this tag, or None (#3076).

    *cc_pages* starts with page 3, the Capability Container. NTAG21x tags come
    with an NDEF CC (E1, version, data area size / 8, access); a blank MIFARE
    Ultralight, which also reports SAK 0x00, has none and holds 48 bytes. An
    unreadable CC proves nothing, so the write goes ahead as it always did.
    """
    if not cc_pages or len(cc_pages) < 4:
        return None
    if cc_pages[0] != 0xE1:
        return "Not an NDEF-formatted NTAG tag. Use an NTAG213, 215 or 216."
    capacity = cc_pages[2] * 8
    if size > capacity:
        return f"Tag too small: {size} bytes to write, {capacity} bytes of space"
    return None


def choose_ndef(cc_pages: bytes | None, data_v1: bytes, data_v2: bytes) -> tuple[bytes, str]:
    """Pick the OpenTag3D encoding the tag has room for (#3500).

    *cc_pages* starts with page 3, the NDEF Capability Container
    (E1, version, data area size / 8, access). v2 is chosen only when the CC
    reads as NDEF and its data area holds the whole v2 message: an NTAG213
    (size byte 0x12, 144 bytes) gets v1, an NTAG215/216 (0x3E/0x6D) gets v2.
    Anything unreadable gets v1, which fits every NTAG.
    """
    if cc_pages and len(cc_pages) >= 4 and cc_pages[0] == 0xE1 and len(data_v2) <= cc_pages[2] * 8:
        return data_v2, "v2"
    return data_v1, "v1"


@dataclass
class NdefReadStats:
    """What one NDEF read cost, and what it learned about the reader (#3657)."""

    reset_first: bool = False  # reset before each READ after the first since a select
    selects: int = 0  # tries to select the tag before the first READ
    complete: bool = False  # nothing the tag holds was missed
    reads: int = 0
    resets: int = 0
    errors: int = 0
    reads_since_select: int = 0
    fallbacks_in_a_row: int = 0  # chunks in a row that only came after a reset


def read_ndef_area(nfc, uid: bytes, stats: NdefReadStats | None = None) -> bytes | None:
    """An NTAG's data area from page 4, up to the end of its NDEF message, or None (#3657).

    Reads page 3 first (pages 3-6: the Capability Container and the first 12
    data bytes), then only as many more pages as the TLVs say the message
    needs, within the data area the CC reports. A tag without an NDEF CC, or
    one that isn't the scanned tag any more, gives None. A tag with no
    message gives the bytes up to its terminator, which the backend reports
    as blank. Reading stops early, and sends what it has for the backend to
    judge, when the bytes aren't TLVs, when a TLV claims more than the tag
    holds, and after a long run of NULL TLVs (an erased tag).
    """
    if stats is None:
        stats = NdefReadStats()
    if not _select_for_ndef(nfc, uid, stats):
        return None
    first = _read_ndef_chunk(nfc, uid, 3, stats)
    if first is None:
        return None
    stats.complete = True
    if first[0] != 0xE1:
        return None
    capacity = min(first[2] * 8, MAX_NDEF_AREA)
    data = bytearray(first[4:])
    while True:
        end = ndef_area_end(bytes(data))
        if end is not None and end > capacity:
            # A TLV longer than the tag: reading on would only fetch the whole
            # data area for the backend to call the message cut off
            return bytes(data[:capacity])
        if end is None and len(data) >= NDEF_NULL_RUN and not any(data):
            return bytes(data[:capacity])
        want = capacity if end is None else end
        if len(data) >= want:
            return bytes(data[:want])
        page = 4 + len(data) // 4
        chunk = _read_ndef_chunk(nfc, uid, page, stats)
        if chunk is None:
            # A read that stops early: send what there is, the backend says it's cut off
            stats.complete = False
            logger.warning("NDEF read stopped at page %d", page)
            return bytes(data)
        data.extend(chunk)


def _select_for_ndef(nfc, uid: bytes, stats: NdefReadStats) -> bool:
    """Select the scanned tag before its first READ; False if it isn't *uid* or never answers.

    Tried again only after a full RF init: a select that gets no answer leaves
    the PN5180 answering nothing until a reset (see NFCReader.poll()).
    """
    for attempt in range(NDEF_SELECT_ATTEMPTS):
        stats.selects += 1
        if attempt:
            stats.resets += 1
            _rf_init(nfc)
        card = nfc.reactivate_card()
        if card is None:
            continue
        if card[0] != uid:
            logger.info("NDEF read skipped: another tag answered (%s)", card[0].hex().upper())
            return False
        return True
    return False


def _read_ndef_chunk(nfc, uid: bytes, page: int, stats: NdefReadStats) -> bytes | None:
    """Pages *page* to *page* + 3 of the selected NTAG, or None.

    A plain READ first, as the daemon reads a tag back after writing it.
    The Read Tag diagnostic found that some PN5180s answer nothing after one
    NTAG READ until a hardware reset, so a READ that gets no answer, or
    raises, is retried after a reset and a fresh select of the same tag. Once
    two chunks in a row have needed that, ``stats.reset_first`` skips the
    plain READs that would only fail.
    """
    for attempt in range(NDEF_READ_ATTEMPTS):
        try:
            if (attempt or (stats.reset_first and stats.reads_since_select)) and not _reset_and_reselect(
                nfc, uid, stats
            ):
                continue
            stats.reads += 1
            stats.reads_since_select += 1
            chunk = nfc.ntag_read_pages(start_page=page, num_pages=4, quiet=True)
        except Exception as e:
            stats.errors += 1
            logger.debug("NDEF read of page %d, attempt %d: %s", page, attempt + 1, e)
            continue
        if chunk is not None and len(chunk) == 16:
            # Two chunks in a row that needed a reset is a reader that needs one
            # after every READ, not a stray error or a bad CRC
            stats.fallbacks_in_a_row = stats.fallbacks_in_a_row + 1 if attempt else 0
            if stats.fallbacks_in_a_row >= 2:
                stats.reset_first = True
            return chunk
    return None


def _rf_init(nfc) -> None:
    """Hardware reset, then the reader back to ISO 14443A with the field on."""
    nfc.reset()
    nfc.load_rf_config(0x00, 0x80)  # ISO 14443A
    time.sleep(0.010)
    nfc.rf_on()
    time.sleep(0.030)
    nfc.set_transceive_mode()


def _reset_and_reselect(nfc, uid: bytes, stats: NdefReadStats) -> bool:
    """Reset the reader and select the tag again; False if it isn't *uid*."""
    stats.resets += 1
    stats.reads_since_select = 0
    _rf_init(nfc)
    card = nfc.activate_type_a()
    return card is not None and card[0] == uid


def ndef_area_end(data: bytes) -> int | None:
    """Where to stop reading an NTAG data area, or None if *data* is too short to tell.

    The end of the NDEF Message TLV, or just past a terminator that comes
    before one. Tags written before #3500 carry a copy of the CC at page 4;
    it is skipped as the backend skips it. At a byte that isn't a TLV type
    the answer is everything read so far, so the backend sees the bytes and
    can tell another kind of tag from a blank one.
    """
    pos = 4 if len(data) > 4 and data[0] == 0xE1 and data[4] == 0x03 else 0
    while pos < len(data):
        tlv_type = data[pos]
        if tlv_type not in _KNOWN_TLVS:
            # Not TLVs (a wiped tag reads FF, other tags hold their own data):
            # no NDEF message to read on to
            return len(data)
        if tlv_type == 0x00:  # NULL
            pos += 1
            continue
        if tlv_type == 0xFE:  # Terminator: no message
            return pos + 1
        if pos + 2 > len(data):
            return None
        length = data[pos + 1]
        header = 2
        if length == 0xFF:
            if pos + 4 > len(data):
                return None
            length = (data[pos + 2] << 8) | data[pos + 3]
            header = 4
        end = pos + header + length
        if tlv_type == 0x03:  # NDEF Message
            return end
        pos = end  # Lock Control, Memory Control, proprietary
    return None


def _raw_blocks(blocks: dict[int, bytes]) -> dict[str, str]:
    """Bambu tag blocks as {"block number": "32 uppercase hex chars"}, for the backend to decode (#2685)."""
    return {str(block): data.hex().upper() for block, data in sorted(blocks.items())}
