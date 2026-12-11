"""Before a queued job starts, the AMS reads the spools loaded during a print (#3131).

The AMS notices a spool put in while it prints (``tray_exist_bits``) but does
not read its tag (``tray_read_done_bits`` stays clear), so the next queued job
was matched against a slot the printer could not name. With
``queue_reread_unidentified_spools`` on, the queue has such slots read first,
holds the printer meanwhile, and starts the job whatever the read finds.
"""

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services.ams_rfid_reread import reread_slots, unread_slots
from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.print_scheduler import PrintScheduler


def _state(exist, read_done, reading=0, units=None, tray_now=255, connected=True, printing=False):
    """A printer state with one regular AMS (unit 0, four slots) unless ``units`` says otherwise."""
    if units is None:
        units = [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}]
    return SimpleNamespace(
        tray_exist_bits=exist,
        tray_read_done_bits=read_done,
        tray_reading_bits=reading,
        raw_data={"ams": units},
        tray_now=tray_now,
        connected=connected,
        state="RUNNING" if printing else "IDLE",
    )


class TestWhichSlotsAreUnread:
    def test_a_spool_present_and_not_read(self):
        # Slots 0-2 hold a spool, the AMS read 0 and 2: slot 1 went in mid-print.
        assert unread_slots(_state(exist=0b0111, read_done=0b0101)) == [(0, 1)]

    def test_a_slot_the_ams_is_reading_now_is_left_to_it(self):
        assert unread_slots(_state(exist=0b0011, read_done=0b0001, reading=0b0010)) == []

    def test_a_spool_without_a_tag_that_was_read_is_left_alone(self):
        """Read and found nothing: read-done, so the AMS never moves for it again."""
        assert unread_slots(_state(exist=0b0001, read_done=0b0001)) == []

    def test_an_empty_slot_is_not_read(self):
        assert unread_slots(_state(exist=0b0000, read_done=0b0000)) == []

    def test_nothing_without_the_masks(self):
        assert unread_slots(_state(exist=None, read_done=None)) == []
        assert unread_slots(_state(exist=0b0001, read_done=None)) == []

    def test_a_second_ams_uses_its_own_bits(self):
        units = [
            {"id": "0", "tray": [{"id": str(i)} for i in range(4)]},
            {"id": "1", "tray": [{"id": str(i)} for i in range(4)]},
        ]
        # AMS 1 slot 2 is bit 6.
        assert unread_slots(_state(exist=1 << 6, read_done=0, units=units)) == [(1, 2)]

    def test_an_ams_ht_is_bit_16_and_up(self):
        units = [{"id": "129", "tray": [{"id": "0"}]}]
        assert unread_slots(_state(exist=1 << 17, read_done=0, units=units)) == [(129, 0)]
        assert unread_slots(_state(exist=1 << 17, read_done=1 << 17, units=units)) == []


class TestTheMasksAreKeptFromThePrinter:
    def test_parsed_from_hex_and_kept_through_a_push_without_them(self):
        client = BambuMQTTClient(ip_address="10.0.0.1", serial_number="S1", access_code="c", model="X1C")
        client._process_message(
            {
                "print": {
                    "ams": {
                        "tray_exist_bits": "7",
                        "tray_read_done_bits": "5",
                        "tray_reading_bits": "0",
                        "ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    }
                }
            }
        )
        assert (client.state.tray_exist_bits, client.state.tray_read_done_bits) == (7, 5)
        assert client.state.tray_reading_bits == 0

        client._process_message({"print": {"ams": {"tray_now": "255"}}})
        assert (client.state.tray_exist_bits, client.state.tray_read_done_bits) == (7, 5)
        assert unread_slots(client.state) == [(0, 1)]


class _FakeClient:
    """A printer whose AMS marks a slot read ``read_after`` polls after being asked."""

    def __init__(self, state, *, refuse=None, read_after=1, never_reads=()):
        self.state = state
        self.asked: list[tuple[int, int]] = []
        self._refuse = refuse
        self._read_after = read_after
        self._never = set(never_reads)
        self._pending: dict[tuple[int, int], int] = {}

    async def ams_refresh_tray(self, ams_id, slot):
        self.asked.append((ams_id, slot))
        if self._refuse:
            return False, self._refuse
        if (ams_id, slot) not in self._never:
            self._pending[(ams_id, slot)] = self._read_after
        return True, "ok"

    def tick(self):
        for (ams_id, slot), left in list(self._pending.items()):
            if left <= 1:
                self.state.tray_read_done_bits |= 1 << (ams_id * 4 + slot)
                del self._pending[(ams_id, slot)]
            else:
                self._pending[(ams_id, slot)] = left - 1


def _clock_and_sleep(client):
    now = [0.0]

    async def sleep(seconds):
        now[0] += seconds
        client.tick()

    return (lambda: now[0]), sleep


class TestTheRead:
    @pytest.mark.asyncio
    async def test_each_slot_is_read_in_turn_and_its_k_profile_reapplied(self):
        client = _FakeClient(_state(exist=0b0110, read_done=0))
        clock, sleep = _clock_and_sleep(client)
        read = []

        result = await reread_slots(
            client,
            [(0, 1), (0, 2)],
            is_printing=lambda: False,
            on_read=lambda a, s: read.append((a, s)),
            sleep=sleep,
            clock=clock,
        )

        assert client.asked == [(0, 1), (0, 2)]
        assert read == [(0, 1), (0, 2)]
        assert result.sent == [(0, 1), (0, 2)]
        assert (result.read, result.timed_out, result.refused) == (2, 0, None)

    @pytest.mark.asyncio
    async def test_a_slot_that_never_reads_times_out_and_the_next_is_read(self):
        client = _FakeClient(_state(exist=0b0011, read_done=0), never_reads=[(0, 0)])
        clock, sleep = _clock_and_sleep(client)
        read = []

        result = await reread_slots(
            client,
            [(0, 0), (0, 1)],
            is_printing=lambda: False,
            on_read=lambda a, s: read.append((a, s)),
            sleep=sleep,
            clock=clock,
            slot_timeout=5,
        )

        assert read == [(0, 1)]
        assert (result.read, result.timed_out) == (1, 1)

    @pytest.mark.asyncio
    async def test_a_refusal_stops_the_read(self):
        client = _FakeClient(_state(exist=0b0011, read_done=0), refuse="Please unload filament first")
        clock, sleep = _clock_and_sleep(client)

        result = await reread_slots(client, [(0, 0), (0, 1)], is_printing=lambda: False, sleep=sleep, clock=clock)

        assert client.asked == [(0, 0)]
        assert result.refused == "Please unload filament first"
        assert result.sent == []

    @pytest.mark.asyncio
    async def test_the_overall_limit_ends_it(self):
        client = _FakeClient(_state(exist=0b1111, read_done=0), never_reads=[(0, i) for i in range(4)])
        clock, sleep = _clock_and_sleep(client)

        result = await reread_slots(
            client,
            [(0, i) for i in range(4)],
            is_printing=lambda: False,
            sleep=sleep,
            clock=clock,
            slot_timeout=25,
            overall_timeout=30,
        )

        assert client.asked == [(0, 0), (0, 1)]
        assert result.stopped == "out of time"

    @pytest.mark.asyncio
    async def test_a_print_starting_stops_it(self):
        client = _FakeClient(_state(exist=0b0011, read_done=0))
        clock, sleep = _clock_and_sleep(client)

        result = await reread_slots(client, [(0, 0), (0, 1)], is_printing=lambda: True, sleep=sleep, clock=clock)

        assert client.asked == []
        assert result.stopped == "printer started printing"


# --- The queue ---------------------------------------------------------------


@pytest.fixture
async def ctx():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        db.add(
            Printer(
                id=1,
                name="X1C-01",
                serial_number="X1C0001",
                ip_address="10.0.0.1",
                access_code="x",
                model="X1C",
                is_active=True,
            )
        )
        await db.commit()
    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


async def _add_item(ctx, *, printer_id=1, target_model=None, manual_start=False):
    async with ctx.session_maker() as db:
        lib = LibraryFile(
            filename="job.gcode.3mf",
            file_path="/library/job.gcode.3mf",
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": target_model or "X1C"},
        )
        db.add(lib)
        await db.flush()
        item = PrintQueueItem(
            status="pending",
            position=1,
            printer_id=printer_id,
            target_model=target_model,
            library_file_id=lib.id,
            manual_start=manual_start,
        )
        db.add(item)
        await db.commit()
        return item.id


async def _turn_on(ctx):
    async with ctx.session_maker() as db:
        db.add(Settings(key="queue_reread_unidentified_spools", value="true"))
        await db.commit()


async def _item(ctx, item_id):
    async with ctx.session_maker() as db:
        return (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()


async def _set_status(ctx, item_id, status):
    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
        item.status = status
        await db.commit()


class _Gate:
    """Stands in for the read itself: runs until the test lets it finish."""

    def __init__(self):
        self.calls: list[tuple[int, list]] = []
        self.release = asyncio.Event()

    async def __call__(self, printer_id, slots):
        self.calls.append((printer_id, slots))
        await self.release.wait()


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def _run(ctx, scheduler, state, *, finder=None, idle=True, drying=None):
    """One queue pass with printer 1 reporting ``state``."""
    launched = MagicMock()
    client = SimpleNamespace(state=state)
    patches = [
        patch("backend.app.services.print_scheduler.async_session", ctx.session_maker),
        patch("backend.app.core.database.async_session", ctx.session_maker),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=None)),
        patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
        patch(
            "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
            MagicMock(return_value=False),
        ),
        patch(
            "backend.app.services.print_scheduler.ha_sensor_manager.blocked_printers",
            AsyncMock(return_value={}),
        ),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_waiting", AsyncMock()),
        patch("backend.app.services.notification_service.notification_service.on_queue_job_assigned", AsyncMock()),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=idle)),
        patch.object(scheduler, "_check_auto_drying", drying or AsyncMock()),
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=None)),
        patch.object(scheduler, "_block_on_filament_deficit", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[])),
        patch.object(scheduler, "_launch_uploads", launched),
    ]
    if finder is not None:
        patches.append(patch.object(scheduler, "_find_idle_printer_for_model", finder))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await scheduler.check_queue()
    return launched


def _scheduler():
    scheduler = PrintScheduler()
    gate = _Gate()
    scheduler._run_rfid_reread = gate
    return scheduler, gate


# Slot 1 holds a spool loaded mid-print.
def _unread():
    return _state(exist=0b0011, read_done=0b0001)


READING = "Busy: X1C-01 (reading AMS spools)"


class TestTheQueueReadsFirst:
    @pytest.mark.asyncio
    async def test_off_by_default_the_job_goes_straight_out(self, ctx):
        item_id = await _add_item(ctx)
        scheduler, gate = _scheduler()

        launched = await _run(ctx, scheduler, _unread())

        assert launched.call_args[0][0] == [item_id]
        assert gate.calls == []

    @pytest.mark.asyncio
    async def test_the_job_waits_while_the_printer_reads_and_goes_out_after(self, ctx):
        await _turn_on(ctx)
        item_id = await _add_item(ctx)
        scheduler, gate = _scheduler()

        launched = await _run(ctx, scheduler, _unread())
        await _settle()

        launched.assert_not_called()
        assert gate.calls == [(1, [(0, 1)])]
        assert (await _item(ctx, item_id)).waiting_reason == READING

        # Still reading: the printer stays held.
        launched = await _run(ctx, scheduler, _unread())
        launched.assert_not_called()
        assert (await _item(ctx, item_id)).waiting_reason == READING

        # Done, though the slot did not read: the job goes out anyway, and the
        # slot is not tried again.
        gate.release.set()
        await _settle()
        launched = await _run(ctx, scheduler, _unread())
        assert launched.call_args[0][0] == [item_id]
        assert len(gate.calls) == 1

    @pytest.mark.asyncio
    async def test_the_end_of_a_read_wakes_the_loop(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx)
        scheduler, gate = _scheduler()
        await _run(ctx, scheduler, _unread())
        await _settle()

        sleeping = asyncio.ensure_future(scheduler._sleep_or_wake(30))
        await _settle()
        assert not sleeping.done()

        gate.release.set()
        await asyncio.wait_for(sleeping, timeout=2)
        assert not scheduler._wake.is_set()

    @pytest.mark.asyncio
    async def test_nothing_unread_the_job_goes_out(self, ctx):
        await _turn_on(ctx)
        item_id = await _add_item(ctx)
        scheduler, gate = _scheduler()

        launched = await _run(ctx, scheduler, _state(exist=0b0011, read_done=0b0011))

        assert launched.call_args[0][0] == [item_id]
        assert gate.calls == []

    @pytest.mark.asyncio
    async def test_with_filament_loaded_nothing_is_read_and_the_job_goes_out(self, ctx):
        await _turn_on(ctx)
        item_id = await _add_item(ctx)
        scheduler, gate = _scheduler()

        state = _unread()
        state.tray_now = 0
        launched = await _run(ctx, scheduler, state)

        assert launched.call_args[0][0] == [item_id]
        assert gate.calls == []

    @pytest.mark.asyncio
    async def test_once_the_filament_is_unloaded_the_slot_is_read(self, ctx):
        """Nothing was tried while filament was loaded, so nothing is remembered."""
        await _turn_on(ctx)
        await _add_item(ctx, printer_id=None, target_model="X1C")
        scheduler, gate = _scheduler()
        finder = AsyncMock(return_value=(None, None))

        loaded = _unread()
        loaded.tray_now = 254
        await _run(ctx, scheduler, loaded, finder=finder)
        await _run(ctx, scheduler, _unread(), finder=finder)
        await _settle()

        assert gate.calls == [(1, [(0, 1)])]
        gate.release.set()
        await _settle()

    @pytest.mark.asyncio
    async def test_a_drying_ams_is_not_read(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx)
        scheduler, gate = _scheduler()
        scheduler._drying_in_progress[1] = True

        await _run(ctx, scheduler, _unread())
        await _settle()

        assert gate.calls == []

    @pytest.mark.asyncio
    async def test_a_staged_job_does_not_start_a_read(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx, manual_start=True)
        scheduler, gate = _scheduler()

        await _run(ctx, scheduler, _unread())
        await _settle()

        assert gate.calls == []

    @pytest.mark.asyncio
    async def test_a_job_scheduled_for_later_does_not_start_a_read(self, ctx):
        from datetime import datetime, timedelta, timezone

        await _turn_on(ctx)
        item_id = await _add_item(ctx)
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            item.scheduled_time = datetime.now(timezone.utc) + timedelta(hours=2)
            await db.commit()
        scheduler, gate = _scheduler()

        await _run(ctx, scheduler, _unread())
        await _settle()

        assert gate.calls == []

    @pytest.mark.asyncio
    async def test_a_spool_put_in_during_a_read_does_not_start_a_second_one(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx)
        scheduler, gate = _scheduler()
        await _run(ctx, scheduler, _unread())
        await _settle()

        # Slot 2 goes in while slot 1 is being read.
        await _run(ctx, scheduler, _state(exist=0b0111, read_done=0b0001))
        await _settle()

        assert len(gate.calls) == 1
        gate.release.set()
        await _settle()

    @pytest.mark.asyncio
    async def test_another_job_for_the_printer_waits_for_the_read(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx)
        second = await _add_item(ctx)
        scheduler, gate = _scheduler()

        launched = await _run(ctx, scheduler, _unread())

        launched.assert_not_called()
        assert (await _item(ctx, second)).waiting_reason == READING
        gate.release.set()
        await _settle()


class TestWhatIsTriedAgain:
    @pytest.mark.asyncio
    async def test_a_slot_that_read_is_forgotten_and_a_spool_put_in_later_is_read(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx, printer_id=None, target_model="X1C")
        scheduler, gate = _scheduler()
        gate.release.set()
        finder = AsyncMock(return_value=(None, None))

        await _run(ctx, scheduler, _unread(), finder=finder)
        await _settle()
        # It read: nothing is remembered for it.
        await _run(ctx, scheduler, _state(exist=0b0011, read_done=0b0011), idle=False, finder=finder)
        assert scheduler._rfid_tried[1] == set()

        # A spool goes into slot 2 while the job still waits: it is read too.
        await _run(ctx, scheduler, _state(exist=0b0111, read_done=0b0011), finder=finder)
        await _settle()
        assert gate.calls == [(1, [(0, 1)]), (1, [(0, 2)])]

    @pytest.mark.asyncio
    async def test_slots_the_printer_was_never_asked_to_read_are_tried_again(self):
        """A refusal partway: the slots it never got to are not remembered as tried."""
        from backend.app.services.ams_rfid_reread import RereadResult

        scheduler = PrintScheduler()
        scheduler._rfid_tried[1] = {(0, 1), (0, 2), (0, 3)}
        client = SimpleNamespace(state=_state(exist=0b1110, read_done=0))

        async def refused_after_one(c, slots, *, is_printing, on_read):
            return RereadResult(timed_out=1, refused="Printer refused", sent=[(0, 1)])

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
            patch("backend.app.services.print_scheduler.reread_slots", refused_after_one),
        ):
            await scheduler._run_rfid_reread(1, [(0, 1), (0, 2), (0, 3)])

        assert scheduler._rfid_tried[1] == {(0, 1)}

    @pytest.mark.asyncio
    async def test_after_a_print_the_same_slot_is_read_again(self, ctx):
        """The slot did not read; the printer then prints, and a spool loaded during that print is new."""
        await _turn_on(ctx)
        item_id = await _add_item(ctx)
        scheduler, gate = _scheduler()
        gate.release.set()

        await _run(ctx, scheduler, _unread())
        await _settle()
        assert scheduler._rfid_tried[1] == {(0, 1)}

        await _set_status(ctx, item_id, "printing")
        printing = _unread()
        printing.state = "RUNNING"
        await _run(ctx, scheduler, printing)
        assert scheduler._rfid_tried[1] == set()

        await _set_status(ctx, item_id, "completed")
        await _add_item(ctx)
        await _run(ctx, scheduler, _unread())
        await _settle()
        assert len(gate.calls) == 2

    @pytest.mark.asyncio
    async def test_an_empty_queue_still_notices_a_print(self, ctx):
        await _turn_on(ctx)
        item_id = await _add_item(ctx)
        scheduler, gate = _scheduler()
        gate.release.set()
        await _run(ctx, scheduler, _unread())
        await _settle()
        await _set_status(ctx, item_id, "cancelled")

        printing = _unread()
        printing.state = "RUNNING"
        await _run(ctx, scheduler, printing)

        assert scheduler._rfid_tried[1] == set()


class TestAnyModelJobs:
    @pytest.mark.asyncio
    async def test_the_read_starts_even_when_the_matcher_would_turn_the_printer_down(self, ctx):
        """The job's filament is the unread spool: the matcher does not see it,
        so the read has to come before matching, not after."""
        await _turn_on(ctx)
        item_id = await _add_item(ctx, printer_id=None, target_model="X1C")
        scheduler, gate = _scheduler()
        finder = AsyncMock(return_value=(None, None))

        launched = await _run(ctx, scheduler, _unread(), finder=finder)
        await _settle()

        launched.assert_not_called()
        assert gate.calls == [(1, [(0, 1)])]
        # The printer is out of the matcher's reach while it reads.
        assert 1 in finder.call_args[0][2]
        assert (await _item(ctx, item_id)).printer_id is None

        gate.release.set()
        await _settle()
        finder = AsyncMock(return_value=(1, None))
        launched = await _run(ctx, scheduler, _unread(), finder=finder)
        assert 1 not in finder.call_args[0][2]
        assert launched.call_args[0][0] == [item_id]

    @pytest.mark.asyncio
    async def test_a_job_for_another_model_does_not_read_this_printer(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx, printer_id=None, target_model="P1S")
        scheduler, gate = _scheduler()

        await _run(ctx, scheduler, _unread(), finder=AsyncMock(return_value=(None, None)))
        await _settle()

        assert gate.calls == []


class TestAutoDrying:
    @pytest.mark.asyncio
    async def test_it_leaves_a_printer_alone_whose_read_starts_in_the_same_pass(self, ctx):
        await _turn_on(ctx)
        await _add_item(ctx)
        scheduler, gate = _scheduler()
        drying = AsyncMock()

        await _run(ctx, scheduler, _unread(), drying=drying)

        assert 1 in drying.call_args[0][2]
        gate.release.set()
        await _settle()

    @pytest.mark.asyncio
    async def test_it_leaves_a_printer_alone_while_it_reads(self, ctx):
        """The job was cancelled during the read: the queue is empty, but the AMS is still moving."""
        await _turn_on(ctx)
        item_id = await _add_item(ctx)
        scheduler, gate = _scheduler()
        await _run(ctx, scheduler, _unread())
        await _settle()
        await _set_status(ctx, item_id, "cancelled")

        drying = AsyncMock()
        await _run(ctx, scheduler, _unread(), drying=drying)

        assert 1 in drying.call_args[0][2]
        gate.release.set()
        await _settle()


@pytest.mark.asyncio
async def test_each_slot_read_gets_its_k_profile_before_the_read_ends():
    from backend.app.services.ams_rfid_reread import RereadResult

    client = SimpleNamespace(state=_state(exist=0b0110, read_done=0))
    applied = AsyncMock()
    seen = {}

    async def fake_reread(c, slots, *, is_printing, on_read):
        seen.update(client=c, slots=slots, printing=is_printing())
        on_read(0, 1)
        return RereadResult(read=1, timed_out=1)

    with (
        patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
        patch("backend.app.services.print_scheduler.reread_slots", fake_reread),
        patch("backend.app.api.routes.printers._apply_pa_after_refresh", applied),
    ):
        await PrintScheduler()._run_rfid_reread(1, [(0, 1), (0, 2)])

    # Applied before the read ends, so the printer is still held for it.
    assert seen == {"client": client, "slots": [(0, 1), (0, 2)], "printing": False}
    applied.assert_awaited_once_with(1, 0, 1)


@pytest.mark.asyncio
async def test_each_slot_read_gets_the_spools_own_preset_too():
    """#3514: the queue's read puts the tag's profile back like Re-read RFID,
    so a spool's own preset is applied again before the job starts."""
    from backend.app.services.ams_rfid_reread import RereadResult

    client = SimpleNamespace(state=_state(exist=0b0110, read_done=0))
    preset = AsyncMock()

    async def fake_reread(c, slots, *, is_printing, on_read):
        on_read(0, 1)
        return RereadResult(read=1, timed_out=1)

    with (
        patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
        patch("backend.app.services.print_scheduler.reread_slots", fake_reread),
        patch("backend.app.api.routes.printers._apply_pa_after_refresh", AsyncMock()),
        patch("backend.app.api.routes.printers._apply_tag_preset_after_refresh", preset),
    ):
        await PrintScheduler()._run_rfid_reread(1, [(0, 1), (0, 2)])

    preset.assert_awaited_once_with(1, 0, 1, None)
