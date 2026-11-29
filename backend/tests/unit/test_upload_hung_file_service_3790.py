"""A queue upload stops knocking on a printer whose file service hung (#3790).

A P2S's FTPS stopped finishing the TLS handshake. Each dispatch round made all
four upload attempts, each hanging 30 s in the handshake, and after 36 of them
the printer answered every connection with "421 too many connections" for five
days, until it was power-cycled. The handshake timeout armed only the stall
cool-off from #3474, which the queue upload did not look at.

Now a stall ends the round: one attempt, and the scheduler tries again after
its backoff. And a reconnect starts the refusal count again, so the 553 a
restarted printer gives while its storage mounts gets the first, short wait
rather than the hour the count had reached.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import bambu_ftp
from backend.app.services.bambu_ftp import (
    BambuFTPClient,
    FtpFailure,
    FtpFailureKind,
    upload_file_async,
    with_ftp_retry,
)
from backend.app.services.print_scheduler import UPLOAD_FAILURE_BACKOFF_SECONDS, PrintScheduler
from backend.tests.unit.test_scheduler_upload_requeue_3210 import (
    REFUSING_IP,
    STORAGE,
    _remaining,
    _scheduler,
    _upload_refused_by,
    farm,
)

__all__ = ["farm"]  # fixture, used by name

IP = "192.168.50.142"
HUNG = "_ssl.c:1018: The handshake operation timed out"


@pytest.fixture(autouse=True)
def _clean_gates():
    for gate in (bambu_ftp._stalled_until, BambuFTPClient._handshake_blocked_until, BambuFTPClient._mode_cache):
        gate.clear()
    yield
    for gate in (bambu_ftp._stalled_until, BambuFTPClient._handshake_blocked_until, BambuFTPClient._mode_cache):
        gate.clear()


@pytest.fixture()
def hung_printer():
    """Accepts the connection on port 990 and never finishes the handshake."""
    transport = MagicMock()
    transport.connect.side_effect = TimeoutError(HUNG)
    with patch("backend.app.services.bambu_ftp.ImplicitFTP_TLS", return_value=transport):
        yield transport


async def _upload(tmp_path, **kwargs):
    local = tmp_path / "job.gcode.3mf"
    local.write_bytes(b"x" * 1024)
    return await with_ftp_retry(
        upload_file_async,
        IP,
        "12345678",
        local,
        "/job.gcode.3mf",
        socket_timeout=1.0,
        printer_model="P2S",
        respect_handshake_cooloff=False,
        max_retries=3,
        retry_delay=0.01,
        operation_name="Upload print to P2S",
        **kwargs,
    )


@pytest.mark.asyncio
class TestTheRetryLoop:
    async def test_a_hung_handshake_ends_the_round_after_one_attempt(self, hung_printer, tmp_path, caplog):
        with caplog.at_level(logging.WARNING, logger="backend.app.services.bambu_ftp"):
            assert await _upload(tmp_path, stall_ip=IP) is None

        assert hung_printer.connect.call_count == 1
        messages = [r.getMessage() for r in caplog.records]
        assert any("stopping after attempt 1/4" in m and "stopped answering" in m for m in messages), messages
        assert any("failed after 1 attempts" in m for m in messages), messages

    async def test_a_caller_without_the_ip_keeps_its_retries(self, hung_printer, tmp_path):
        """A user waiting on the upload, say: unchanged."""
        assert await _upload(tmp_path) is None
        assert hung_printer.connect.call_count == 4

    async def test_a_refusal_that_is_not_a_stall_keeps_the_retries(self, tmp_path):
        """A cleartext answer is transient and the retry is what works (#2898)."""
        import ssl

        transport = MagicMock()
        transport.connect.side_effect = ssl.SSLError("[SSL: WRONG_VERSION_NUMBER] wrong version number")
        with patch("backend.app.services.bambu_ftp.ImplicitFTP_TLS", return_value=transport):
            assert await _upload(tmp_path, stall_ip=IP) is None
        assert transport.connect.call_count == 4


def _hung_upload(ip: str):
    """The queue's upload to *ip* hangs in the handshake, as the client reports it."""
    calls: list[str] = []

    async def _upload(ip_address, *_args, **kwargs):
        if ip_address != ip:
            return True
        calls.append(ip_address)
        bambu_ftp._record_ftps_stall(ip_address, "connect timed out")
        if kwargs.get("failure") is not None:
            kwargs["failure"].failure = FtpFailure(FtpFailureKind.TIMEOUT, HUNG)
        return False

    _upload.calls = calls
    return _upload


class TestTheQueue:
    @pytest.mark.asyncio
    async def test_a_round_against_a_hung_printer_is_one_attempt(self, farm):
        await farm.add_item(printer_id=farm.ids.refusing)
        upload = _hung_upload(REFUSING_IP)
        scheduler = PrintScheduler()
        async with _scheduler(farm, upload, scheduler=scheduler):
            with patch(
                "backend.app.services.print_scheduler.get_ftp_retry_settings",
                AsyncMock(return_value=(True, 3, 0.0, 1.0)),
            ):
                await scheduler.check_queue()
                # The upload runs in its own task: finish it under these settings.
                await asyncio.gather(*(task for task, _pid in scheduler._inflight.values()))

        assert upload.calls == [REFUSING_IP]
        assert farm.ids.refusing in scheduler._upload_backoff

    @pytest.mark.asyncio
    async def test_after_a_reconnect_a_storage_refusal_gets_the_first_wait(self, farm):
        """The reporter's power cycle: 148 refusals, then a 553 while the USB
        drive mounted, which was given the full hour."""
        await farm.add_item(printer_id=farm.ids.refusing)
        scheduler = PrintScheduler()
        scheduler._upload_refusals[farm.ids.refusing] = 148

        scheduler.printer_reconnected(farm.ids.refusing, REFUSING_IP)
        async with _scheduler(farm, _upload_refused_by(REFUSING_IP, STORAGE), scheduler=scheduler):
            await scheduler.check_queue()

        assert scheduler._upload_refusals[farm.ids.refusing] == 1
        assert _remaining(scheduler, farm.ids.refusing) == pytest.approx(UPLOAD_FAILURE_BACKOFF_SECONDS, abs=5)
