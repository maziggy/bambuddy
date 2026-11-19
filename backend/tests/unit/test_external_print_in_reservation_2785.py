"""A print started outside Bambuddy during a reservation warns and notifies (#2785)."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.main import _check_external_print_in_reservation
from backend.app.models.printer_reservation import ALL_DAYS_MASK, PrinterReservation
from backend.app.services import printer_reservations
from backend.app.services.printer_manager import printer_state_to_dict

PRINTER_ID = 7


@pytest.fixture(autouse=True)
def _forget_warnings():
    printer_reservations.clear_external_print(PRINTER_ID)
    yield
    printer_reservations.clear_external_print(PRINTER_ID)


async def _run(db_session, *, dispatched: bool, data: dict | None = None):
    @asynccontextmanager
    async def session():
        yield db_session

    notify = AsyncMock()
    with (
        patch("backend.app.main.async_session", session),
        patch("backend.app.main._dispatched_by_bambuddy", AsyncMock(return_value=dispatched)),
        patch("backend.app.main.notification_service.on_print_during_reservation", notify),
        patch("backend.app.main.printer_manager.get_printer", MagicMock(return_value=SimpleNamespace(name="H2D"))),
    ):
        await _check_external_print_in_reservation(PRINTER_ID, data or {"subtask_name": "Benchy"})
    return notify


async def _reserve(db_session, **kw):
    fields = {"label": "Project X", "printer_ids": [PRINTER_ID], "days_mask": ALL_DAYS_MASK, "all_day": True}
    fields.update(kw)
    db_session.add(PrinterReservation(**fields))
    await db_session.commit()


@pytest.mark.asyncio
async def test_an_outside_print_in_a_reservation_warns_and_notifies(db_session):
    await _reserve(db_session)

    notify = await _run(db_session, dispatched=False)

    notify.assert_awaited_once()
    printer_id, printer_name, filename, occ = notify.await_args.args
    assert (printer_id, printer_name, filename, occ.label) == (PRINTER_ID, "H2D", "Benchy", "Project X")
    warning = printer_reservations.external_print_warning(PRINTER_ID)
    assert warning is not None and warning["label"] == "Project X"
    assert warning["end"].endswith("+00:00")


@pytest.mark.asyncio
async def test_a_print_bambuddy_sent_is_not_flagged(db_session):
    await _reserve(db_session)

    notify = await _run(db_session, dispatched=True)

    notify.assert_not_awaited()
    assert printer_reservations.external_print_warning(PRINTER_ID) is None


@pytest.mark.asyncio
async def test_no_reservation_no_warning(db_session):
    await _reserve(db_session, printer_ids=[PRINTER_ID + 1])

    notify = await _run(db_session, dispatched=False)

    notify.assert_not_awaited()
    assert printer_reservations.external_print_warning(PRINTER_ID) is None


@pytest.mark.asyncio
async def test_the_next_print_start_clears_an_old_warning(db_session):
    await _reserve(db_session)
    await _run(db_session, dispatched=False)
    assert printer_reservations.external_print_warning(PRINTER_ID) is not None

    await _run(db_session, dispatched=True)

    assert printer_reservations.external_print_warning(PRINTER_ID) is None


@pytest.mark.asyncio
async def test_the_printers_own_calibration_is_not_flagged(db_session):
    await _reserve(db_session)

    notify = await _run(db_session, dispatched=False, data={"filename": "/usr/etc/print/auto_cali_for_user.gcode"})

    notify.assert_not_awaited()


def test_the_warning_rides_along_in_the_printer_status():
    from backend.app.services.bambu_mqtt import PrinterState

    occ = printer_reservations.Occurrence(
        reservation_id=1,
        label="Project X",
        printer_ids=(PRINTER_ID,),
        created_by_id=None,
        start=printer_reservations.datetime(2026, 11, 16, 14, 0),
        end=printer_reservations.datetime(2026, 11, 17, 4, 0),
    )
    printer_reservations.note_external_print(PRINTER_ID, occ)

    status = printer_state_to_dict(PrinterState(), PRINTER_ID)

    assert status["reservation_warning"]["label"] == "Project X"
    assert printer_state_to_dict(PrinterState(), PRINTER_ID + 1)["reservation_warning"] is None
