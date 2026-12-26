"""Acknowledgements for commands published to a Bambu printer over MQTT.

The printer answers most ``print`` commands on the report topic with the same
``command`` and ``sequence_id`` it was sent, plus ``result`` and ``reason``.
A successful ``publish`` only means paho queued the packet; the answer is the
printer's verdict. K-profile writes (#2718), RFID re-reads (#3206) and the
slot weight sent after an ams_filament_setting (#3586) each grew their own
registry for that answer. ``AckTracker`` is that registry made general.

Two ways to take an answer: a coroutine ``wait``s for it (K-profiles, RFID),
or an ``on_answer`` callback runs on the MQTT thread when it arrives (the slot
weight, which nobody awaits).

Threading: ``resolve`` runs on paho's network thread, ``wait`` on the event
loop. The shared state is one dict behind a lock, and ``wait`` polls it every
50 ms rather than hopping threads with ``call_soon_threadsafe`` — the answer
usually lands in 10-150 ms, so polling costs a handful of lookups and needs no
loop reference on the MQTT side (the same trade-off ``await_cali_ack`` made).

An entry is armed *before* the publish: the printer can answer faster than an
async caller gets back to awaiting, and an answer for an unarmed sequence_id
is dropped.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

logger = logging.getLogger(__name__)

# Default time the printer has to answer. Measured answers are 11 ms
# (ams_get_rfid, #3206) to 150 ms (extrusion_cali_set, #2718); the margin is
# for a busy printer mid-print. Kept short because firmware that never answers
# a command makes every caller wait this long (the RFID refresh uses 3 s too).
DEFAULT_ACK_TIMEOUT = 3.0

_POLL_INTERVAL = 0.05


class AckStatus(StrEnum):
    ACCEPTED = "accepted"
    # The printer answered with result "fail".
    REFUSED = "refused"
    # No answer in time. Not a refusal: older firmware does not answer every
    # command, so callers treat it as "sent, unconfirmed".
    TIMEOUT = "timeout"
    # The connection dropped while waiting; the command may or may not have
    # reached the printer.
    DISCONNECTED = "disconnected"


@dataclass(frozen=True)
class AckResult:
    status: AckStatus
    command: str = ""
    sequence_id: str = ""
    reason: str = ""
    payload: dict | None = None

    @property
    def refused(self) -> bool:
        return self.status == AckStatus.REFUSED

    @property
    def confirmed(self) -> bool:
        """True only when the printer itself said the command was accepted."""
        return self.status == AckStatus.ACCEPTED and self.payload is not None


def verdict(payload: dict) -> tuple[AckStatus, str]:
    """Read the printer's verdict out of an answer.

    Only ``result: fail`` (any case — X1Plus sends ``FAIL``) counts as a
    refusal, matching the existing K-profile and RFID handling. A non-zero
    ``err_code`` is appended to the reason so it reaches the user.
    """
    result = str(payload.get("result", "") or "").lower()
    reason = str(payload.get("reason", "") or "")
    err_code = payload.get("err_code")
    if result == "fail":
        if err_code not in (None, 0, "0", ""):
            reason = f"{reason} (err_code {err_code})" if reason else f"err_code {err_code}"
        return AckStatus.REFUSED, reason or "printer reported failure"
    return AckStatus.ACCEPTED, "" if reason.lower() == "success" else reason


@dataclass
class _Pending:
    command: str
    payload: dict | None = None
    # Set by fail_all; the waiter reports it instead of a payload.
    status: AckStatus | None = None
    # Called with the answer instead of storing it, for answers nobody awaits.
    on_answer: Callable[[dict], None] | None = None
    # When an unanswered callback entry is dropped (time.monotonic()).
    expires: float | None = None


class AckTracker:
    """Correlates published commands with the printer's answers by sequence_id."""

    def __init__(self, label: str = "") -> None:
        self._label = label
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}

    # -- registry ---------------------------------------------------------

    def arm(
        self,
        sequence_id: str,
        command: str,
        on_answer: Callable[[dict], None] | None = None,
        expires_in: float | None = None,
    ) -> None:
        """Start listening for the answer to ``command`` sent as ``sequence_id``.

        With ``on_answer`` the answer is handed to it on the MQTT thread instead
        of being kept for ``wait``; such an entry is dropped unanswered once
        ``expires_in`` seconds have passed (checked whenever another is armed).

        ``"0"`` is refused: commands published with a hardcoded ``"0"`` (stop,
        pause, ams_control, ...) share it, so their answers cannot be told apart.
        """
        sequence_id = str(sequence_id)
        if not sequence_id or sequence_id == "0":
            raise ValueError(f"sequence_id {sequence_id!r} cannot be correlated")
        now = time.monotonic()
        with self._lock:
            for seq in [s for s, e in self._pending.items() if e.expires is not None and e.expires <= now]:
                del self._pending[seq]
            self._pending[sequence_id] = _Pending(
                command=command,
                on_answer=on_answer,
                expires=None if expires_in is None else now + expires_in,
            )

    def resolve(self, sequence_id: str, command: str | None, payload: dict) -> bool:
        """Record an answer. Called from the MQTT thread.

        Only an armed sequence_id with the same ``command`` is taken, so a
        slicer's command that happens to reuse our sequence number on the
        shared report topic cannot answer for ours. Returns whether it matched.
        """
        with self._lock:
            entry = self._pending.get(str(sequence_id))
            if entry is None or entry.command != command or entry.payload is not None:
                return False
            if entry.on_answer is None:
                entry.payload = payload
                return True
            del self._pending[str(sequence_id)]
        try:
            entry.on_answer(payload)
        except Exception:
            logger.exception("[%s] Handling the answer to %s seq=%s failed", self._label, command, sequence_id)
        return True

    def discard(self, sequence_id: str) -> None:
        with self._lock:
            self._pending.pop(str(sequence_id), None)

    def is_pending(self, sequence_id: str) -> bool:
        with self._lock:
            return str(sequence_id) in self._pending

    def answer(self, sequence_id: str) -> dict | None:
        """The answer recorded for an armed sequence_id, if any (not consumed)."""
        with self._lock:
            entry = self._pending.get(str(sequence_id))
            return entry.payload if entry else None

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def fail_all(self, status: AckStatus = AckStatus.DISCONNECTED) -> int:
        """End every unanswered wait with ``status`` — on disconnect, so callers
        are not left waiting out the full timeout. Returns how many were ended."""
        ended = 0
        with self._lock:
            for entry in self._pending.values():
                # Callback entries have no waiter; they keep their own expiry.
                if entry.on_answer is None and entry.payload is None and entry.status is None:
                    entry.status = status
                    ended += 1
        return ended

    # -- waiting ----------------------------------------------------------

    async def wait(self, sequence_id: str, timeout: float = DEFAULT_ACK_TIMEOUT) -> AckResult:
        """Wait for the answer to an armed sequence_id; always disarms it."""
        sequence_id = str(sequence_id)
        deadline = time.monotonic() + timeout
        command = ""
        try:
            while True:
                with self._lock:
                    entry = self._pending.get(sequence_id)
                    payload = entry.payload if entry else None
                    ended = entry.status if entry else None
                    command = entry.command if entry else command
                if entry is None:
                    # Disarmed underneath us (discard); nothing will arrive.
                    return AckResult(AckStatus.TIMEOUT, command, sequence_id)
                if payload is not None:
                    status, reason = verdict(payload)
                    return AckResult(status, command, sequence_id, reason, payload)
                if ended is not None:
                    return AckResult(ended, command, sequence_id)
                if time.monotonic() >= deadline:
                    logger.info("[%s] No answer to %s seq=%s within %.1fs", self._label, command, sequence_id, timeout)
                    return AckResult(AckStatus.TIMEOUT, command, sequence_id)
                await asyncio.sleep(_POLL_INTERVAL)
        finally:
            self.discard(sequence_id)
