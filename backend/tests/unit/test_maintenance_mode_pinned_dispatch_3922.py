"""Maintenance mode and a queue job pinned to one printer (#3922).

Maintenance mode sets ``is_active = False`` and disconnects the printer. Only
the model-based branch ("Any P2S") filtered on it: a job pinned to the printer,
as a Virtual Printer in Queue mode makes them, saw an offline printer, switched
its Auto On smart plug on, connected it and started the print.

Based on the reporter's tests.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update

from backend.app.models.printer import Printer
from backend.app.models.smart_plug import SmartPlug
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit.test_scheduler_class_target_smart_plug_2786 import (
    _add_item,
    _add_plug,
    _get_item,
    _run,
    _woken_printer_ids,
    queue_db,  # noqa: F401 - fixture
)


async def _set_maintenance(ctx, printer_id, on=True):
    async with ctx.session_maker() as db:
        await db.execute(update(Printer).where(Printer.id == printer_id).values(is_active=not on))
        await db.commit()


class TestPinnedJob:
    @pytest.mark.asyncio
    async def test_the_printer_is_not_powered_on(self, queue_db):
        await _set_maintenance(queue_db, 1)
        await _add_plug(queue_db, 1)
        item_id = await _add_item(queue_db, printer_id=1)

        power_on = await _run(queue_db, PrintScheduler(), power_on=AsyncMock(return_value=True))

        assert _woken_printer_ids(power_on) == []
        item = await _get_item(queue_db, item_id)
        assert (item.status, item.waiting_reason) == ("pending", "Maintenance: X1C-1")

    @pytest.mark.asyncio
    async def test_the_job_is_not_sent_to_a_connected_idle_printer(self, queue_db):
        """Also when the printer reads as connected and idle (a plug that woke it, say)."""
        await _set_maintenance(queue_db, 1)
        item_id = await _add_item(queue_db, printer_id=1)
        scheduler = PrintScheduler()
        launched = MagicMock()

        with patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)):
            await _run(queue_db, scheduler, connected={1}, launched=launched)

        assert not launched.called
        item = await _get_item(queue_db, item_id)
        assert (item.status, item.waiting_reason) == ("pending", "Maintenance: X1C-1")

    @pytest.mark.asyncio
    async def test_without_a_plug_it_says_maintenance_not_offline(self, queue_db):
        await _set_maintenance(queue_db, 1)
        item_id = await _add_item(queue_db, printer_id=1)

        await _run(queue_db, PrintScheduler())

        assert (await _get_item(queue_db, item_id)).waiting_reason == "Maintenance: X1C-1"

    @pytest.mark.asyncio
    async def test_no_waiting_notification(self, queue_db):
        """Maintenance pauses the printer's notifications too."""
        await _set_maintenance(queue_db, 1)
        await _add_item(queue_db, printer_id=1)
        notifications = MagicMock(on_queue_job_waiting=AsyncMock())

        with patch("backend.app.services.print_scheduler.notification_service", notifications):
            await _run(queue_db, PrintScheduler())

        notifications.on_queue_job_waiting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_it_starts_once_maintenance_ends(self, queue_db):
        await _set_maintenance(queue_db, 1)
        item_id = await _add_item(queue_db, printer_id=1)
        scheduler = PrintScheduler()
        await _run(queue_db, scheduler, connected={1})

        await _set_maintenance(queue_db, 1, on=False)
        launched = MagicMock()
        with patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)):
            await _run(queue_db, scheduler, connected={1}, launched=launched)

        assert launched.called
        assert (await _get_item(queue_db, item_id)).waiting_reason is None

    @pytest.mark.asyncio
    async def test_another_printer_is_not_affected(self, queue_db):
        await _set_maintenance(queue_db, 1)
        await _add_plug(queue_db, 2)
        await _add_item(queue_db, printer_id=2)

        power_on = await _run(queue_db, PrintScheduler(), power_on=AsyncMock(return_value=True))

        assert _woken_printer_ids(power_on) == [2]

    @pytest.mark.asyncio
    async def test_a_model_job_still_skips_it(self, queue_db):
        """Control: the model-based branch already filtered on is_active."""
        await _set_maintenance(queue_db, 1)
        await _set_maintenance(queue_db, 2)
        await _add_plug(queue_db, 1)
        await _add_item(queue_db, target_model="X1C")

        power_on = await _run(queue_db, PrintScheduler(), power_on=AsyncMock(return_value=True))

        power_on.assert_not_awaited()


class TestPowerOnAndWait:
    @staticmethod
    async def _power_on(ctx, plug_id, *, enter_maintenance_on_sleep=None):
        """Run the real ``_power_on_and_wait`` for printer 1 with a plug that is off."""
        async with ctx.session_maker() as db:
            plug = (await db.execute(select(SmartPlug).where(SmartPlug.id == plug_id))).scalar_one()
            service = SimpleNamespace(
                get_status=AsyncMock(return_value={"reachable": True, "state": "OFF"}),
                turn_on=AsyncMock(return_value=True),
            )
            connect = AsyncMock(return_value=True)

            async def sleep(_seconds):
                if enter_maintenance_on_sleep is not None:
                    await _set_maintenance(ctx, enter_maintenance_on_sleep)

            with (
                patch(
                    "backend.app.services.print_scheduler.smart_plug_manager.get_service_for_plug",
                    AsyncMock(return_value=service),
                ),
                patch("backend.app.services.print_scheduler.publish_plug_state", AsyncMock()),
                patch("backend.app.services.print_scheduler.asyncio.sleep", sleep),
                patch("backend.app.services.print_scheduler.printer_manager.connect_printer", connect),
            ):
                result = await PrintScheduler()._power_on_and_wait(plug, 1, db)
        return result, service, connect

    @pytest.mark.asyncio
    async def test_a_printer_in_maintenance_is_not_switched_on_or_connected(self, queue_db):
        await _set_maintenance(queue_db, 1)
        plug_id = await _add_plug(queue_db, 1)

        result, service, connect = await self._power_on(queue_db, plug_id)

        assert result is False
        service.turn_on.assert_not_awaited()
        connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_maintenance_started_during_the_boot_wait_stops_the_connect(self, queue_db):
        plug_id = await _add_plug(queue_db, 1)

        result, service, connect = await self._power_on(queue_db, plug_id, enter_maintenance_on_sleep=1)

        assert result is False
        service.turn_on.assert_awaited_once()
        connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_active_printer_is_switched_on_and_connected(self, queue_db):
        """Control."""
        plug_id = await _add_plug(queue_db, 1)

        result, service, connect = await self._power_on(queue_db, plug_id)

        assert result is True
        service.turn_on.assert_awaited_once()
        connect.assert_awaited_once()
