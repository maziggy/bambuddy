"""PN5180 NFC frontend driver — ported from working Pico firmware (pico-nfc-bridge.ino).

Key learnings from pico-nfc-bridge.ino:
- Must call setTransceiveMode() before every SEND_DATA
- waitBusy() must wait for HIGH then LOW (not just LOW), and only briefly for
  HIGH: after a short command BUSY is usually LOW again already (#4044)
- Bambu tags are MIFARE Classic 1K (ISO 14443A), not ISO 15693
- SPI at 500kHz, 5us CS setup, 100us post-CS delay
- MFC_AUTHENTICATE (0x0C) is a PN5180 host command — Crypto1 handled in hardware
- HKDF-SHA256 derives per-sector keys from master key + UID
"""

import hashlib
import hmac
import logging
import os
import time

import gpiod
import spidev

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


BUSY_PIN = _env_int("SPOOLBUDDY_NFC_BUSY_PIN", 25)
RST_PIN = _env_int("SPOOLBUDDY_NFC_RST_PIN", 24)
NSS_PIN = _env_int("SPOOLBUDDY_NFC_NSS_PIN", 23)  # Manual CS by default
SPI_BUS = _env_int("SPOOLBUDDY_NFC_SPI_BUS", 0)
SPI_DEVICE = _env_int("SPOOLBUDDY_NFC_SPI_DEVICE", 0)
SPI_SPEED_HZ = _env_int("SPOOLBUDDY_NFC_SPI_SPEED_HZ", 500_000)

# How long to wait for BUSY to go HIGH after a command. BUSY rises while the frame
# is still being sent, so once NSS is back HIGH a short command is often done and
# the HIGH never comes: waiting longer only adds that time to every command (#4044)
BUSY_HIGH_TIMEOUT_S = 0.001

# Reset timing. The PN5180 datasheet asks for at least 10 us of RESET_N LOW
# (t_reset, Table 129) and gives 2.3-2.5 ms until the chip takes commands
# (t_boot, Table 141); both waits leave a wide margin. reset() still waits for
# BUSY LOW afterwards (#4044).
RESET_LOW_S = 0.005
RESET_BOOT_S = 0.015
RESET_SETTLE_S = 0.005

# Bambu Lab MIFARE Classic key derivation constants (from pico-nfc-bridge.ino)
BAMBU_MASTER_KEY = bytes(
    [
        0x9A,
        0x75,
        0x9C,
        0xF2,
        0xC4,
        0xF7,
        0xCA,
        0xFF,
        0x22,
        0x2C,
        0xB9,
        0x76,
        0x9B,
        0x41,
        0xBC,
        0x96,
    ]
)
BAMBU_CONTEXT = b"RFID-A\x00"  # 7 bytes including null terminator

# Blocks to read for Bambu tag data. Block 9 (sector 2) holds the tray UUID,
# the same on both tags of a spool and equal to the AMS's tray_uuid (#984).
# Block 6 holds the drying and nozzle temperatures; with 1, 2, 4 and 5
# (material, type, colour, weight) it is sent as raw_blocks (#2685).
BAMBU_BLOCKS = [1, 2, 4, 5, 6, 9]

# Tries for the initial card re-select and for each sector (auth plus block
# reads) before a Bambu tag read is abandoned (#3377)
BAMBU_READ_ATTEMPTS = 5
# An NTAG READ answer with RX CRC off: 16 data bytes and 2 CRC bytes (#4096).
NTAG_READ_FRAME = 18

# ISO 14443-3 anticollision: SEL codes of cascade levels 1-3, the cascade tag
# that opens a level's four bytes when the UID goes on at the next level, and
# the SAK bit that says it does. A 4-byte UID ends at level 1, a 7-byte UID
# (NTAG, Ultralight) at level 2, a 10-byte UID at level 3 (#3258).
CASCADE_LEVELS = (0x93, 0x95, 0x97)
CASCADE_TAG = 0x88
SAK_UID_INCOMPLETE = 0x04


def _crc_a(data: bytes) -> bytes:
    """ISO 14443-3 CRC_A of *data*, low byte first, as a tag sends it."""
    crc = 0x6363
    for byte in data:
        byte ^= crc & 0xFF
        byte = (byte ^ (byte << 4)) & 0xFF
        crc = (crc >> 8) ^ (byte << 8) ^ (byte << 3) ^ (byte >> 4)
    return bytes([crc & 0xFF, (crc >> 8) & 0xFF])


def hkdf_derive_keys(uid: bytes) -> bytes:
    """Derive 96 bytes of MIFARE key material (16 sectors * 6 bytes each).

    Uses HKDF-SHA256 with the Bambu master key as salt and the tag UID as IKM.
    """
    # HKDF-Extract: PRK = HMAC-SHA256(salt=master_key, IKM=uid)
    prk = hmac.new(BAMBU_MASTER_KEY, uid, hashlib.sha256).digest()

    # HKDF-Expand: generate 96 bytes using context "RFID-A\0"
    okm = b""
    t = b""
    counter = 1
    while len(okm) < 96:
        t = hmac.new(prk, t + BAMBU_CONTEXT + bytes([counter]), hashlib.sha256).digest()
        okm += t
        counter += 1
    return okm[:96]


def get_sector_key(keys: bytes, block: int) -> bytes:
    """Get the 6-byte key for the sector containing the given block."""
    sector = block // 4
    return keys[sector * 6 : sector * 6 + 6]


def _find_gpio_chip():
    for path in ["/dev/gpiochip4", "/dev/gpiochip0"]:
        try:
            chip = gpiod.Chip(path)
            if "pinctrl" in chip.get_info().label:
                return chip
            chip.close()
        except (FileNotFoundError, PermissionError, OSError):
            continue
    raise RuntimeError("No GPIO chip")


class PN5180:
    def __init__(self):
        self._chip = _find_gpio_chip()
        self._lines = self._chip.request_lines(
            consumer="pn5180",
            config={
                BUSY_PIN: gpiod.LineSettings(direction=gpiod.line.Direction.INPUT),
                RST_PIN: gpiod.LineSettings(
                    direction=gpiod.line.Direction.OUTPUT, output_value=gpiod.line.Value.ACTIVE
                ),
                NSS_PIN: gpiod.LineSettings(
                    direction=gpiod.line.Direction.OUTPUT, output_value=gpiod.line.Value.ACTIVE
                ),
            },
        )
        self._spi = spidev.SpiDev()
        self._spi.open(SPI_BUS, SPI_DEVICE)
        self._spi.max_speed_hz = SPI_SPEED_HZ
        self._spi.mode = 0b00
        # #1424: Pi 5's RP1 spi-rp1 driver rejects SPI_NO_CS, which used to
        # work on Pi 4. Harmless either way on this hardware — NSS is wired
        # to GPIO23 (manual CS in _cs_low/_cs_high), so the kernel's CE0
        # toggling has no electrical effect on the reader.
        try:
            self._spi.no_cs = True
        except OSError as e:
            logger.debug("spidev.no_cs not supported (likely Pi 5 RP1 driver): %s", e)

    def close(self):
        self._spi.close()
        self._lines.release()
        self._chip.close()

    def _wait_busy_low(self, timeout_s=1.0):
        """Wait until the PN5180 is done with the previous frame; raises TimeoutError."""
        deadline = time.monotonic() + timeout_s
        while self._lines.get_value(BUSY_PIN) == gpiod.line.Value.ACTIVE:
            if time.monotonic() > deadline:
                raise TimeoutError("BUSY timeout")
            time.sleep(0.0001)

    def _cs_low(self):
        # A frame may only start with BUSY LOW (PN5180 datasheet, 11.4.1)
        self._wait_busy_low()
        self._lines.set_value(NSS_PIN, gpiod.line.Value.INACTIVE)
        time.sleep(0.000005)  # 5us setup

    def _cs_high(self):
        self._lines.set_value(NSS_PIN, gpiod.line.Value.ACTIVE)
        time.sleep(0.000100)  # 100us post-CS delay

    def _wait_busy(self, timeout_s=1.0):
        """Wait for BUSY to go HIGH (processing) then LOW (done) — matches Pico firmware."""
        deadline = time.monotonic() + min(timeout_s, BUSY_HIGH_TIMEOUT_S)
        # Wait for BUSY HIGH (PN5180 started processing)
        while self._lines.get_value(BUSY_PIN) != gpiod.line.Value.ACTIVE:
            if time.monotonic() > deadline:
                break  # Timeout waiting for HIGH — command may have processed already
            time.sleep(0.00001)
        # Wait for BUSY LOW (PN5180 done)
        self._wait_busy_low(timeout_s)

    def _cmd(self, data):
        self._cs_low()
        self._spi.xfer2(list(data))
        self._cs_high()
        self._wait_busy()

    def _read_response(self, n):
        self._cs_low()
        result = self._spi.xfer2([0xFF] * n)
        self._cs_high()
        return result

    # -- Register ops --

    def write_reg(self, reg, val):
        self._cmd([0x00, reg, val & 0xFF, (val >> 8) & 0xFF, (val >> 16) & 0xFF, (val >> 24) & 0xFF])

    def write_reg_or(self, reg, mask):
        self._cmd([0x01, reg, mask & 0xFF, (mask >> 8) & 0xFF, (mask >> 16) & 0xFF, (mask >> 24) & 0xFF])

    def write_reg_and(self, reg, mask):
        self._cmd([0x02, reg, mask & 0xFF, (mask >> 8) & 0xFF, (mask >> 16) & 0xFF, (mask >> 24) & 0xFF])

    def read_reg(self, reg):
        self._cmd([0x04, reg])
        time.sleep(0.000100)  # Extra 100us before read
        return int.from_bytes(self._read_response(4), "little")

    def read_eeprom(self, addr, length):
        self._cmd([0x07, addr, length])
        time.sleep(0.000100)
        return bytes(self._read_response(length))

    # -- Commands --

    def reset(self):
        self._lines.set_value(RST_PIN, gpiod.line.Value.INACTIVE)
        time.sleep(RESET_LOW_S)
        self._lines.set_value(RST_PIN, gpiod.line.Value.ACTIVE)
        time.sleep(RESET_BOOT_S)
        self._wait_busy(2.0)
        time.sleep(RESET_SETTLE_S)

    def load_rf_config(self, tx, rx):
        self.write_reg(0x03, 0xFFFFFFFF)  # Clear IRQs first
        time.sleep(0.000100)
        self._cmd([0x11, tx, rx])
        time.sleep(0.010)

    def rf_on(self):
        self._cmd([0x16, 0x00])
        time.sleep(0.010)

    def rf_off(self):
        self._cmd([0x17, 0x00])
        time.sleep(0.005)

    def set_pin(self, pin: int, value: bool) -> None:
        """Set the state of a control pin (NSS or RST). Value: True=ACTIVE, False=INACTIVE."""
        if pin not in (NSS_PIN, RST_PIN):
            raise ValueError("Only NSS_PIN and RST_PIN can be set via set_pin().")
        self._lines.set_value(pin, gpiod.line.Value.ACTIVE if value else gpiod.line.Value.INACTIVE)

    def get_pin(self, pin: int) -> bool:
        """Get the state of a control pin (NSS or RST). Returns True if ACTIVE, False if INACTIVE."""
        if pin not in (NSS_PIN, RST_PIN):
            raise ValueError("Only NSS_PIN and RST_PIN can be read via get_pin().")
        return self._lines.get_value(pin) == gpiod.line.Value.ACTIVE

    def set_transceive_mode(self):
        """Set SYSTEM_CONFIG command bits to TRANSCEIVE (0x03) — CRITICAL!"""
        sys_cfg = self.read_reg(0x00)
        sys_cfg = (sys_cfg & 0xFFFFFFF8) | 0x03
        self.write_reg(0x00, sys_cfg)

    def send_data(self, data, valid_bits=0x00):
        self._cs_low()
        self._spi.xfer2([0x09, valid_bits] + list(data))
        self._cs_high()
        time.sleep(0.000100)
        self._wait_busy()

    def read_data(self, length):
        self._cmd([0x0A, 0x00])
        return bytes(self._read_response(length))

    # -- ISO 14443A --

    def activate_type_a(self):
        """Full Type A activation: WUPA -> Anticollision -> SELECT, for each cascade level.

        Returns (uid, sak) with the complete 4-, 7- or 10-byte UID, cascade tags
        dropped, and the SAK of the last SELECT; or None.
        """
        # Crypto off, CRC off
        self.write_reg_and(0x00, 0xFFFFFFBF)
        self.write_reg_and(0x12, 0xFFFFFFFE)
        self.write_reg_and(0x19, 0xFFFFFFFE)
        self.write_reg(0x03, 0xFFFFFFFF)

        # Reset to IDLE then TRANSCEIVE
        sys_cfg = self.read_reg(0x00)
        self.write_reg(0x00, sys_cfg & 0xFFFFFFF8)  # IDLE
        time.sleep(0.001)
        self.write_reg(0x00, (sys_cfg & 0xFFFFFFF8) | 0x03)  # TRANSCEIVE
        time.sleep(0.002)

        # WUPA (7-bit)
        self.send_data([0x52], valid_bits=0x07)
        time.sleep(0.005)

        rx_status = self.read_reg(0x13)
        rx_len = rx_status & 0x1FF
        if rx_len < 2 or rx_len == 511:
            # Try REQA
            self.write_reg(0x03, 0xFFFFFFFF)
            time.sleep(0.002)
            self.set_transceive_mode()
            time.sleep(0.002)
            self.send_data([0x26], valid_bits=0x07)
            time.sleep(0.005)
            rx_status = self.read_reg(0x13)
            rx_len = rx_status & 0x1FF
            if rx_len < 2 or rx_len == 511:
                return None

        atqa = self.read_data(2)
        if atqa[0] == 0xFF or atqa[0] == 0x00:
            return None

        uid = b""
        for level, sel in enumerate(CASCADE_LEVELS):
            if level > 0:
                # The previous SELECT turned CRC on; anticollision frames carry none
                self.write_reg_and(0x12, 0xFFFFFFFE)
                self.write_reg_and(0x19, 0xFFFFFFFE)

            # Anti-collision
            self.write_reg(0x03, 0xFFFFFFFF)
            self.set_transceive_mode()
            time.sleep(0.002)

            self.send_data([sel, 0x20])
            time.sleep(0.010)

            rx_status = self.read_reg(0x13)
            rx_len = rx_status & 0x1FF
            if rx_len < 5 or rx_len > 64:
                return None

            uid_buf = self.read_data(5)
            part = uid_buf[:4]
            bcc = part[0] ^ part[1] ^ part[2] ^ part[3]
            if bcc != uid_buf[4]:
                return None

            # SELECT
            self.write_reg(0x03, 0xFFFFFFFF)
            self.set_transceive_mode()
            time.sleep(0.002)

            # Enable CRC for SELECT
            self.write_reg_or(0x19, 0x01)
            self.write_reg_or(0x12, 0x01)

            self.send_data([sel, 0x70, part[0], part[1], part[2], part[3], bcc])
            time.sleep(0.010)

            rx_status = self.read_reg(0x13)
            rx_len = rx_status & 0x1FF
            if rx_len < 1:
                return None

            sak_buf = self.read_data(min(rx_len, 3))
            sak = sak_buf[0]

            if not sak & SAK_UID_INCOMPLETE:
                return bytes(uid + part), sak

            # UID goes on at the next level: these four bytes are the cascade
            # tag and the next three bytes of the UID
            if part[0] != CASCADE_TAG:
                logger.debug("SAK 0x%02X at cascade level %d without cascade tag: %s", sak, level + 1, part.hex())
                return None
            uid += part[1:]

        logger.debug("UID still incomplete after cascade level 3: %s", uid.hex())
        return None

    # -- MIFARE Classic --

    def mfc_authenticate(self, block: int, key: bytes, uid: bytes) -> bool:
        """MIFARE Classic authentication via PN5180 MFC_AUTHENTICATE (0x0C).

        The PN5180 handles Crypto1 internally. After success, bit 6 of
        SYSTEM_CONFIG is set (MFC_CRYPTO1_ON) and all subsequent RF
        communication is encrypted/decrypted by the hardware.

        Args:
            block: Block number to authenticate
            key: 6-byte MIFARE Key A
            uid: 4-byte tag UID
        Returns:
            True if authentication succeeded
        """
        # Wait for BUSY LOW before starting
        deadline = time.monotonic() + 0.100
        while self._lines.get_value(BUSY_PIN) == gpiod.line.Value.ACTIVE:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.001)

        # MFC_AUTHENTICATE: [0x0C][key 6B][keyType][blockNo][uid 4B] = 13 bytes
        cmd = [0x0C] + list(key) + [0x60, block] + list(uid[:4])
        self._cs_low()
        self._spi.xfer2(cmd)
        self._cs_high()

        # Wait for BUSY HIGH then LOW (auth can take up to 1s)
        self._wait_busy(timeout_s=1.0)

        # Read 1-byte response: 0x00 = success
        self._cs_low()
        response = self._spi.xfer2([0xFF])
        self._cs_high()

        return response[0] == 0x00

    def mfc_read_block(self, block: int) -> bytes | None:
        """Read a 16-byte MIFARE Classic block (must be authenticated first).

        Returns 16 bytes of block data, or None on failure.
        """
        # Clear IRQs
        self.write_reg(0x03, 0xFFFFFFFF)

        # Set transceive mode (Crypto1 stays active from MFC_AUTHENTICATE)
        self.set_transceive_mode()
        time.sleep(0.001)

        # Enable TX and RX CRC for encrypted read
        self.write_reg_or(0x19, 0x01)
        self.write_reg_or(0x12, 0x01)

        # Send MIFARE READ command: 0x30 + block number
        self.send_data([0x30, block])
        time.sleep(0.010)

        # Check RX status: 16 bytes and nothing flagged above the length field.
        # Measured on a SpoolBuddy (#3377): every good read gave exactly 0x010,
        # while a tag's NAK set bits 15-16 (0x18000) with length 0. A frame
        # whose status carries any upper bit is treated as a failed read.
        rx_status = self.read_reg(0x13)
        rx_len = rx_status & 0x1FF
        if rx_len != 16 or rx_status & ~0x1FF:
            return None

        return self.read_data(16)

    def ntag_read_pages(self, start_page: int, num_pages: int, quiet: bool = False) -> bytes | None:
        """Read NTAG pages (4 bytes each). No authentication required.

        Uses NTAG READ command (0x30) which returns 4 pages (16 bytes) at a time.
        With *quiet*, a READ with no answer or a bad CRC is logged at debug
        level, for a caller that retries it.
        """
        # One-time setup: Crypto1 off, TX CRC on, RX CRC off, IDLE→TRANSCEIVE
        self.write_reg_and(0x00, 0xFFFFFFBF)  # Crypto1 off
        self.write_reg_or(0x19, 0x01)  # TX CRC on
        self.write_reg_and(0x12, 0xFFFFFFFE)  # RX CRC off
        self.write_reg(0x03, 0xFFFFFFFF)  # Clear IRQs

        sys_cfg = self.read_reg(0x00)
        self.write_reg(0x00, sys_cfg & 0xFFFFFFF8)  # IDLE
        time.sleep(0.001)
        self.write_reg(0x00, (sys_cfg & 0xFFFFFFF8) | 0x03)  # TRANSCEIVE
        time.sleep(0.002)

        result = bytearray()
        pages_read = 0
        while pages_read < num_pages:
            if pages_read > 0:
                # Subsequent iterations: just clear IRQs and re-enter TRANSCEIVE
                self.write_reg(0x03, 0xFFFFFFFF)
                self.set_transceive_mode()
                time.sleep(0.001)

            # READ command: 0x30 + page number -> returns 16 bytes (4 pages)
            self.send_data([0x30, start_page + pages_read])
            time.sleep(0.010)

            rx_status = self.read_reg(0x13)
            rx_len = rx_status & 0x1FF
            # 16 data bytes and, with RX CRC off, the 2 CRC bytes. 511 is the
            # chip's error value; anything longer is not a READ answer.
            if rx_len < 16 or rx_len > NTAG_READ_FRAME:
                # quiet: the caller expects this and retries (#3657)
                logger.log(
                    logging.DEBUG if quiet else logging.WARNING,
                    "NTAG read page %d: rx_len=%d (expected 16-%d), rx_status=0x%08X",
                    start_page + pages_read,
                    rx_len,
                    NTAG_READ_FRAME,
                    rx_status,
                )
                return None

            # The whole frame: fetching fewer bytes than the chip received leaves
            # the PN5180 answering every later command with zeros until a reset,
            # so the next select failed (#4096). The CRC bytes are dropped below.
            data = self.read_data(rx_len)
            # A reply that carries the tag's CRC_A must match it, or the bytes
            # are not the tag's (#3657)
            if rx_len == NTAG_READ_FRAME and _crc_a(data[:16]) != data[16:18]:
                logger.log(
                    logging.DEBUG if quiet else logging.WARNING,
                    "NTAG read page %d: CRC mismatch",
                    start_page + pages_read,
                )
                return None
            pages_to_copy = min(4, num_pages - pages_read)
            result.extend(data[: pages_to_copy * 4])
            pages_read += 4

        return bytes(result)

    def reactivate_card(self) -> tuple[bytes, int] | None:
        """RF cycle and full re-select of the card. Returns (uid, sak) or None."""
        self.rf_off()
        time.sleep(0.010)

        self.write_reg(0x03, 0xFFFFFFFF)  # Clear IRQs
        self.load_rf_config(0x00, 0x80)  # ISO 14443A
        time.sleep(0.005)

        self.rf_on()
        time.sleep(0.020)

        return self.activate_type_a()

    def _reselect_card(self) -> tuple[bytes, int] | None:
        """Clear Crypto1 state and IRQs, then re-select the card. Returns (uid, sak) or None."""
        self.write_reg_and(0x00, 0xFFFFFFBF)  # Clear MFC_CRYPTO1_ON (bit 6)
        self.write_reg(0x03, 0xFFFFFFFF)
        return self.reactivate_card()

    def read_bambu_tag(self, uid: bytes) -> dict[int, bytes] | None:
        """Read Bambu tag data blocks using HKDF-derived keys.

        Args:
            uid: 4-byte tag UID (from activate_type_a)
        Returns:
            Dict mapping block number -> 16 bytes of data, or None on failure
        """
        # Derive per-sector keys from UID
        keys = hkdf_derive_keys(uid)

        # Reactivate card (may have timed out); the re-select itself does not
        # always succeed first time
        for _ in range(BAMBU_READ_ATTEMPTS):
            result = self._reselect_card()
            if result is not None:
                break
        else:
            logger.debug("Failed to reactivate card for Bambu tag read")
            return None

        uid_check, _ = result
        if uid_check != uid:
            logger.debug("UID mismatch after reactivation: %s != %s", uid_check.hex(), uid.hex())
            return None

        # Read blocks with per-sector authentication
        sectors: dict[int, list[int]] = {}
        for block in BAMBU_BLOCKS:
            sectors.setdefault(block // 4, []).append(block)

        blocks = {}
        for sector, sector_blocks in sectors.items():
            key = get_sector_key(keys, sector_blocks[0])
            # Auth and reads do not always succeed first time, and a failure
            # halts the card or leaves Crypto1 out of step, so re-select the
            # card and redo the whole sector before retrying
            for attempt in range(BAMBU_READ_ATTEMPTS):
                if attempt:
                    logger.debug("Retrying sector %d (attempt %d)", sector, attempt + 1)
                    result = self._reselect_card()
                    if result is None or result[0] != uid:
                        continue
                sector_data = self._read_sector(sector, sector_blocks, key, uid)
                if sector_data is not None:
                    blocks.update(sector_data)
                    break
            else:
                return None

        return blocks

    def _read_sector(self, sector: int, sector_blocks: list[int], key: bytes, uid: bytes) -> dict[int, bytes] | None:
        """Authenticate a sector and read its blocks, each twice so a corrupted read is caught."""
        if not self.mfc_authenticate(sector_blocks[0], key, uid):
            logger.debug("Auth failed for block %d (sector %d)", sector_blocks[0], sector)
            return None

        blocks = {}
        for block in sector_blocks:
            data = self.mfc_read_block(block)
            if data is None or self.mfc_read_block(block) != data:
                logger.debug("Read failed for block %d", block)
                return None
            blocks[block] = data

        return blocks

    def ntag_write_page(self, page: int, data: bytes) -> bool:
        """Write 4 bytes to a single NTAG page.

        NTAG WRITE command: 0xA2 + page_number + 4 bytes data.
        TX CRC on (tag requires it). Always returns True — the 4-bit ACK
        cannot be captured by the PN5180, so NFCReader.write_ntag() reads
        the written pages back after a fresh select (#3076).
        """
        if len(data) != 4:
            return False

        # Crypto1 off, TX CRC on (tag expects CRC), RX CRC off (ACK is 4-bit, no CRC)
        self.write_reg_and(0x00, 0xFFFFFFBF)  # Crypto1 off
        self.write_reg_or(0x19, 0x01)  # TX CRC on
        self.write_reg_and(0x12, 0xFFFFFFFE)  # RX CRC off
        self.write_reg(0x03, 0xFFFFFFFF)  # Clear IRQs

        # Reset state machine: IDLE then TRANSCEIVE
        sys_cfg = self.read_reg(0x00)
        self.write_reg(0x00, sys_cfg & 0xFFFFFFF8)  # IDLE
        time.sleep(0.001)
        self.write_reg(0x00, (sys_cfg & 0xFFFFFFF8) | 0x03)  # TRANSCEIVE
        time.sleep(0.002)

        # WRITE command: 0xA2 + page + 4 bytes
        self.send_data([0xA2, page] + list(data))
        time.sleep(0.010)

        # The NTAG ACK is only 4 bits (0x0A). The PN5180 detects SOF but
        # cannot capture sub-byte frames — RX_IRQ never fires. Skip ACK
        # checking; the tag's SOF response confirms it received the command.
        return True

    def ntag_write_pages(self, start_page: int, data: bytes) -> bool:
        """Write data to consecutive NTAG pages starting at start_page.

        Pads last chunk to 4 bytes. Nothing is verified here: the PN5180
        cannot see the tag's ACK, and a READ straight after a batch write gets
        no response. NFCReader.write_ntag() selects the tag afresh and reads
        the pages back (#3076).
        """
        # Pad to 4-byte boundary
        padded = bytearray(data)
        while len(padded) % 4 != 0:
            padded.append(0x00)

        # Write page by page
        num_pages = len(padded) // 4
        for i in range(0, len(padded), 4):
            page = start_page + (i // 4)
            chunk = bytes(padded[i : i + 4])
            if not self.ntag_write_page(page, chunk):
                logger.warning("NTAG write failed at page %d (of %d pages)", page, num_pages)
                return False
            time.sleep(0.002)

        logger.info("NTAG write complete (%d pages)", num_pages)
        return True

    def read_ntag(self, uid: bytes) -> bytes | None:
        """Read NTAG pages 4-20 (NDEF data area, 68 bytes). No auth needed.

        Used for SpoolEase / OpenPrintTag community tags.
        """
        # Reactivate card
        result = self.reactivate_card()
        if result is None:
            logger.debug("Failed to reactivate card for NTAG read")
            return None

        return self.ntag_read_pages(start_page=4, num_pages=17)
