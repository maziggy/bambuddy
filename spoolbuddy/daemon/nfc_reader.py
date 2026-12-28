"""NFC reader wrapper with state machine for tag presence detection."""

import logging
import time
from enum import Enum, auto

logger = logging.getLogger(__name__)

MISS_THRESHOLD = 3  # Consecutive misses before declaring tag removed
ERROR_RECOVERY_THRESHOLD = 10  # Consecutive errors before attempting RF reset
MAX_NTAG_DATA_BYTES = 888  # Maximum NTAG216 user data accepted by the scan API.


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
        self._error_count = 0
        self._poll_count = 0
        self._last_status_log = 0.0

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
        self._nfc.reset()
        self._nfc.load_rf_config(0x00, 0x80)
        time.sleep(0.010)
        self._nfc.rf_on()
        time.sleep(0.030)
        self._nfc.set_transceive_mode()

    def _full_reset(self):
        """Full hardware reset + RF init to recover from stuck state."""
        try:
            self._init_rf()
            self._error_count = 0
            logger.info("NFC reader recovered after full reset")
            return True
        except Exception as e:
            logger.warning("NFC full reset failed: %s", e)
            return False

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

    def _read_ntag_ndef(self, uid: bytes) -> str | None:
        """Read the selected tag's bounded Type 2 user data area."""
        try:
            cc = self._nfc.ntag_read_pages(start_page=3, num_pages=1)
            if not cc or len(cc) < 4 or cc[0] != 0xE1 or cc[1] >> 4 != 1 or cc[3] >> 4 != 0:
                return None
            length = cc[2] * 8
            if not 16 <= length <= MAX_NTAG_DATA_BYTES:
                return None
            pages = length // 4
            aligned, tail = divmod(pages, 4)
            data = self._nfc.ntag_read_pages(start_page=4, num_pages=aligned * 4)
            if data is None or len(data) != aligned * 16:
                return None
            if tail:
                # PN5180's READ returns four pages every time. Overlap the
                # final window to keep it inside the user data area.
                last = self._nfc.ntag_read_pages(start_page=pages, num_pages=4)
                if last is None or len(last) != 16:
                    return None
                data += last[-tail * 4 :]
            selected = self._nfc.reactivate_card()
            if not selected or selected[0] != uid or selected[1] not in (0x00, 0x04):
                return None
            return data.hex()
        except Exception as exc:
            logger.debug("NTAG user data could not be read: %s", type(exc).__name__)
            return None

    def write_ntag(
        self, data: bytes, data_v2: bytes | None = None, *, start_deadline: float | None = None
    ) -> tuple[bool, str]:
        """Write raw NDEF bytes to currently present NTAG tag.

        *data* is OpenTag3D v1, which fits every NTAG. *data_v2* (OpenTag3D
        2.004, #3500) is written instead when the tag's Capability Container
        says it has room for it; v2 does not fit an NTAG213.

        The Capability Container is read first: a tag whose CC is not NDEF
        (a blank MIFARE Ultralight also answers with SAK 0x00) or whose data
        area is smaller than the payload is refused rather than written past
        its end (#3076). Afterwards the pages are read back, since the PN5180
        cannot see the tag's ACK: data that reads back different fails the
        write. A missing read-back also fails verification.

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
            result = self._nfc.reactivate_card()
            if result is None:
                return False, "Failed to reactivate card for write"

            uid_bytes, sak = result
            if uid_bytes.hex().upper() != self._current_uid:
                return False, "Tag UID changed during write"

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
            selected = self._nfc.reactivate_card()
            if not selected or selected[0] != uid_bytes:
                return False, "Failed to reactivate card for write"

            if start_deadline is not None and time.monotonic() >= start_deadline:
                return False, "Tag write expired before writing began"

            # Write starting at page 4
            if not self._nfc.ntag_write_pages(start_page=4, data=data):
                return False, "Write failed"

            verified, mismatch = self._verify_written(data)
            if not verified:
                return False, mismatch or "Write could not be verified. Keep the same tag on the reader and retry."
            return True, f"Write successful (OpenTag3D {version})"
        except Exception as e:
            logger.error("NTAG write error: %s", e)
            return False, f"Write error: {e}"

    def _verify_written(self, data: bytes) -> tuple[bool | None, str]:
        """Read the written pages back and compare (#3076).

        (True, "") when they match, (False, where) when they differ, (None, "")
        when the tag could not be read back. The PN5180 used to
        get no answer to a READ right after a batch write, so the tag is
        selected afresh first; a read that still fails proves nothing either
        way, and the caller reports verification failure.
        """
        padded = data + bytes(-len(data) % 4)
        try:
            selected = self._nfc.reactivate_card()
            if not selected or selected[0].hex().upper() != self._current_uid:
                logger.warning("NTAG read-back skipped: the tag did not answer the reselect")
                return None, ""
            read = self._nfc.ntag_read_pages(start_page=4, num_pages=len(padded) // 4)
        except Exception as e:
            logger.warning("NTAG read-back failed: %s", e)
            return None, ""
        if read is None or len(read) < len(padded):
            logger.warning("NTAG read-back got no complete answer; the write is not verified")
            return None, ""
        for offset in range(0, len(padded), 4):
            if read[offset : offset + 4] != padded[offset : offset + 4]:
                page = 4 + offset // 4
                logger.warning(
                    "NTAG read-back mismatch at page %d: wrote %s, read %s",
                    page,
                    padded[offset : offset + 4].hex(),
                    read[offset : offset + 4].hex(),
                )
                return False, f"Verification failed at page {page}: the tag holds other data"
        return True, ""

    def poll(self) -> tuple[str, dict | None]:
        """Poll for tag. Returns (event_type, event_data).

        event_type: "none", "tag_detected", "tag_removed"
        """
        self._poll_count += 1

        # Periodic status log (every 60s)
        now = time.monotonic()
        if now - self._last_status_log >= 60.0:
            logger.info(
                "NFC status: state=%s, polls=%d, errors=%d, ok=%s",
                self._state.name,
                self._poll_count,
                self._error_count,
                self._ok,
            )
            self._last_status_log = now

        if self._state == NFCState.IDLE:
            # Full hardware reset before every idle poll. Each activate_type_a()
            # call that returns None corrupts the PN5180 state — subsequent calls
            # silently fail even when a tag is present. Only a full RST pin toggle
            # recovers the reader. ~240ms overhead per poll, giving ~1.8 Hz poll
            # rate which is fine for a spool tag reader.
            try:
                self._init_rf()
            except Exception as e:
                logger.warning("NFC pre-poll reset failed: %s", e)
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
            self._error_count += 1
            self._ok = False

            if self._error_count == 1:
                logger.warning("NFC poll error: %s", e)
            elif self._error_count == ERROR_RECOVERY_THRESHOLD:
                logger.warning(
                    "NFC reader stuck (%d consecutive errors), attempting recovery...",
                    self._error_count,
                )
                if self._full_reset():
                    return "none", None
                # Reset failed — will keep trying on next threshold
                self._error_count = 0
            elif self._error_count % ERROR_RECOVERY_THRESHOLD == 0:
                logger.warning("NFC recovery attempt #%d", self._error_count // ERROR_RECOVERY_THRESHOLD)
                self._full_reset()

            return "none", None

        # Successful poll — clear error streak
        if self._error_count > 0:
            logger.info("NFC reader recovered after %d errors", self._error_count)
        self._error_count = 0
        self._ok = True

        if result is not None:
            uid_bytes, sak = result
            uid_hex = uid_bytes.hex().upper()
            self._miss_count = 0

            if self._state == NFCState.IDLE:
                self._state = NFCState.TAG_PRESENT
                self._current_uid = uid_hex
                self._current_sak = sak

                # Try reading Bambu tag data
                tray_uuid = None
                tag_type = "mifare_classic" if sak in (0x08, 0x18) else "ntag" if sak in (0x00, 0x04) else "unknown"

                ndef_hex = None
                if sak in (0x08, 0x18):
                    blocks = self._nfc.read_bambu_tag(uid_bytes)
                    if blocks:
                        tray_uuid = _extract_tray_uuid(blocks)
                elif tag_type == "ntag":
                    ndef_hex = self._read_ntag_ndef(uid_bytes)

                logger.info("Tag detected: %s (SAK=0x%02X, type=%s)", uid_hex, sak, tag_type)
                return "tag_detected", {
                    "tag_uid": uid_hex,
                    "sak": sak,
                    "tag_type": tag_type,
                    "tray_uuid": tray_uuid,
                    **({"ndef_hex": ndef_hex} if ndef_hex is not None else {}),
                }

            # Tag still present — no event
            return "none", None

        # No tag found
        if self._state == NFCState.TAG_PRESENT:
            self._miss_count += 1
            if self._miss_count >= MISS_THRESHOLD:
                old_uid = self._current_uid
                self._state = NFCState.IDLE
                self._current_uid = None
                self._current_sak = None
                self._miss_count = 0
                logger.info("Tag removed: %s", old_uid)
                return "tag_removed", {"tag_uid": old_uid}

        return "none", None


def _extract_tray_uuid(blocks: dict[int, bytes]) -> str | None:
    """Extract tray_uuid from Bambu MIFARE Classic data blocks."""
    # Block 4-5 contain the tray UUID as 32 ASCII hex chars across 32 bytes.
    if 4 in blocks and 5 in blocks:
        raw = blocks[4] + blocks[5]
        try:
            # Preferred path: decode full ASCII payload, keep only hex chars.
            ascii_candidate = raw.decode("ascii", errors="ignore")
            hex_chars = "".join(ch for ch in ascii_candidate if ch in "0123456789abcdefABCDEF")
            if len(hex_chars) >= 32:
                uuid_str = hex_chars[:32].upper()
                if uuid_str != "0" * 32:
                    return uuid_str
        except Exception:
            pass

        try:
            # Fallback for partially decoded payloads: use first 16 raw bytes as hex.
            # This preserves compatibility with older decoding behavior.
            uuid_str = raw[:16].hex().upper()
            if uuid_str and uuid_str != "0" * 32:
                return uuid_str
        except Exception:
            pass
    return None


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
