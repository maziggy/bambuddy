"""An AMS unit missing from the printer's reports keeps its assignments (#4040).

An X2D reports its AMS units absent after every power-on, and once kept them
out of its reports for an hour. Every slot of a missing unit read as an empty
slot, so the 120 s grace was the only thing keeping the assignments, and when
it ran out all eight non-RFID assignments were deleted. The spools never moved.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.services import slot_unlink_grace
from backend.tests.integration import test_inventory_assign as assign_tests

_make_printing_status = assign_tests._make_printing_status
_run = assign_tests.TestAutoUnlinkOccupiedSlot._run
_assign_unit = assign_tests.TestAutoUnlinkHeldForGrace._assign_unit
_unit = assign_tests.TestAutoUnlinkHeldForGrace._unit
_surviving = assign_tests.TestAutoUnlinkHeldForGrace._surviving
spool_factory = assign_tests.spool_factory  # fixture, used by name

OTHER_UNIT = [{"id": 0, "tray": [{"id": 0, "exists": True, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]}]


async def _recheck(printer_id, ams_data):
    from backend.app.main import _recheck_held_unlinks

    with patch("backend.app.main.printer_manager") as pm, patch("backend.app.main.ws_manager") as ws:
        pm.get_status.return_value = _make_printing_status(ams_data, state="IDLE")
        ws.broadcast = AsyncMock()
        await _recheck_held_unlinks(printer_id)


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("reported", [[], OTHER_UNIT], ids=["no-unit", "other-unit-only"])
async def test_a_unit_missing_past_the_grace_keeps_its_assignments(
    reported, async_client: AsyncClient, printer_factory, spool_factory, db_session: AsyncSession
):
    printer = await printer_factory(name="X2D")
    spool = await spool_factory(material="PLA", rgba="000000FF")
    ids = await _assign_unit(db_session, printer, spool)

    clock = [1000.0]
    with patch.object(slot_unlink_grace, "_now", lambda: clock[0]):
        await _run(printer.id, reported, _make_printing_status(reported, state="IDLE"))
        clock[0] += slot_unlink_grace.GRACE_SECONDS + 1
        await _recheck(printer.id, reported)
        await _run(printer.id, reported, _make_printing_status(reported, state="IDLE"))
        assert not any(k[0] == printer.id for k in slot_unlink_grace._held), "a missing unit starts no clock"

    assert await _surviving(db_session, ids) == ids


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_unit_back_with_its_spools_keeps_them(
    async_client: AsyncClient, printer_factory, spool_factory, db_session: AsyncSession
):
    printer = await printer_factory(name="X2D")
    spool = await spool_factory(material="PLA", rgba="000000FF")
    ids = await _assign_unit(db_session, printer, spool)

    clock = [1000.0]
    with patch.object(slot_unlink_grace, "_now", lambda: clock[0]):
        await _run(printer.id, [], _make_printing_status([], state="IDLE"))
        clock[0] += 3600
        back = _unit(blank=False)
        await _run(printer.id, back, _make_printing_status(back, state="IDLE"))

    assert await _surviving(db_session, ids) == ids
    assert not any(k[0] == printer.id for k in slot_unlink_grace._held)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_listed_unit_with_empty_slots_still_unlinks(
    async_client: AsyncClient, printer_factory, spool_factory, db_session: AsyncSession
):
    """The unit is reported and its slots are empty: the #3186 grace, then the unlink."""
    printer = await printer_factory(name="X2D")
    spool = await spool_factory(material="PLA", rgba="000000FF")
    ids = await _assign_unit(db_session, printer, spool)
    no_trays = [{"id": 1, "tray": []}]

    clock = [1000.0]
    with patch.object(slot_unlink_grace, "_now", lambda: clock[0]):
        await _run(printer.id, no_trays, _make_printing_status(no_trays, state="IDLE"))
        assert await _surviving(db_session, ids) == ids
        clock[0] += slot_unlink_grace.GRACE_SECONDS
        await _recheck(printer.id, no_trays)

    assert await _surviving(db_session, ids) == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_disconnect_restarts_the_grace(
    async_client: AsyncClient, printer_factory, spool_factory, db_session: AsyncSession
):
    """A hold from before a power cycle doesn't count after it: the printer gets
    a full grace period from its first report after the reconnect."""
    from backend.app import main as main_module
    from backend.tests.unit.test_printer_offline_notification import _spawn_patch, _state

    printer = await printer_factory(name="X2D")
    spool = await spool_factory(material="PLA", rgba="000000FF")
    ids = await _assign_unit(db_session, printer, spool)
    blank = _unit(blank=True)

    pm = MagicMock()
    pm.get_printer.return_value = MagicMock(name="X2D", serial_number="SN1")
    pm.get_model.return_value = ""
    pm.is_awaiting_plate_clear.return_value = False
    pm.get_client.return_value = None
    relay = MagicMock(on_printer_status=AsyncMock(), on_printer_online=AsyncMock())
    ws = MagicMock(send_printer_status=AsyncMock())

    clock = [1000.0]
    main_module._printer_last_connected.pop(printer.id, None)
    try:
        with patch.object(slot_unlink_grace, "_now", lambda: clock[0]):
            await _run(printer.id, blank, _make_printing_status(blank, state="IDLE"))

            clock[0] += 60
            with (
                patch("backend.app.main.ws_manager", ws),
                patch("backend.app.main.mqtt_relay", relay),
                patch("backend.app.main.printer_manager", pm),
                patch("backend.app.main.print_scheduler", MagicMock()),
                patch("backend.app.main._maybe_notify_printer_offline", new=AsyncMock()),
                _spawn_patch(),
                patch("backend.app.main.printer_state_to_dict", return_value={}),
            ):
                for connected in (True, False, True):
                    await main_module.on_printer_status_change(printer.id, _state(connected=connected))

            await _run(printer.id, blank, _make_printing_status(blank, state="IDLE"))
            clock[0] += slot_unlink_grace.GRACE_SECONDS - 1
            await _recheck(printer.id, blank)
            assert await _surviving(db_session, ids) == ids, "the clock must start again at the reconnect"

            clock[0] += 1
            await _recheck(printer.id, blank)
        assert await _surviving(db_session, ids) == []
    finally:
        main_module._printer_last_connected.pop(printer.id, None)
        for task in list(main_module._printer_offline_notify_tasks.values()):
            task.cancel()
        main_module._printer_offline_notify_tasks.clear()
