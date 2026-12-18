"""Notice an offline printer announcing itself at a new address (#3598).

A printer that gets its address from DHCP can come back from a power cycle at
another one, and Bambuddy keeps trying the old address. Printers announce
themselves over SSDP every few seconds, serial number included, so while a
printer is offline Bambuddy listens for those announcements -- passively,
sending nothing -- and when the offline printer's serial is heard from another
address, the printer card asks whether to use it.

With the opt-in setting ``printer_address_auto_update`` the address is changed
without asking, once the TLS certificate on the new address's MQTT port
names the same serial. Either way the change goes through the printer update
route, the same as editing the address by hand.

The listener only runs while an active printer with an IPv4 address is
offline: a printer set up by hostname follows its address through DNS, and
one in maintenance mode (inactive) is offline on purpose. Announcements from
Bambuddy's own host are ignored: a virtual printer in proxy mode announces the
printer it stands in for, serial and all, from there.
"""

import asyncio
import ipaddress
import logging
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone

from cryptography import x509
from cryptography.x509.oid import NameOID
from sqlalchemy import select

from backend.app.core.database import async_session
from backend.app.core.tasks import spawn_background_task
from backend.app.core.websocket import ws_manager
from backend.app.models.printer import Printer
from backend.app.services.discovery import DiscoveredPrinter, SsdpAnnouncementListener
from backend.app.services.network_utils import get_all_interface_ips
from backend.app.services.printer_manager import printer_manager

logger = logging.getLogger(__name__)

AUTO_UPDATE_SETTING = "printer_address_auto_update"

# At startup, the printers' first connection attempts get this long before an
# unanswered one counts as offline.
STARTUP_DELAY_SECONDS = 30.0
# After a printer connects or drops, a moment for its state to settle.
REFRESH_DELAY_SECONDS = 5.0

MQTT_PORT = 8883
CERT_CONNECT_TIMEOUT = 3.0
CERT_HANDSHAKE_TIMEOUT = 10.0


@dataclass(frozen=True)
class AddressSighting:
    """An offline printer heard from an address other than its own."""

    ip_address: str
    seen_at: datetime


@dataclass(frozen=True)
class _Watched:
    printer_id: int
    ip_address: str


def _is_ipv4(address: str) -> bool:
    try:
        ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return True


def _own_addresses() -> set[str]:
    """This host's addresses, on every interface."""
    try:
        return {entry["ip"] for entry in get_all_interface_ips(include_excluded=True)}
    except Exception:
        logger.debug("Could not list this host's addresses", exc_info=True)
        return set()


def _certificate_context() -> ssl.SSLContext:
    # As the MQTT client's own context: Bambu printers use self-signed
    # certificates, so this reads the certificate rather than trusting it.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


async def read_certificate_serial(ip_address: str) -> str | None:
    """The serial the printer at ``ip_address`` names in its MQTT TLS certificate.

    A Bambu Lab printer's certificate carries its serial number as the common
    name. Reading it needs a TLS handshake only: no access code is sent.
    """
    writer: asyncio.StreamWriter | None = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip_address, MQTT_PORT),
            timeout=CERT_CONNECT_TIMEOUT,
        )
        await writer.start_tls(_certificate_context(), ssl_handshake_timeout=CERT_HANDSHAKE_TIMEOUT)
        ssl_object = writer.get_extra_info("ssl_object")
        der = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
        if not der:
            return None
        names = x509.load_der_x509_certificate(der).subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if not names:
            return None
        value = names[0].value
        serial = (value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else value).strip()
        return serial or None
    except (OSError, ValueError) as e:  # TimeoutError and ssl.SSLError are OSErrors
        logger.debug("Could not read the certificate at %s:%s: %s", ip_address, MQTT_PORT, e)
        return None
    finally:
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except OSError:
                pass  # Best-effort close of a probe connection


class PrinterAddressWatch:
    def __init__(self) -> None:
        self._listener = SsdpAnnouncementListener()
        self._watched: dict[str, _Watched] = {}  # by serial, upper case
        self._own_addresses: set[str] = set()
        self._sightings: dict[int, AddressSighting] = {}
        self._dismissed: dict[int, str] = {}  # printer id -> address the user said no to
        self._updating: set[int] = set()
        self._refresh_task: asyncio.Task | None = None
        self._started = False

    @property
    def is_listening(self) -> bool:
        return self._listener.is_running

    def start(self) -> None:
        self._started = True
        self.schedule_refresh(STARTUP_DELAY_SECONDS)

    def stop(self) -> None:
        self._started = False
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None
        self._listener.stop()
        self._watched.clear()
        self._sightings.clear()
        self._dismissed.clear()

    def get_sighting(self, printer_id: int) -> AddressSighting | None:
        return self._sightings.get(printer_id)

    def dismiss(self, printer_id: int) -> None:
        """The user keeps the printer's address: don't ask again about this one."""
        sighting = self._sightings.pop(printer_id, None)
        if sighting is not None:
            self._dismissed[printer_id] = sighting.ip_address

    def on_connection_change(self, printer_id: int, connected: bool) -> None:
        """A printer connected or dropped: re-check which printers to listen for."""
        if connected:
            self._sightings.pop(printer_id, None)
            self._dismissed.pop(printer_id, None)
        self.schedule_refresh()

    def on_address_changed(self, printer_id: int) -> None:
        """The printer's address was edited: whatever was seen is answered."""
        self._sightings.pop(printer_id, None)
        self._dismissed.pop(printer_id, None)
        self.schedule_refresh()

    def forget_printer(self, printer_id: int) -> None:
        self._sightings.pop(printer_id, None)
        self._dismissed.pop(printer_id, None)
        self._updating.discard(printer_id)
        self._watched = {serial: w for serial, w in self._watched.items() if w.printer_id != printer_id}
        self.schedule_refresh()

    def schedule_refresh(self, delay: float = REFRESH_DELAY_SECONDS) -> None:
        if not self._started:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return  # One already pending reads the state as it is by then
        self._refresh_task = spawn_background_task(self._refresh_after(delay), name="printer-address-watch-refresh")

    async def _refresh_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        await self.refresh()

    async def refresh(self) -> None:
        """Listen while some active printer with an IPv4 address is offline, and only then."""
        async with async_session() as db:
            rows = (
                await db.execute(
                    select(Printer.id, Printer.serial_number, Printer.ip_address).where(Printer.is_active.is_(True))
                )
            ).all()

        watched: dict[str, _Watched] = {}
        for printer_id, serial, ip_address in rows:
            if not serial or not _is_ipv4(ip_address) or printer_manager.is_connected(printer_id):
                continue
            watched[serial.strip().upper()] = _Watched(printer_id, ip_address)
        self._watched = watched

        watched_ids = {w.printer_id for w in watched.values()}
        for printer_id in [p for p in self._sightings if p not in watched_ids]:
            del self._sightings[printer_id]

        if watched and self._started:
            # Read each time: an interface may have come up since.
            self._own_addresses = await asyncio.to_thread(_own_addresses)
            await self._listener.start(self._on_announcement)
        else:
            self._listener.stop()

    def _on_announcement(self, found: DiscoveredPrinter) -> None:
        watched = self._watched.get(found.serial.strip().upper())
        if watched is None or found.ip_address == watched.ip_address:
            return
        if found.ip_address in self._own_addresses:
            return  # A proxy-mode virtual printer speaking for it
        printer_id = watched.printer_id
        if self._dismissed.get(printer_id) == found.ip_address:
            return
        known = self._sightings.get(printer_id)
        if known is not None and known.ip_address == found.ip_address:
            return  # Printers repeat their announcement every few seconds

        self._sightings[printer_id] = AddressSighting(found.ip_address, datetime.now(timezone.utc))
        logger.info(
            "Offline printer %s (%s) announced itself at %s; its address in Bambuddy is %s",
            printer_id,
            found.serial,
            found.ip_address,
            watched.ip_address,
        )
        spawn_background_task(
            self._handle_sighting(printer_id, found.serial.strip().upper(), found.ip_address),
            name=f"printer-address-seen-{printer_id}",
        )

    async def _handle_sighting(self, printer_id: int, serial: str, ip_address: str) -> None:
        if await self._auto_update_enabled() and await self._update_address(printer_id, serial, ip_address):
            return
        await ws_manager.send_printer_address_seen(printer_id, ip_address, updated=False)

    async def _auto_update_enabled(self) -> bool:
        from backend.app.api.routes.settings import get_setting, setting_is_true

        async with async_session() as db:
            return setting_is_true(await get_setting(db, AUTO_UPDATE_SETTING))

    async def _update_address(self, printer_id: int, serial: str, ip_address: str) -> bool:
        """Change the printer's address to ``ip_address`` as an edit by hand would. False when not done."""
        if printer_id in self._updating:
            return True
        self._updating.add(printer_id)
        try:
            # The access code goes to the new address once the printer is
            # reconnected there, so first make sure the printer really is there.
            certificate_serial = await read_certificate_serial(ip_address)
            if certificate_serial is None or certificate_serial.upper() != serial:
                logger.warning(
                    "Not moving printer %s to %s: the certificate there names %s, not %s",
                    printer_id,
                    ip_address,
                    certificate_serial or "no serial",
                    serial,
                )
                return False

            from backend.app.api.routes.printers import update_printer
            from backend.app.schemas.printer import PrinterUpdate

            async with async_session() as db:
                await update_printer(printer_id, PrinterUpdate(ip_address=ip_address), user=None, db=db)
            logger.info("Moved printer %s (%s) to %s automatically", printer_id, serial, ip_address)
            await ws_manager.send_printer_address_seen(printer_id, ip_address, updated=True)
            return True
        except Exception:
            logger.exception("Could not move printer %s to %s", printer_id, ip_address)
            return False
        finally:
            self._updating.discard(printer_id)


printer_address_watch = PrinterAddressWatch()
