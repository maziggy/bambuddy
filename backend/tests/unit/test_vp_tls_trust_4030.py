"""#4030: whether the slicer trusts a virtual printer's certificate.

The handshake runs in ``tls_trust.tls_handler`` (not ``start_server(ssl=...)``,
which drops a refused handshake silently), so a slicer refusing the
certificate is logged and remembered, and the setup diagnostic can say so.
Real handshakes against the production certificates, a client with the wrong
CA standing in for a slicer without the Bambuddy CA.
"""

import asyncio
import contextlib
import logging
import socket
import ssl
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.services.virtual_printer import tls_trust
from backend.app.services.virtual_printer.bind_server import BindServer
from backend.app.services.virtual_printer.certificate import CertificateService
from backend.app.services.virtual_printer.diagnostic import slicer_trust_check
from backend.app.services.virtual_printer.mqtt_server import SimpleMQTTServer
from backend.app.services.virtual_printer.tcp_proxy import TLSProxy

SERIAL = "01P00A391800001"


@pytest.fixture(autouse=True)
def _fresh_tracker():
    tls_trust.reset()
    yield
    tls_trust.reset()


def _certs(directory: Path) -> CertificateService:
    service = CertificateService(cert_dir=directory, serial=SERIAL)
    service.generate_certificates()
    return service


def _server_context(service: CertificateService) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(service.cert_path), str(service.key_path))
    return context


def _client_context(ca_path: Path) -> ssl.SSLContext:
    # Verifies the chain like a slicer; the test certificate names the host's
    # LAN address, not 127.0.0.1, so the name itself is not checked.
    context = ssl.create_default_context(cafile=str(ca_path))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    return context


def _refusing_client(port: int, ca_path: Path) -> None:
    """A slicer without this CA. A blocking socket, as slicers use: OpenSSL
    sends its unknown-CA alert on the socket before the connection closes (an
    asyncio client closes without flushing it)."""
    with socket.create_connection(("127.0.0.1", port)) as raw, pytest.raises(ssl.SSLCertVerificationError):
        _client_context(ca_path).wrap_socket(raw)


async def _serve(context: ssl.SSLContext, handled: list[bytes]):
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # The wrapped handler talks TLS on the same reader and writer.
        handled.append(await reader.readexactly(4))
        writer.write(b"pong")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(tls_trust.tls_handler(context, handler, "127.0.0.1", "test"), "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_a_slicer_with_the_bambuddy_ca_is_recorded_and_served(tmp_path):
    service = _certs(tmp_path / "vp")
    handled: list[bytes] = []
    server, port = await _serve(_server_context(service), handled)
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=_client_context(service.ca_cert_path))
        writer.write(b"ping")
        assert await reader.readexactly(4) == b"pong"
        writer.close()

    assert handled == [b"ping"]
    completed = tls_trust.last_completed("127.0.0.1")
    assert completed is not None and completed.client_ip == "127.0.0.1"
    assert tls_trust.last_refused("127.0.0.1") is None


@pytest.mark.asyncio
async def test_a_slicer_without_the_bambuddy_ca_is_recorded_and_logged(tmp_path, caplog):
    service = _certs(tmp_path / "vp")
    other = _certs(tmp_path / "other")  # another Bambuddy's CA
    handled: list[bytes] = []
    server, port = await _serve(_server_context(service), handled)
    async with server:
        with caplog.at_level(logging.WARNING, logger=tls_trust.logger.name):
            await asyncio.to_thread(_refusing_client, port, other.ca_cert_path)
            await _wait_for(lambda: tls_trust.last_refused("127.0.0.1") is not None)

    refused = tls_trust.last_refused("127.0.0.1")
    assert refused is not None
    assert refused.client_ip == "127.0.0.1"
    assert refused.reason == "TLSV1_ALERT_UNKNOWN_CA"
    assert tls_trust.last_completed("127.0.0.1") is None
    assert handled == []
    assert any("refused this virtual printer's certificate" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_port_probe_is_neither_trust_nor_refusal(tmp_path, caplog):
    # The setup diagnostic's own port check opens and closes a plain socket.
    service = _certs(tmp_path / "vp")
    server, port = await _serve(_server_context(service), [])
    async with server:
        with caplog.at_level(logging.WARNING, logger=tls_trust.logger.name):
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
            await asyncio.sleep(0.2)

    assert tls_trust.last_refused("127.0.0.1") is None
    assert tls_trust.last_completed("127.0.0.1") is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_plain_data_on_the_tls_port_is_not_a_refusal(tmp_path, caplog):
    # A failed handshake that is not the client refusing the certificate
    # (here an HTTP request on the TLS port) says nothing about trust.
    service = _certs(tmp_path / "vp")
    server, port = await _serve(_server_context(service), [])
    async with server:
        with caplog.at_level(logging.WARNING, logger=tls_trust.logger.name):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            await writer.drain()
            await reader.read()
            writer.close()

    assert tls_trust.last_refused("127.0.0.1") is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def _at(seconds_ago: float) -> float:
    return time.time() - seconds_ago


def test_the_check_fails_on_a_refusal_newer_than_the_last_trusted_handshake():
    tls_trust._completed["10.0.0.5"] = tls_trust.TlsEvent(_at(60), "10.0.0.9")
    tls_trust._refused["10.0.0.5"] = tls_trust.TlsEvent(_at(10), "10.0.0.7", "TLSV1_ALERT_UNKNOWN_CA")
    check = slicer_trust_check("10.0.0.5")
    assert check.status == "fail"
    assert check.params["client"] == "10.0.0.7"
    assert check.params["at"].endswith("+00:00")


def test_the_check_passes_once_a_slicer_connected_after_the_refusal():
    # The CA was imported after the slicer had refused it.
    tls_trust._refused["10.0.0.5"] = tls_trust.TlsEvent(_at(60), "10.0.0.7", "TLSV1_ALERT_UNKNOWN_CA")
    tls_trust._completed["10.0.0.5"] = tls_trust.TlsEvent(_at(10), "10.0.0.7")
    check = slicer_trust_check("10.0.0.5")
    assert check.status == "pass"
    assert check.params["client"] == "10.0.0.7"


def test_the_check_says_nothing_before_any_slicer_connected():
    # Another virtual printer's handshakes are not this one's.
    tls_trust._refused["10.0.0.6"] = tls_trust.TlsEvent(_at(10), "10.0.0.7", "TLSV1_ALERT_UNKNOWN_CA")
    assert slicer_trust_check("10.0.0.5").status == "skip"
    assert slicer_trust_check(None).status == "skip"


# The slicer-facing TLS listeners hand the handshake to tls_handler: a server
# started with ssl= would drop a refusal silently again.


def _started_with_tls_handler(start_server: AsyncMock) -> None:
    assert start_server.await_count >= 1
    tls_calls = [c for c in start_server.await_args_list if c.args[0].__qualname__.startswith("tls_handler")]
    assert tls_calls, "no listener uses tls_handler"
    for call in start_server.await_args_list:
        assert call.kwargs.get("ssl") is None


@pytest.mark.asyncio
async def test_the_mqtt_server_runs_its_handshake_in_tls_handler(tmp_path):
    service = _certs(tmp_path)
    server = SimpleMQTTServer(
        serial=SERIAL, access_code="12345678", cert_path=service.cert_path, key_path=service.key_path
    )
    fake = AsyncMock()
    fake.return_value.__aenter__.return_value = fake.return_value
    fake.return_value.serve_forever = AsyncMock(side_effect=asyncio.CancelledError)
    with patch("asyncio.start_server", fake), contextlib.suppress(asyncio.CancelledError):
        await server.start()
    _started_with_tls_handler(fake)


@pytest.mark.asyncio
async def test_the_bind_server_runs_its_tls_handshake_in_tls_handler(tmp_path):
    service = _certs(tmp_path)
    server = BindServer(
        serial=SERIAL,
        model="C12",
        name="vp",
        version="01.07.00.00",
        bind_address="127.0.0.1",
        cert_path=service.cert_path,
        key_path=service.key_path,
    )
    fake = AsyncMock()
    fake.return_value.serve_forever = AsyncMock(side_effect=asyncio.CancelledError)
    with patch("asyncio.start_server", fake):
        await server.start()
    _started_with_tls_handler(fake)
    # Only the TLS port (3002); the plain port 3000 keeps its own handler.
    ports = {c.args[2]: c.args[0] for c in fake.await_args_list}
    assert ports[3002].__qualname__.startswith("tls_handler")
    assert not ports[3000].__qualname__.startswith("tls_handler")


@pytest.mark.asyncio
async def test_the_tls_proxy_runs_its_handshake_in_tls_handler(tmp_path):
    service = _certs(tmp_path)
    proxy = TLSProxy(
        name="MQTT",
        listen_port=8883,
        target_host="192.0.2.10",
        target_port=8883,
        server_cert_path=str(service.cert_path),
        server_key_path=str(service.key_path),
        bind_address="127.0.0.1",
    )
    fake = AsyncMock()
    fake.return_value.__aenter__.return_value = fake.return_value
    fake.return_value.serve_forever = AsyncMock(side_effect=asyncio.CancelledError)
    with patch("asyncio.start_server", fake):
        await proxy.start()
    _started_with_tls_handler(fake)
