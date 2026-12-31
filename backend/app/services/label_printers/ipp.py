"""PDF-capable, unauthenticated LAN IPP queues (RFC 8010/8011)."""

from __future__ import annotations

import http.client
import io
import ipaddress
import re
import socket
import struct
import threading
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas

from .base import (
    LabelPrinterConfig,
    PreparedJob,
    PrinterDidNotFinish,
    PrinterReportedError,
    PrinterUnreachable,
    parse_printer_address,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_PRINT_JOB = 0x02
_GET_JOB = 0x09
_GET_PRINTER = 0x0B
_MAX_RESPONSE = 256 * 1024
_MEDIA = re.compile(r"(?:^|_)([0-9]{1,3}(?:\.[0-9]{1,4})?)x([0-9]{1,3}(?:\.[0-9]{1,4})?)(mm|in)$")


def parse_size(size: str) -> tuple[float, float]:
    """Dimensions are in feed order, with IPP's hundredths of a millimetre precision."""
    if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?x[0-9]{1,3}(?:\.[0-9]{1,2})?", size):
        width, height = map(float, size.split("x"))
        if 20 <= width <= 150 and 15 <= height <= 300:
            return width, height
    raise ValueError("IPP label size must be width x height in mm (20–150 by 15–300), e.g. 50x30")


def parse_uri(uri: str) -> tuple[str, int]:
    if len(uri) > 1024 or not re.fullmatch(r"ipp://[a-zA-Z0-9.\[\]:_-]+/[a-zA-Z0-9._/-]*", uri):
        raise ValueError("Enter an IPP queue URI such as ipp://printer.local:631/printers/labels")
    parts = urlsplit(uri)
    host, _ = parse_printer_address(parts.netloc)
    if host != parts.hostname or parts.netloc.endswith(":") or ".." in parts.path.split("/"):
        raise ValueError("Invalid IPP printer address")
    return host, parts.port or 631


def _lan_address(host: str, port: int) -> str:
    # Pin the connection to the checked address, including for DNS names.
    for *_, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or any(ip in net for net in _LAN):
            parse_printer_address(str(ip))  # Also guard metadata endpoints reached through DNS.
            return str(ip)
    raise PrinterUnreachable("IPP requires a local network address")


_LAN = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))


def _attr(tag: int, name: str, value: str | bytes) -> bytes:
    raw = value.encode() if isinstance(value, str) else value
    return struct.pack(">BH", tag, len(name)) + name.encode() + struct.pack(">H", len(raw)) + raw


def _decode(data: bytes, request_id: int) -> dict[str, list[bytes]]:
    """Read only flat printer/job attributes. Ignore unsupported and operation groups."""
    stream = io.BytesIO(data)

    def take(count: int) -> bytes:
        value = stream.read(count)
        if len(value) != count:
            raise ValueError("Truncated IPP reply")
        return value

    def field() -> bytes:
        return take(int.from_bytes(take(2), "big"))

    major, _, status, echoed = struct.unpack(">BBHI", take(8))
    if major not in (1, 2) or echoed != request_id:
        raise ValueError("Invalid IPP reply")
    if status >= 0x400:
        raise PrinterReportedError([f"IPP request rejected (0x{status:04x})"])
    if status > 0xFF or (request_id == _PRINT_JOB and status != 0):
        raise ValueError("Unexpected IPP status")
    result: dict[str, list[bytes]] = {}
    group = 0
    name = ""
    while True:
        tag = take(1)[0]
        if tag == 3:
            return result
        if tag <= 0x0F:
            group, name = tag, ""
            continue
        name = field().decode("ascii") or name
        value = field()
        if group in (2, 4) and name:
            result.setdefault(name, []).append(value)


def _request(config: LabelPrinterConfig, operation: int, attrs: bytes, document: bytes = b"") -> dict[str, list[bytes]]:
    uri = urlsplit(config.ipp_uri)
    # One request per connection. Never follow a redirect or a server-supplied job URI.
    body = (
        struct.pack(">BBHI", 1, 1, operation, operation)
        + b"\x01"
        + _attr(0x47, "attributes-charset", "utf-8")
        + _attr(0x48, "attributes-natural-language", "en")
        + _attr(0x45, "printer-uri", config.ipp_uri)
        + _attr(0x42, "requesting-user-name", "Bambuddy")
        + attrs
        + b"\x03"
        + document
    )
    conn = http.client.HTTPConnection(_lan_address(config.host, config.port), config.port, timeout=5)
    try:
        conn.request("POST", uri.path, body, {"Host": uri.netloc, "Content-Type": "application/ipp"})
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "application/ipp":
            raise ValueError("Expected IPP over HTTP")
        data = response.read(_MAX_RESPONSE + 1)
        if len(data) > _MAX_RESPONSE:
            raise ValueError("Oversized IPP reply")
        return _decode(data, operation)
    finally:
        conn.close()


_COMMUNICATION_ERRORS = (OSError, http.client.HTTPException, ValueError)


def discover(config: LabelPrinterConfig) -> dict[str, bytes]:
    """Map label dimensions to the queue's exact PWG media keywords."""
    names = ("document-format-supported", "media-supported", "printer-is-accepting-jobs", "printer-state")
    attrs = b"".join(_attr(0x44, "" if i else "requested-attributes", name) for i, name in enumerate(names))
    try:
        reply = _request(config, _GET_PRINTER, attrs)
    except _COMMUNICATION_ERRORS as exc:
        raise PrinterUnreachable() from exc
    if b"application/pdf" not in reply.get("document-format-supported", []):
        raise PrinterReportedError(["IPP queue does not advertise PDF support"])
    if reply.get("printer-is-accepting-jobs") == [b"\x00"] or reply.get("printer-state") == [struct.pack(">I", 5)]:
        raise PrinterReportedError(["IPP queue is stopped or not accepting jobs"])
    sizes = {}
    for media in reply.get("media-supported", []):
        match = _MEDIA.search(media.decode("ascii", "replace"))
        if not match or len(media) > 255 or media.startswith((b"custom_min_", b"custom_max_")):
            continue
        factor = 25.4 if match[3] == "in" else 1
        size = "x".join(f"{round(float(value) * factor, 2):g}" for value in match.group(1, 2))
        try:
            parse_size(size)
        except ValueError:
            continue
        sizes.setdefault(size, media)
    if not sizes:
        raise PrinterReportedError(["IPP queue advertises no supported label sizes"])
    return sizes


def _integer(reply: dict[str, list[bytes]], name: str) -> int:
    values = reply.get(name, [])
    if len(values) != 1 or len(values[0]) != 4:
        raise ValueError("Missing or invalid IPP integer")
    return int.from_bytes(values[0], "big", signed=True)


class IppDriver:
    def test_job(self, config: LabelPrinterConfig) -> PreparedJob:
        width, height = (side * mm for side in parse_size(config.ipp_size))
        buf = io.BytesIO()
        pdf = Canvas(buf, pagesize=(width, height))
        pdf.setFont("Helvetica-Bold", min(width / 7, height / 5))
        pdf.drawCentredString(width / 2, height / 2, "Bambuddy")
        pdf.setFont("Helvetica", min(width / 11, height / 7))
        pdf.drawCentredString(width / 2, height / 4, f"{config.ipp_size} mm")
        pdf.showPage()
        pdf.save()
        return PreparedJob(buf.getvalue(), 1, 0)

    def timeout_s(self, job: PreparedJob) -> float:
        return 30 + 5 * job.pages

    def max_timeout_s(self, job: PreparedJob) -> float:
        return self.timeout_s(job) + 5

    def deliver(
        self,
        job: PreparedJob,
        config: LabelPrinterConfig,
        abandon: threading.Event | None = None,
        on_progress: Callable[[int], None] | None = None,
        lock_timeout: float | None = None,
    ) -> None:
        # The IPP spooler owns serialisation. Only it can confirm job completion.
        stop = abandon or threading.Event()
        deadline = time.monotonic() + self.timeout_s(job)
        media = discover(config).get(config.ipp_size)
        if media is None:
            raise PrinterReportedError(["Selected label size is unavailable on the IPP queue"])
        attrs = (
            _attr(0x49, "document-format", "application/pdf")
            + _attr(0x22, "ipp-attribute-fidelity", b"\x01")
            + b"\x02"
            + _attr(0x21, "copies", struct.pack(">I", 1))
            + _attr(0x44, "media", media)
        )
        if stop.is_set() or time.monotonic() >= deadline:
            raise PrinterDidNotFinish()
        try:
            reply = _request(config, _PRINT_JOB, attrs, job.data)
            job_id = _integer(reply, "job-id")
            if job_id <= 0:
                raise ValueError("Invalid IPP job id")
            query = (
                _attr(0x21, "job-id", struct.pack(">I", job_id))
                + _attr(0x44, "requested-attributes", "job-state")
                + _attr(0x44, "", "job-state-reasons")
            )
            while not stop.is_set() and time.monotonic() < deadline:
                if "job-state" in reply:
                    state = _integer(reply, "job-state")
                    if state == 9:
                        if b"job-completed-with-errors" in reply.get("job-state-reasons", []):
                            raise PrinterDidNotFinish()
                        if on_progress:
                            on_progress(job.pages)
                        return
                    if state in (7, 8):
                        raise PrinterReportedError(
                            ["IPP job canceled or aborted. Check for partial output before reprinting"]
                        )
                    if state not in (3, 4, 5, 6):
                        raise ValueError("Invalid IPP job state")
                if stop.wait(0.5) or time.monotonic() >= deadline:
                    break
                try:
                    reply = _request(config, _GET_JOB, query)
                except PrinterReportedError as exc:
                    raise PrinterDidNotFinish() from exc
        except (*_COMMUNICATION_ERRORS, PrinterUnreachable) as exc:
            # Even a disconnect before the Print-Job reply may mean paper moved.
            raise PrinterDidNotFinish() from exc
        raise PrinterDidNotFinish()
