"""Portable IPP transport, stock selection, and delivery guarantees."""

import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from backend.app.services.label_printers import ipp
from backend.app.services.label_printers.base import (
    LabelPrinterConfig,
    PrinterDidNotFinish,
    PrinterReportedError,
    PrinterUnreachable,
)

CONFIG = LabelPrinterConfig(
    "ipp", "printer.local", 631, ipp_uri="ipp://printer.local/printers/labels", ipp_size="50x30"
)
MEDIA = b"custom_50x30mm_50x30mm"
ATTRS = {"document-format-supported": [b"application/pdf"], "media-supported": [MEDIA]}


@pytest.mark.parametrize(
    "uri",
    [
        "http://printer/q",
        "ipps://printer/q",
        "ipp://user:pass@printer/q",
        "ipp://printer:0/q",
        "ipp://printer:99999/q",
        "ipp://printer/q?addr=test",
        "ipp://169.254.169.254/q",
        "ipp://metadata.google.internal/q",
        "ipp://printer/../admin",
        "ipp://printer/q\nAuthorization:test",
    ],
)
def test_bad_uri(uri):
    with pytest.raises(ValueError):
        ipp.parse_uri(uri)


def test_lan_only():
    assert ipp.parse_uri(CONFIG.ipp_uri) == ("printer.local", 631)
    assert ipp.parse_uri("ipp://[::1]:8631/printers/labels") == ("::1", 8631)
    for address in ("8.8.8.8", "169.254.169.254", "fd00:ec2::254"):
        with (
            patch.object(ipp.socket, "getaddrinfo", return_value=[((address, 631),)]),
            pytest.raises((PrinterUnreachable, ValueError)),
        ):
            ipp._lan_address("printer.local", 631)


@pytest.mark.parametrize("size", ["50", "1x10", "50x301", "50x-20", "50xnan", "50x30.123"])
def test_bad_stock(size):
    with pytest.raises(ValueError):
        ipp.parse_size(size)


def test_discovery_normalises_pwg_sizes_and_preserves_keywords():
    media = [MEDIA, b"custom_min_20x20mm", b"iso_a4_210x297mm", b"na_index_4x6in", b"oe_other_50.0x30mm"]
    with patch.object(ipp, "_request", return_value=ATTRS | {"media-supported": media}):
        assert ipp.discover(CONFIG) == {"50x30": MEDIA, "101.6x152.4": b"na_index_4x6in"}


@pytest.mark.parametrize(
    "override",
    [
        {"printer-is-accepting-jobs": [b"\x00"]},
        {"printer-state": [struct.pack(">I", 5)]},
        {"media-supported": [b"custom_40x30mm_40x30mm"]},
        {"document-format-supported": [b"image/jpeg"]},
    ],
)
def test_preflight_refuses_before_submitting(override):
    driver = ipp.IppDriver()
    with patch.object(ipp, "_request", return_value=ATTRS | override) as request, pytest.raises(PrinterReportedError):
        driver.deliver(driver.test_job(CONFIG), CONFIG)
    assert request.call_count == 1


@pytest.mark.parametrize("result", [TimeoutError(), ConnectionResetError(), {}, {"job-id": [b"x"]}])
def test_uncertain_print_is_never_retried(result):
    driver = ipp.IppDriver()
    with patch.object(ipp, "_request", side_effect=[ATTRS, result]) as request, pytest.raises(PrinterDidNotFinish):
        driver.deliver(driver.test_job(CONFIG), CONFIG)
    assert [call.args[1] for call in request.call_args_list] == [11, 2]


def test_aborted_job():
    driver = ipp.IppDriver()
    aborted = {"job-id": [struct.pack(">I", 42)], "job-state": [struct.pack(">I", 8)]}
    with (
        patch.object(ipp, "_request", side_effect=[ATTRS, aborted]),
        pytest.raises(PrinterReportedError, match="aborted"),
    ):
        driver.deliver(driver.test_job(CONFIG), CONFIG)


def test_abandon_during_preflight():
    stop = threading.Event()
    driver = ipp.IppDriver()
    with (
        patch.object(ipp, "discover", side_effect=lambda _: stop.set() or {"50x30": MEDIA}),
        patch.object(ipp, "_request") as send,
        pytest.raises(PrinterDidNotFinish),
    ):
        driver.deliver(driver.test_job(CONFIG), CONFIG, stop)
    send.assert_not_called()


def test_http_ipp_print_and_confirm():
    """Independent wire fixtures. Job-URI is untrusted, follow the ID on the original connection target."""
    received = []
    replies = {
        11: b"\x04\x49\x00\x19document-format-supported\x00\x09image/png\x49\x00\x00\x00\x0fapplication/pdf"
        + b"\x44\x00\x0fmedia-supported"
        + struct.pack(">H", len(MEDIA))
        + MEDIA,
        2: b"\x02\x21\x00\x06job-id\x00\x04\x00\x00\x00\x2a\x45\x00\x07job-uri\x00\x0cipp://evil/q",
        9: b"\x02\x23\x00\x09job-state\x00\x04\x00\x00\x00\x09",
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            op = int.from_bytes(data[2:4], "big")
            received.append((op, self.path, data))
            self.send_response(200)
            self.send_header("Content-Type", "application/ipp")
            self.end_headers()
            self.wfile.write(b"\x01\x01\x00\x00" + data[4:8] + replies[op] + b"\x03")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            port = server.server_port
            config = LabelPrinterConfig("ipp", "127.0.0.1", port, ipp_uri=f"ipp://127.0.0.1:{port}/q", ipp_size="50x30")
            driver = ipp.IppDriver()
            progress = []
            driver.deliver(driver.test_job(config), config, on_progress=progress.append)
        finally:
            server.shutdown()
            worker.join()
    assert progress == [1]
    assert [(op, path) for op, path, _ in received] == [(11, "/q"), (2, "/q"), (9, "/q")]
    assert MEDIA + b"\x03%PDF" in received[1][2]
    assert b"job-id\x00\x04\x00\x00\x00\x2a" in received[2][2]


@pytest.mark.parametrize(
    "data",
    [
        b"",
        struct.pack(">BBHI", 1, 1, 0, 3) + b"\x03",
        struct.pack(">BBHI", 1, 1, 0, 2) + b"\x02\x21\x00",
        struct.pack(">BBHI", 1, 1, 1, 2) + b"\x03",
    ],
)
def test_bad_submit_reply(data):
    with pytest.raises(ValueError):
        ipp._decode(data, 2)


def test_lost_status_after_acceptance():
    driver = ipp.IppDriver()
    accepted = {"job-id": [struct.pack(">I", 42)], "job-state": [struct.pack(">I", 3)]}
    with (
        patch.object(ipp, "_request", side_effect=[ATTRS, accepted, PrinterReportedError(["job gone"])]) as send,
        pytest.raises(PrinterDidNotFinish),
    ):
        driver.deliver(driver.test_job(CONFIG), CONFIG)
    assert [call.args[1] for call in send.call_args_list] == [11, 2, 9]
