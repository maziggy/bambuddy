# SpoolBuddy Hardware Setup

## Backend connection settings

Set the backend URL and API key in the device's `spoolbuddy/.env` file. An
operator who wants to switch the URL remotely can first add the exact base URLs
to `SPOOLBUDDY_ALLOWED_BACKEND_URLS` in that file as a quoted, space-separated
list, then restart the daemon. A signed-in user with **Update Settings**
permission can queue an approved URL in the **Device** tab. Both the backend
and daemon need the updated software. The device uses its locally configured
API key for approved URLs and requires HTTPS for a remote backend. After the
device acknowledges a change, **Restart Daemon** loads it.

On existing installations, rerun the updated installer to replace the
SpoolBuddy sudoers rules and install the launcher with a fresh browser profile
on each start.

For a custom installation path, use directory names containing letters,
digits, or the characters `._+,=@:-`. The installer resolves relative paths
before writing the service configuration. The full-mode port must be an
integer from 1 through 65535.

## Materialdaten aus NFC-Tags / Filament details from NFC tags

Bei einer unbekannten Spule kann ein SpoolBuddy-Client die NTAG-Nutzdaten ab Seite 4 als `ndef_hex` an den bestehenden Scan-Endpunkt `/api/v1/spoolbuddy/nfc/tag-scanned` senden. **Zum Inventar hinzufügen** zeigt bei OpenSpool, FilaMan System und OpenTag3D die gelesenen Materialangaben. Erst die Bestätigung legt die Spule im ausgewählten Inventar an. Bereits verknüpfte Spulen werden anhand der bisherigen Kennungen gefunden. Leere und unbekannte Tags behalten den Standardablauf. Der Raspberry-Pi-Daemon liest die NTAG-Nutzdaten anhand der gemeldeten Kapazität bis maximal 888 Byte und prüft beim Lesen die Tag-Kennung. Mit aktivierter Anmeldung benötigen Empfänger der Vorschau die Berechtigung **Inventar lesen**. Spoolman speichert Material, Marke, Farbe und Gewicht. Das native Inventar kann zusätzlich Temperaturbereich, weitere Farben und Farbeffekte übernehmen.

For an unknown spool, a SpoolBuddy client can send NTAG user data from page 4 as `ndef_hex` to the existing scan endpoint `/api/v1/spoolbuddy/nfc/tag-scanned`. **Add to Inventory** previews the filament details read from OpenSpool, FilaMan System, and OpenTag3D. Confirm the preview to create the spool in the selected inventory. The existing identifiers find already linked spools. Blank and unknown tags use the standard workflow. The Raspberry Pi daemon reads up to 888 bytes of NTAG user data based on the reported capacity and checks the tag identity during the read. When authentication is enabled, preview recipients need **Inventory Read** permission. Spoolman saves material, brand, color, and weight. The native inventory can also save the temperature range, additional colors, and color effects.

## NFC-Schreibaufträge / NFC write requests

Ein Schreibauftrag wartet höchstens 60 Sekunden auf einen Tag. **Abbrechen** oder ein neuer Auftrag am selben Reader beendet den vorherigen Auftrag, solange der Daemon ihn noch nicht übernommen hat. Sobald der Daemon den Auftrag zum Schreiben übernimmt, hält PrintOps den Reader bis zum Ergebnis oder bis zu 30 weitere Sekunden für diesen Auftrag reserviert. Liegt beim Start ein im Kiosk erkannter Tag auf, ist der Auftrag an diese Tag-Kennung gebunden. PrintOps speichert die Spulenzuordnung nach bestätigtem Rücklesen der übernommenen Tag-Kennung.

Für den geschützten Schreibablauf brauchen PrintOps und der SpoolBuddy-Daemon einen passenden Softwarestand. Beende offene Schreibaufträge und stoppe den alten Daemon vor dem Versionswechsel. Starte den aktualisierten Daemon nach dem Update von PrintOps und SpoolBuddy. Bei einem älteren Daemon meldet das aktuelle Backend, dass vor dem Schreiben ein Update erforderlich ist.

A write request waits up to 60 seconds for a tag. **Cancel** or a new request on the same reader ends the previous request until the daemon claims it. Once the daemon claims it, PrintOps reserves the reader for that request for up to another 30 seconds or until the result arrives. If the kiosk already recognizes a tag when the operator starts the write, the request is tied to that tag's ID. PrintOps saves the spool assignment after a verified read-back for the claimed tag.

Guarded writes require compatible versions of PrintOps and its SpoolBuddy daemon. End pending writes and stop the old daemon before updating. Start the updated daemon after both PrintOps and SpoolBuddy have been updated. The updated backend tells older daemons that they need an update before writing.

The daemon advertises `supports_guarded_writes` on its heartbeat. It checks the current `write_id`, spool and tag with `POST /api/v1/spoolbuddy/devices/{device_id}/check-write` immediately before writing. With authentication enabled, the device uses the same **Inventory Update** permission as for its heartbeat and write result.

## PN5180 NFC Reader (SPI)

### Wiring

| PN5180 Pin | Raspberry Pi Pin | GPIO | Wire Color |
|------------|------------------|------|------------|
| 3V3        | Pin 1            | —    | Red        |
| 5V         | Pin 2            | —    | Red        |
| GND        | Pin 20           | —    | Black      |
| SCK        | Pin 23           | GPIO11 | Yellow   |
| MISO       | Pin 21           | GPIO9  | Blue     |
| MOSI       | Pin 19           | GPIO10 | Green    |
| NSS (CS)   | Pin 16           | GPIO23 | Orange   |
| BUSY       | Pin 22           | GPIO25 | White    |
| RST        | Pin 18           | GPIO24 | Brown    |

> **Power:** The PN5180 board has two power pins. 3V3 powers the IC itself,
> 5V powers the antenna booster and extends read range. Both should be connected.
> Do NOT connect 5V to the 3V3 pin — it will destroy the reader.

> **NSS:** We use GPIO23 for manual chip-select instead of the default SPI CE0
> (GPIO8) because the kernel SPI driver's automatic CS timing does not meet the
> PN5180's requirements (5µs setup, 100µs hold). The reader's NSS line is wired
> to GPIO23 only, so whether the kernel auto-toggles CE0 is electrically
> invisible to the PN5180. Pi 4 and Pi 5 are both supported — the code asks
> the driver to disable CE0 toggling but tolerates Pi 5's RP1 driver rejecting
> that request (#1424).

### Setup Steps

#### 1. Enable SPI and I2C

After a fresh Raspberry Pi OS install, SPI and I2C are disabled by default.

```bash
sudo raspi-config
# Navigate to: Interface Options -> SPI -> Enable
# Navigate to: Interface Options -> I2C -> Enable
sudo reboot
```

Verify after reboot:

```bash
ls /dev/spidev0.*
# Should show: /dev/spidev0.0  /dev/spidev0.1

ls /dev/i2c-*
# Should include: /dev/i2c-1
```

#### 2. Configure `/boot/firmware/config.txt`

Add the following lines under the `[all]` section:

```
# SpoolBuddy: I2C bus 1 for NAU7802 scale (GPIO2/GPIO3)
dtparam=i2c_arm=on

# SpoolBuddy: Disable SPI auto CS (manual CS on GPIO23 for PN5180)
dtoverlay=spi0-0cs
```

- `i2c_arm=on` enables I2C bus 1 (GPIO2/GPIO3). The NAU7802 is wired to bus 1.
  manual CS on GPIO23 because the driver's CS timing doesn't meet the PN5180's

Then reboot:

```bash
sudo reboot
```

Verify after reboot:

```bash
ls /dev/i2c-1
# Should exist

sudo i2cdetect -y 1
# Should show 0x2A (NAU7802)
```

#### 3. Install system packages

```bash
sudo apt install python3-spidev python3-libgpiod gpiod libgpiod3 i2c-tools
```

- `python3-spidev` / `libgpiod3` — system libraries for SPI and GPIO access
- `gpiod` — command-line GPIO tools (useful for debugging)

```bash
pip install spidev gpiod smbus2
```

- `spidev` — Python SPI bindings (PN5180 NFC reader)
- `gpiod` — Python GPIO bindings via libgpiod (works on both RPi 4 and RPi 5)

Wago connectors or breadboard jumpers are unreliable for SPI — the PN5180
is very sensitive to signal integrity issues (loose connections cause RF
field flickering, phantom errors, and intermittent communication failures).
**Solder all wires directly** for reliable operation.

#### 6. Verify hardware communication

Run the diagnostic script to confirm the PN5180 is responding:

```bash
sudo python3 spoolbuddy/pn5180_diag.py
```

Expected output includes product version (e.g. `v4.0`), firmware version,
register dump, and "Diagnostics complete" at the end.

#### 7. Test tag reading

```bash
sudo python3 spoolbuddy/read_tag.py
```

Place a tag on the reader. Supported tag types:

| Tag Type            | SAK    | Use Case                     |
|---------------------|--------|------------------------------|
| MIFARE Classic 1K   | `0x08` | Bambu Lab filament tags      |
| MIFARE Classic 4K   | `0x18` | Bambu Lab filament tags      |
| NTAG (213/215/216)  | `0x00` / `0x04` | SpoolEase / OpenPrintTag     |

### Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| All zeros from SPI reads | SPI not enabled | Run `raspi-config` and enable SPI, then reboot |
| `GENERAL_ERROR` on SEND_DATA | Automatic CS timing too fast | Use manual CS on GPIO23 with `spi0-0cs` overlay |
| `BUSY timeout` | Wiring issue or RST not connected | Check RST and BUSY pin connections |
| RF field flickering on/off | Loose power wires | Solder all connections |
| `No tag found` but tag is present | Wrong protocol or missing `setTransceiveMode()` | Ensure ISO 14443A config (`0x00, 0x80`) and `setTransceiveMode()` before every `SEND_DATA` |
| Auth failed for block N | Wrong key derivation | Verify HKDF uses context `"RFID-A\0"` (7 bytes including null terminator) |
| `EBUSY` when requesting GPIO8 | Kernel SPI driver owns CE0 | Use GPIO23 for NSS instead |

### Technical Notes

- SPI speed: **500 kHz** (higher speeds cause communication errors)
- SPI mode: **0** (CPOL=0, CPHA=0)


### Wiring

| NAU7802 Pin | Raspberry Pi Pin | GPIO   | Wire Color |
|-------------|------------------|--------|------------|
| VCC         | Pin 1            | —      | Red        |
| SDA         | Pin 3            | GPIO 2 | Yellow     |
| SCL         | Pin 5            | GPIO 3 | White      |
| GND         | Pin 30           | —      | Black      |

> **I2C Bus:** Uses I2C bus 1 (GPIO2/GPIO3), enabled via `dtparam=i2c_arm=on`
> in config.txt.

### Verify

```bash
sudo i2cdetect -y 1
# Should show 0x2A

sudo python3 spoolbuddy/scale_diag.py
```

The diagnostic reads 10 samples at 10 SPS and shows raw ADC values, average,
and spread. Typical idle readings are around ~500k with a spread under 20k.

The kiosk reports when the scale settles, including after a change of less
than two grams. After reconnecting, it sends the latest buffered scale and
tag state for each device. Inventory records gross scale weight in whole
grams and uses the original reading to calculate filament remaining.
