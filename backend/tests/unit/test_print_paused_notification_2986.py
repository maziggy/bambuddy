"""A pause on purpose is told as "Print Paused", not as a printer error (#2986).

The printer reports a pause in the print file (``M400 U1``) and the user's
Pause as print_error faults. Every new fault with Bambu text went out as a
printer error, so a planned pause to insert an NFC tag read as a failure.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app import main
from backend.app.services.bambu_mqtt import HMSError, PrinterState
from backend.app.services.hms_errors import describe_fault


def _print_error(value: int, serial_prefix: str) -> HMSError:
    return HMSError(
        code=f"0x{value & 0xFFFF:x}",
        attr=value,
        module=(value >> 16) >> 8,
        severity=2,
        full_code=f"{value:08X}",
        description=describe_fault(f"{value:08X}", serial_prefix),
    )


class _Session:
    async def __aenter__(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
        return db

    async def __aexit__(self, *exc):
        return False


_printer_ids = iter(range(29860, 29990))


def _status_with(fault: HMSError):
    """Run the status handler on a paused print reporting ``fault``; returns (error, paused) mocks."""
    state = PrinterState()
    state.state = "PAUSE"
    state.subtask_name = "Wifi_QR_NFC"
    state.hms_errors = [fault]
    error, paused = AsyncMock(), AsyncMock()
    with (
        patch.object(main, "_take_new_hms_faults_and_save", AsyncMock(return_value=[fault])),
        patch.object(main, "_capture_snapshot_for_notification", AsyncMock(return_value=None)),
        patch.object(main, "async_session", return_value=_Session()),
        patch.object(main.notification_service, "on_printer_error", error),
        patch.object(main.notification_service, "on_print_paused", paused),
        patch.object(main.mqtt_relay, "on_printer_error", AsyncMock()),
    ):
        # A printer of its own per run: the handler skips a status it has just seen.
        asyncio.run(main.on_printer_status_change(next(_printer_ids), state))
    return error, paused


@pytest.mark.parametrize(
    ("value", "prefix", "said"),
    [
        (0x03008001, "00M", "pause command added to the printing file"),  # X1C: the file's pause
        (0x03008013, "31B", "pause command added to the printing file"),  # H2S: the file's pause
        (0x03008001, "31B", "paused by the user"),  # H2S: the user's Pause
        (0x03008013, "00M", "paused by the user"),  # X1C: the user's Pause
    ],
)
def test_a_pause_is_print_paused_with_bambus_reason(value, prefix, said):
    error, paused = _status_with(_print_error(value, prefix))

    error.assert_not_awaited()
    paused.assert_awaited_once()
    args = paused.await_args.args
    assert args[2] == "Wifi_QR_NFC"
    assert said in args[3]


def test_a_real_fault_is_still_a_printer_error():
    fault = _print_error(0x07008011, "00M")  # AMS filament ran out
    assert fault.description

    error, paused = _status_with(fault)

    error.assert_awaited_once()
    paused.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_paused_event_uses_its_own_toggle_and_template():
    from backend.app.services.notification_service import NotificationService

    service = NotificationService()
    provider = MagicMock()
    with (
        patch.object(service, "_get_providers_for_event", AsyncMock(return_value=[provider])) as providers,
        patch.object(service, "_build_message_from_template", AsyncMock(return_value=("T", "M"))) as build,
        patch.object(service, "_send_to_providers", AsyncMock()) as send,
    ):
        await service.on_print_paused(1, "X1C", "Wifi_QR_NFC.3mf", "Paused by the file.", MagicMock())

    assert providers.await_args.args[1] == "on_print_paused"
    assert build.await_args.args[1] == "print_paused"
    assert build.await_args.args[2]["reason"] == "Paused by the file."
    assert send.await_args.args[4] == "print_paused"
