"""An offline printer heard announcing itself at another address (#3598).

Printers that get their address from DHCP can come back at another one. While
a printer is offline, Bambuddy listens for its SSDP announcements and, when its
serial is heard from a new address, asks whether to use it -- or, with the
opt-in setting, moves it there once the printer's certificate confirms it.
"""

import asyncio
import datetime as dt
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from backend.app.services import discovery, printer_address_watch as watch_module
from backend.app.services.discovery import DiscoveredPrinter, SsdpAnnouncementListener, parse_bambu_ssdp
from backend.app.services.printer_address_watch import PrinterAddressWatch, _Watched

SERIAL = "01P00A123456789"

NOTIFY = (
    "NOTIFY * HTTP/1.1\r\n"
    "HOST: 239.255.255.250:1990\r\n"
    "Server: UPnP/1.0\r\n"
    "Location: 192.168.1.57\r\n"
    "NT: urn:bambulab-com:device:3dprinter:1\r\n"
    f"USN: {SERIAL}\r\n"
    "Cache-Control: max-age=1800\r\n"
    "DevModel.bambu.com: C12\r\n"
    "DevName.bambu.com: Pebbles\r\n"
    "DevConnect.bambu.com: lan\r\n"
    "\r\n"
)


# -- parsing an announcement -------------------------------------------------


def test_an_announcement_names_the_printer_its_model_and_address():
    printer = parse_bambu_ssdp(NOTIFY, "192.168.1.57")

    assert printer is not None
    assert (printer.serial, printer.name, printer.model, printer.ip_address) == (
        SERIAL,
        "Pebbles",
        "C12",
        "192.168.1.57",
    )


def test_bambuddys_own_virtual_printers_are_not_printers_heard():
    assert parse_bambu_ssdp(NOTIFY.replace(SERIAL, "00M09A391800001"), "192.168.1.9") is None


def test_other_devices_announcements_are_ignored():
    assert parse_bambu_ssdp("NOTIFY * HTTP/1.1\r\nNT: upnp:rootdevice\r\nUSN: uuid:tv\r\n\r\n", "192.168.1.3") is None


def test_the_discovery_scan_reads_announcements_the_same_way():
    service = discovery.PrinterDiscoveryService()

    service._handle_response(NOTIFY, "192.168.1.57")

    assert [(p.serial, p.name, p.ip_address) for p in service.discovered_printers] == [
        (SERIAL, "Pebbles", "192.168.1.57")
    ]


# -- the listener ------------------------------------------------------------


def _loopback_socket() -> socket.socket:
    # A stand-in for the SSDP port: the same kind of socket, on a free port.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setblocking(False)
    sock.bind(("127.0.0.1", 0))
    return sock


async def test_the_listener_hears_announcements_and_sends_nothing():
    sock = _loopback_socket()
    port = sock.getsockname()[1]
    heard: list[DiscoveredPrinter] = []
    listener = SsdpAnnouncementListener()

    with patch.object(discovery, "open_ssdp_socket", return_value=sock):
        assert await listener.start(heard.append)
    try:
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender.sendto(NOTIFY.encode(), ("127.0.0.1", port))
        sender.close()
        for _ in range(50):
            if heard:
                break
            await asyncio.sleep(0.02)
    finally:
        listener.stop()

    assert [(p.serial, p.ip_address) for p in heard] == [(SERIAL, "127.0.0.1")]
    assert not listener.is_running
    await asyncio.sleep(0)  # The transport closes its socket on the next loop pass
    assert sock.fileno() == -1  # Closed with the listener


async def test_the_listener_reports_a_port_it_cannot_have():
    listener = SsdpAnnouncementListener()

    with patch.object(discovery, "open_ssdp_socket", side_effect=OSError(98, "Address already in use")):
        assert not await listener.start(lambda printer: None)

    assert not listener.is_running


# -- which printers are listened for -----------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


def _session_with(rows):
    db = MagicMock()
    db.execute = AsyncMock(return_value=_FakeResult(rows))
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=db)
    session.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=session)


@pytest.fixture
def watch():
    w = PrinterAddressWatch()
    w._started = True
    w._listener = MagicMock()
    w._listener.start = AsyncMock(return_value=True)
    yield w
    w._started = False


async def _refresh(watch, rows, connected=()):
    manager = SimpleNamespace(is_connected=lambda printer_id: printer_id in connected)
    with (
        patch.object(watch_module, "async_session", _session_with(rows)),
        patch.object(watch_module, "printer_manager", manager),
        patch.object(watch_module, "_own_addresses", lambda: {"192.168.1.10"}),
    ):
        await watch.refresh()


async def test_it_listens_while_a_printer_with_an_ip_address_is_offline(watch):
    await _refresh(watch, [(1, SERIAL, "192.168.1.50")])

    watch._listener.start.assert_awaited_once()
    assert watch._watched == {SERIAL: _Watched(1, "192.168.1.50")}


async def test_it_does_not_listen_for_connected_printers_or_ones_set_up_by_hostname(watch):
    await _refresh(
        watch,
        [(1, SERIAL, "192.168.1.50"), (2, "01P00A000000002", "pebbles.lan")],
        connected={1},
    )

    watch._listener.start.assert_not_awaited()
    watch._listener.stop.assert_called_once()
    assert watch._watched == {}


async def test_only_active_printers_are_read(watch):
    # A printer in maintenance mode is offline on purpose.
    session = _session_with([])
    with (
        patch.object(watch_module, "async_session", session),
        patch.object(watch_module, "printer_manager", SimpleNamespace(is_connected=lambda printer_id: False)),
    ):
        await watch.refresh()

    query = session.return_value.__aenter__.return_value.execute.await_args.args[0]
    assert "printers.is_active IS true" in str(query.compile(compile_kwargs={"literal_binds": True}))


async def test_it_stops_listening_once_every_printer_is_back(watch):
    await _refresh(watch, [(1, SERIAL, "192.168.1.50")])
    watch._sightings[1] = watch_module.AddressSighting("192.168.1.57", dt.datetime.now(dt.timezone.utc))

    await _refresh(watch, [(1, SERIAL, "192.168.1.50")], connected={1})

    watch._listener.stop.assert_called_once()
    assert watch.get_sighting(1) is None


# -- a printer heard at another address --------------------------------------


def _heard(ip_address, serial=SERIAL):
    return DiscoveredPrinter(serial=serial, name="Pebbles", ip_address=ip_address)


@pytest.fixture
def ws():
    with patch.object(watch_module.ws_manager, "send_printer_address_seen", AsyncMock()) as send:
        yield send


@pytest.fixture
def auto_update():
    enabled = AsyncMock(return_value=False)
    with patch.object(PrinterAddressWatch, "_auto_update_enabled", enabled):
        yield enabled


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_printer_heard_at_a_new_address_is_offered_to_the_user(watch, ws, auto_update):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}

    watch._on_announcement(_heard("192.168.1.57"))
    await _settle()

    assert watch.get_sighting(1).ip_address == "192.168.1.57"
    ws.assert_awaited_once_with(1, "192.168.1.57", updated=False)


async def test_a_printer_heard_at_its_own_address_is_not_a_sighting(watch, ws, auto_update):
    # Offline for another reason, such as a changed access code.
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}

    watch._on_announcement(_heard("192.168.1.50"))
    await _settle()

    assert watch.get_sighting(1) is None
    ws.assert_not_awaited()


async def test_printers_that_are_not_offline_are_not_sightings(watch, ws, auto_update):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}

    watch._on_announcement(_heard("192.168.1.60", serial="01P00A999999999"))
    await _settle()

    assert watch._sightings == {}
    ws.assert_not_awaited()


async def test_its_own_virtual_printer_speaking_for_it_is_not_a_sighting(watch, ws, auto_update):
    # A proxy-mode virtual printer announces the real printer's serial from
    # Bambuddy's own host.
    await _refresh(watch, [(1, SERIAL, "192.168.1.50")])

    watch._on_announcement(_heard("192.168.1.10"))
    await _settle()

    assert watch.get_sighting(1) is None
    ws.assert_not_awaited()


async def test_repeated_announcements_are_one_sighting(watch, ws, auto_update):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}

    for _ in range(3):
        watch._on_announcement(_heard("192.168.1.57"))
    await _settle()

    ws.assert_awaited_once()


async def test_an_address_the_user_kept_is_not_offered_again(watch, ws, auto_update):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}
    watch._on_announcement(_heard("192.168.1.57"))
    await _settle()

    watch.dismiss(1)
    watch._on_announcement(_heard("192.168.1.57"))
    await _settle()

    assert watch.get_sighting(1) is None
    assert ws.await_count == 1


async def test_another_new_address_is_offered_after_one_was_kept(watch, ws, auto_update):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}
    watch._on_announcement(_heard("192.168.1.57"))
    await _settle()
    watch.dismiss(1)

    watch._on_announcement(_heard("192.168.1.58"))
    await _settle()

    assert watch.get_sighting(1).ip_address == "192.168.1.58"


async def test_a_printer_that_reconnects_is_no_longer_offered_a_new_address(watch, ws, auto_update):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}
    watch._on_announcement(_heard("192.168.1.57"))
    await _settle()
    watch._dismissed[1] = "192.168.1.58"

    with patch.object(watch, "schedule_refresh") as refresh:
        watch.on_connection_change(1, True)

    assert watch.get_sighting(1) is None
    assert 1 not in watch._dismissed
    refresh.assert_called_once()


async def test_editing_the_address_answers_the_offer(watch, ws, auto_update):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}
    watch._on_announcement(_heard("192.168.1.57"))
    await _settle()

    with patch.object(watch, "schedule_refresh"):
        watch.on_address_changed(1)

    assert watch.get_sighting(1) is None


# -- moving it without asking (opt-in) ---------------------------------------


@pytest.fixture
def update_printer():
    with (
        patch("backend.app.api.routes.printers.update_printer", AsyncMock()) as update,
        patch.object(watch_module, "async_session", _session_with([])),
    ):
        yield update


async def test_with_auto_update_the_printer_is_moved_through_the_update_route(watch, ws, auto_update, update_printer):
    auto_update.return_value = True
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}

    with patch.object(watch_module, "read_certificate_serial", AsyncMock(return_value=SERIAL)):
        watch._on_announcement(_heard("192.168.1.57"))
        await asyncio.sleep(0.05)

    update_printer.assert_awaited_once()
    kwargs = update_printer.await_args.kwargs
    assert update_printer.await_args.args[0] == 1
    assert update_printer.await_args.args[1].ip_address == "192.168.1.57"
    assert kwargs["user"] is None
    ws.assert_awaited_once_with(1, "192.168.1.57", updated=True)


async def test_with_auto_update_a_printer_whose_certificate_disagrees_is_only_offered(
    watch, ws, auto_update, update_printer
):
    # Something else answering at that address must not be sent the access code.
    auto_update.return_value = True
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}

    with patch.object(watch_module, "read_certificate_serial", AsyncMock(return_value="01P00A999999999")):
        watch._on_announcement(_heard("192.168.1.57"))
        await asyncio.sleep(0.05)

    update_printer.assert_not_awaited()
    assert watch.get_sighting(1).ip_address == "192.168.1.57"
    ws.assert_awaited_once_with(1, "192.168.1.57", updated=False)


async def test_without_auto_update_nothing_is_changed(watch, ws, auto_update, update_printer):
    watch._watched = {SERIAL: _Watched(1, "192.168.1.50")}

    with patch.object(watch_module, "read_certificate_serial", AsyncMock(return_value=SERIAL)) as cert:
        watch._on_announcement(_heard("192.168.1.57"))
        await asyncio.sleep(0.05)

    cert.assert_not_awaited()
    update_printer.assert_not_awaited()


# -- reading the certificate -------------------------------------------------


def _self_signed(tmp_path, common_name: str) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context


async def test_the_certificate_names_the_printer_without_any_credentials_sent(tmp_path):
    received = bytearray()

    async def handle(reader, writer):
        received.extend(await reader.read(1024))
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=_self_signed(tmp_path, SERIAL))
    port = server.sockets[0].getsockname()[1]
    try:
        with patch.object(watch_module, "MQTT_PORT", port):
            serial = await watch_module.read_certificate_serial("127.0.0.1")
    finally:
        server.close()
        await server.wait_closed()

    assert serial == SERIAL
    assert received == b""


async def test_no_certificate_serial_when_nothing_answers():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]

    with patch.object(watch_module, "MQTT_PORT", free_port):
        assert await watch_module.read_certificate_serial("127.0.0.1") is None
