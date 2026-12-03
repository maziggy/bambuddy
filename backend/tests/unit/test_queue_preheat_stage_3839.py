"""Queue preheat and heat soak as a visible stage, with Start now (#3839).

A job that heats its printer before the upload looked finished or stuck: the
scheduler knew its stage and showed it nowhere. The stage now goes on the
printer status (card, queue row, Cam Wall) while it runs, Start now ends the
wait and sends the job, and a wait the max wait setting cut short is kept on
the job.

Also the side bug from the report: a cancelled job's rollback set the H3C's
airduct to cooling, and the next job's preheat two seconds later read the
printer's older report (heating), skipped its own switch, and the heater never
ran. A mode just sent now stands over reports for a few seconds.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit.test_scheduler_cancel_race import queue_factory  # noqa: F401 - fixture

# ---------------------------------------------------------------------------
# The airduct mode just sent (the chamber target of 0)
# ---------------------------------------------------------------------------


@pytest.fixture
def h3c_client():
    from backend.app.services.bambu_mqtt import BambuMQTTClient

    client = BambuMQTTClient(ip_address="192.0.2.1", serial_number="TESTH3C", access_code="12345678", model="H3C")
    client._client = MagicMock()
    client.state.connected = True
    return client


def _airduct_report(mode: int) -> dict:
    return {"device": {"airduct": {"modeCur": mode, "parts": []}}}


def _airduct_commands(client) -> list[int]:
    sent = [json.loads(c.args[1]) for c in client._client.publish.call_args_list]
    return [m["print"]["modeId"] for m in sent if m.get("print", {}).get("command") == "set_airduct"]


class TestAirductModeJustSent:
    def test_the_report_from_before_the_switch_does_not_undo_it(self, h3c_client):
        h3c_client._update_state(_airduct_report(1))

        h3c_client.set_airduct_mode("cooling")
        h3c_client._update_state(_airduct_report(1))  # still the old mode

        assert h3c_client.state.airduct_mode == 0

    def test_the_next_preheat_switches_back_to_heating(self, h3c_client):
        """The report: rollback to cooling, then a 45 °C target 2 s later."""
        h3c_client._update_state(_airduct_report(1))
        h3c_client.set_airduct_mode("cooling")
        h3c_client._update_state(_airduct_report(1))

        h3c_client.set_chamber_temperature(45)

        assert _airduct_commands(h3c_client) == [0, 1]

    def test_a_check_before_any_report_reads_the_mode_sent(self, h3c_client):
        """No report between the rollback and the next preheat."""
        h3c_client._update_state(_airduct_report(1))
        h3c_client.set_airduct_mode("cooling")

        h3c_client.set_chamber_temperature(45)

        assert _airduct_commands(h3c_client) == [0, 1]

    def test_the_printer_has_the_last_word_after_the_grace(self, h3c_client):
        """A command the printer refused does not stick forever."""
        h3c_client.set_airduct_mode("cooling")
        h3c_client._airduct_mode_sent_at -= 11

        h3c_client._update_state(_airduct_report(1))

        assert h3c_client.state.airduct_mode == 1


# ---------------------------------------------------------------------------
# The stage on the printer, Start now, the max wait note
# ---------------------------------------------------------------------------


def _ints(**values):
    return AsyncMock(side_effect=lambda _db, key, default: values.get(key, default))


@pytest.fixture
def scheduler():
    return PrintScheduler()


@pytest.fixture
def item():
    return SimpleNamespace(
        id=40,
        created_by_id=3,
        preheat_override="on",
        preheat_chamber_target_override=45,
    )


@pytest.fixture
def archive():
    return SimpleNamespace(file_path=None, bed_temperature=90, print_name="window-vent plate 14", filename="w.3mf")


async def _run(scheduler, item, archive, *, temps, ints, on_sleep=None):
    """Run the stage on an H2D whose temperatures stay at ``temps``.

    Returns (result, the stages set on the printer in order).
    """
    client = MagicMock()
    state = SimpleNamespace(temperatures=dict(temps), raw_data={}, airduct_mode=1)
    stages: list[dict | None] = []
    sleeps = 0

    async def sleep(_secs):
        nonlocal sleeps
        sleeps += 1
        if on_sleep:
            on_sleep(sleeps)

    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=True)),
        patch.object(scheduler, "_get_int_setting", ints),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", sleep),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = state
        pm.set_queue_preheat.side_effect = lambda _pid, info: stages.append(None if info is None else dict(info))
        result = await scheduler._preheat_and_soak(AsyncMock(), item, SimpleNamespace(id=2, model="H2D"), archive)
    return result, stages


class TestStageOnThePrinter:
    async def test_heating_then_soak_then_cleared(self, scheduler, item, archive):
        result, stages = await _run(
            scheduler,
            item,
            archive,
            temps={"bed": 90.0, "chamber": 45.0},
            ints=_ints(preheat_max_wait_seconds=900, preheat_soak_seconds=300),
        )

        assert result is True
        assert [s and s["stage"] for s in stages] == ["preheat", "soak", None]
        first = stages[0]
        assert (first["queue_item_id"], first["created_by_id"], first["job_name"]) == (40, 3, "window-vent plate 14")
        assert (first["bed_target"], first["chamber_target"], first["chamber_measured"]) == (90, 45, True)
        assert first["wait_ends_at"] and first["soak_ends_at"] is None
        assert stages[1]["soak_ends_at"] is not None
        assert not scheduler._preheating

    async def test_cleared_when_the_job_is_cancelled(self, scheduler, item, archive):
        result, stages = await _run(
            scheduler,
            item,
            archive,
            temps={"bed": 20.0, "chamber": 20.0},
            ints=_ints(preheat_max_wait_seconds=900, preheat_soak_seconds=300),
            on_sleep=lambda n: scheduler._cancelled_dispatches.add(item.id),
        )

        assert result is False
        assert stages[-1] is None
        assert not scheduler._preheating


class TestStartNow:
    async def test_ends_the_wait_and_skips_the_soak(self, scheduler, item, archive):
        started: list[bool] = []

        def press(n):
            if n == 3:
                started.append(scheduler.request_preheat_skip(item.id))

        result, stages = await _run(
            scheduler,
            item,
            archive,
            temps={"bed": 20.0, "chamber": 20.0},  # never reaches the targets
            ints=_ints(preheat_max_wait_seconds=900, preheat_soak_seconds=300),
            on_sleep=press,
        )

        assert started == [True]
        assert result is True
        assert [s and s["stage"] for s in stages] == ["preheat", None]
        assert not scheduler._skip_preheat

    async def test_ends_the_soak(self, scheduler, item, archive):
        """The soak sleeps in slices; the one after the press is the last."""
        slices: list[int] = []

        def press(n):
            slices.append(n)
            if n == 2:
                scheduler.request_preheat_skip(item.id)

        result, stages = await _run(
            scheduler,
            item,
            archive,
            temps={"bed": 90.0, "chamber": 45.0},
            ints=_ints(preheat_max_wait_seconds=900, preheat_soak_seconds=300),
            on_sleep=press,
        )

        assert result is True
        assert [s and s["stage"] for s in stages] == ["preheat", "soak", None]
        assert slices == [1, 2]

    def test_a_job_not_heating_cannot_be_started_now(self, scheduler):
        assert scheduler.request_preheat_skip(99) is False
        assert not scheduler._skip_preheat


class TestMaxWait:
    async def test_the_shortfall_is_shown_and_kept_on_the_job(self, scheduler, item, archive):
        result, stages = await _run(
            scheduler,
            item,
            archive,
            temps={"bed": 90.0, "chamber": 41.0},
            ints=_ints(preheat_max_wait_seconds=0, preheat_soak_seconds=300),
        )

        assert result is True
        timed_out = stages[1]
        assert (timed_out["timed_out"], timed_out["chamber_reached"], timed_out["bed_reached"]) == (True, 41.0, 90.0)
        assert stages[2]["stage"] == "soak" and stages[2]["timed_out"]
        assert json.loads(scheduler._preheat_notes[item.id]) == {
            "kind": "max_wait",
            "waited_seconds": 0,
            "bed": 90.0,
            "bed_target": 90,
            "chamber": 41.0,
            "chamber_target": 45,
        }

    async def test_no_note_when_the_targets_are_reached(self, scheduler, item, archive):
        await _run(
            scheduler,
            item,
            archive,
            temps={"bed": 90.0, "chamber": 45.0},
            ints=_ints(preheat_max_wait_seconds=0, preheat_soak_seconds=0),
        )

        assert item.id not in scheduler._preheat_notes


# ---------------------------------------------------------------------------
# Printer manager: the stage is broadcast, and goes with a deleted printer
# ---------------------------------------------------------------------------


class TestPrinterManagerStage:
    def test_set_clear_and_forget(self):
        from backend.app.services.printer_manager import PrinterManager

        pm = PrinterManager()
        pm.set_queue_preheat(2, {"stage": "preheat"})
        assert pm.get_queue_preheat(2) == {"stage": "preheat"}
        pm.set_queue_preheat(2, None)
        assert pm.get_queue_preheat(2) is None
        pm.set_queue_preheat(2, {"stage": "soak"})
        pm.forget_printer(2)
        assert pm.get_queue_preheat(2) is None

    async def test_a_change_is_broadcast_a_repeat_is_not(self):
        from backend.app.services.printer_manager import PrinterManager

        pm = PrinterManager()
        pm._loop = MagicMock(is_running=MagicMock(return_value=True))
        with patch.object(pm, "_schedule_async") as schedule, patch.object(pm, "_broadcast_status_change", MagicMock()):
            pm.set_queue_preheat(2, {"stage": "preheat"})
            pm.set_queue_preheat(2, {"stage": "preheat"})
            pm.set_queue_preheat(2, None)
            pm.set_queue_preheat(2, None)

        assert schedule.call_count == 2

    def test_the_websocket_status_carries_the_stage(self):
        """Card and tiles get the stage live, not only from the REST poll."""
        from backend.app.services.bambu_mqtt import PrinterState
        from backend.app.services.printer_manager import printer_manager, printer_state_to_dict

        printer_manager._queue_preheat[2] = {"stage": "soak"}
        try:
            assert printer_state_to_dict(PrinterState(), 2, "H2D")["queue_preheat"] == {"stage": "soak"}
            assert printer_state_to_dict(PrinterState(), 3, "H2D")["queue_preheat"] is None
        finally:
            printer_manager._queue_preheat.pop(2, None)


# ---------------------------------------------------------------------------
# The note is kept only on a job that is sent (#3839 review)
# ---------------------------------------------------------------------------

NOTE = json.dumps({"kind": "max_wait", "waited_seconds": 900, "bed": 90.0, "bed_target": 90, "chamber": 41.0})


def _preheat_left_a_note(item_id: int):
    """The dispatch harness stubs the preheat out, so seed what a preheat that
    ran out of time leaves for the send."""
    real_init = PrintScheduler.__init__

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        self._preheat_notes[item_id] = NOTE

    return patch.object(PrintScheduler, "__init__", init)


class TestNoteKeptWhenSent:
    async def test_written_with_the_move_to_printing(self, queue_factory):
        from backend.app.models.print_queue import PrintQueueItem
        from backend.tests.unit.test_scheduler_cancel_race import _dispatch

        ctx = await queue_factory()
        with _preheat_left_a_note(ctx.queue_item_id):
            await _dispatch(ctx)

        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert (item.status, item.preheat_note) == ("printing", NOTE)

    async def test_a_send_without_one_clears_an_earlier_attempts(self, queue_factory):
        from backend.app.models.print_queue import PrintQueueItem
        from backend.tests.unit.test_scheduler_cancel_race import _dispatch

        ctx = await queue_factory()
        async with ctx.session_maker() as db:
            (await db.get(PrintQueueItem, ctx.queue_item_id)).preheat_note = NOTE
            await db.commit()

        await _dispatch(ctx)

        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert (item.status, item.preheat_note) == ("printing", None)

    async def test_not_on_a_job_whose_upload_failed(self, queue_factory):
        """Cancelled during the soak or refused at the upload: never sent."""
        from backend.app.models.print_queue import PrintQueueItem
        from backend.tests.unit.test_scheduler_cancel_race import _dispatch

        ctx = await queue_factory()
        with _preheat_left_a_note(ctx.queue_item_id):
            await _dispatch(ctx, upload_side_effect=OSError("refused"))

        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status != "printing"
        assert item.preheat_note is None
