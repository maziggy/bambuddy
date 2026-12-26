"""Whether slicers trust a virtual printer's certificate (#4030).

A slicer that does not have the Bambuddy CA (or whose clock is wrong) aborts
the TLS handshake with an alert and shows only ``code=-1``. With the handshake
inside ``asyncio.start_server(ssl=...)`` that alert was dropped silently: no
log line, and the connection handler never ran. The virtual printer's TLS
listeners therefore accept plain TCP and run the handshake here, remembering
per bind address the last slicer that refused the certificate and the last one
that completed a handshake. The setup diagnostic reports both.

Memory only: after a restart nothing is known until a slicer connects again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Alerts a client sends when it refuses the server's certificate. OpenSSL
# sends unknown_ca for a CA it does not have; the others cover a certificate
# outside its validity (a wrong clock) or rejected for another reason.
_REFUSED_REASONS = frozenset(
    {
        "TLSV1_ALERT_UNKNOWN_CA",
        "SSLV3_ALERT_BAD_CERTIFICATE",
        "SSLV3_ALERT_CERTIFICATE_UNKNOWN",
        "SSLV3_ALERT_CERTIFICATE_EXPIRED",
    }
)

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@dataclass(frozen=True)
class TlsEvent:
    at: float  # time.time()
    client_ip: str
    reason: str | None = None


_refused: dict[str, TlsEvent] = {}
_completed: dict[str, TlsEvent] = {}


def last_refused(bind_address: str) -> TlsEvent | None:
    return _refused.get(bind_address)


def last_completed(bind_address: str) -> TlsEvent | None:
    return _completed.get(bind_address)


def reset() -> None:
    """Forget everything (tests)."""
    _refused.clear()
    _completed.clear()


def refused_certificate(error: ssl.SSLError) -> bool:
    """Whether a handshake error is the client refusing our certificate."""
    return getattr(error, "reason", None) in _REFUSED_REASONS


def _close(writer: asyncio.StreamWriter) -> None:
    # The connection already failed; closing it can fail too.
    with contextlib.suppress(Exception):
        writer.close()


def tls_handler(
    context: ssl.SSLContext,
    handler: Handler,
    bind_address: str,
    label: str,
) -> Handler:
    """A ``start_server`` handler that runs the TLS handshake, then ``handler``.

    Start the server without ``ssl=``: the handshake happens here, so its
    outcome is seen. A refused certificate is logged and remembered; any other
    failed handshake (a port probe that only opens and closes the socket, a
    client that goes away) is logged at debug level only.
    """

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        client_ip = str(peer[0]) if peer else "unknown"
        try:
            await writer.start_tls(context)
        except ssl.SSLError as e:
            if refused_certificate(e):
                _refused[bind_address] = TlsEvent(time.time(), client_ip, e.reason)
                logger.warning(
                    "%s: the slicer at %s refused this virtual printer's certificate (%s). It does not trust "
                    "the Bambuddy CA, or its computer's clock is wrong; the slicer shows code=-1.",
                    label,
                    client_ip,
                    e.reason,
                )
            else:
                logger.debug("%s: TLS handshake with %s failed: %s", label, client_ip, e)
            _close(writer)
            return
        except (OSError, EOFError, TimeoutError) as e:
            logger.debug("%s: TLS handshake with %s did not complete: %s", label, client_ip, e)
            _close(writer)
            return
        _completed[bind_address] = TlsEvent(time.time(), client_ip)
        await handler(reader, writer)

    return handle
