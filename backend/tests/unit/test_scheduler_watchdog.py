"""Regression tests for ``_watchdog_print_start``.

The watchdog reverts queue items to ``pending`` when a dispatched print never
lands on the printer (half-broken MQTT session — #887/#936/#967). H2D firmware
can sit at ``FINISH`` for 50+ seconds after accepting a ``project_file``
command before flipping ``gcode_state`` to ``PREPARE``, which used to trip the
state-only watchdog and cause the scheduler to revert the item; the subsequent
successful dispatch then looked like a reprint of the just-finished job (#1078).

The fix: treat ``subtask_id`` advancing past the pre-dispatch value as an
equivalent "command landed" signal, and raise the timeout from 45 s to 90 s as
belt-and-braces for slow transitions that also don't emit an early subtask_id
tick.
"""

import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import DISPATCH_MAX_ATTEMPTS, PrintScheduler


@pytest.fixture
async def db_session():
    """In-memory SQLite with one ``printing`` queue item at id=1."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import backend.app.models  # noqa: F401  — populate Base.metadata
    from backend.app.core.database import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async with session_maker() as db:
        db.add(PrintQueueItem(id=1, printer_id=42, archive_id=99, status="printing"))
        await db.commit()

    try:
        yield session_maker
    finally:
        await engine.dispose()


def _status(state: str, subtask_id: str | None = None, gcode_file: str | None = None):
    """Minimal stand-in for PrinterState — only the fields the watchdog reads."""
    return SimpleNamespace(state=state, subtask_id=subtask_id, gcode_file=gcode_file)


class TestWatchdogExitsEarlyOnPickup:
    """The watchdog must NOT revert when the printer has clearly picked up the job."""

    @pytest.mark.asyncio
    async def test_exits_on_state_change(self, db_session):
        """State transitioning away from pre_state is the primary "accepted" signal."""
        get_status = MagicMock(return_value=_status("RUNNING", "OLD_SUBTASK"))
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.3,
                poll_interval=0.05,
            )

        # Item should remain "printing" — watchdog recognised the pickup.
        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "printing"

    @pytest.mark.asyncio
    async def test_h2d_finish_to_running_via_subtask_id_then_active_state(self, db_session):
        """Regression for #1078 (preserved through the two-phase rewrite for #1678):

        H2D keeps state=FINISH for ~50 s after accepting project_file, but
        subtask_id flips to our new submission_id almost immediately. The
        watchdog must NOT revert on the basis of state staying at FINISH —
        Phase A exits on the subtask_id advance, Phase B then keeps watching
        and exits SUCCESS as soon as the printer transitions to PREPARE /
        RUNNING within the longer Phase B window.
        """
        # First poll: state still FINISH, subtask_id advanced (Phase A → B).
        # Second poll: state has flipped to RUNNING (Phase B success).
        get_status = MagicMock(
            side_effect=[
                _status("FINISH", "NEW_SUBTASK_12345"),
                _status("RUNNING", "NEW_SUBTASK_12345"),
            ]
            + [_status("RUNNING", "NEW_SUBTASK_12345")] * 10,
        )
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK_99999",
                timeout=0.3,
                phase_b_timeout=0.3,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "printing", (
                "Phase A exit on subtask_id advance + Phase B observing the "
                "active-state transition is the H2D success path — watchdog "
                "must keep the item 'printing' (#1078)"
            )


class TestWatchdogRevertsWhenStuck:
    """Genuine half-broken sessions still need the revert + reconnect recovery."""

    @pytest.mark.asyncio
    async def test_reverts_when_neither_state_nor_subtask_id_changes(self, db_session):
        """Both signals unchanged across the full timeout → revert to pending
        and force MQTT reconnect (the #967 recovery path)."""
        get_status = MagicMock(return_value=_status("FINISH", "OLD_SUBTASK"))
        client = MagicMock()
        get_client = MagicMock(return_value=client)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending"
            assert item.started_at is None

        client.force_reconnect_stale_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_reverts_on_finish_to_idle_user_dismissed_prompt(self, db_session):
        """Regression for #1370: when pre_state is FINISH and the printer
        transitions to IDLE during the watchdog window, that's the user
        dismissing a post-print prompt — NOT acceptance of our project_file.

        The bundle in #1370 showed exactly this: queue item dispatched while
        printer was in FINISH (residual from a previous print), command sent
        but silently rejected by firmware, then the user manually cleared
        the screen prompt so the printer moved to IDLE. The original
        ``state != pre_state`` check returned early on this transition and
        the queue row was left stuck in 'printing' indefinitely, blocking
        all future dispatches to that printer.

        The watchdog now only treats transitions into the active-print
        state set (PREPARE / SLICING / RUNNING / PAUSE) as a valid "command
        landed" signal.
        """
        get_status = MagicMock(return_value=_status("IDLE", "OLD_SUBTASK"))
        client = MagicMock()
        get_client = MagicMock(return_value=client)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending", (
                "FINISH -> IDLE is the user dismissing a screen prompt, not "
                "the printer accepting project_file — item must be reverted "
                "to 'pending' so the scheduler can retry (#1370)"
            )
            assert item.started_at is None

    @pytest.mark.asyncio
    async def test_does_not_revert_on_pickup_via_active_state(self, db_session):
        """Counterpart to the #1370 fix: transitions into the active-print
        state set ARE a valid "command landed" signal. PREPARE / SLICING /
        RUNNING / PAUSE all keep the item in 'printing'.
        """
        for active_state in ("PREPARE", "SLICING", "RUNNING", "PAUSE"):
            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                item.status = "printing"
                item.started_at = None
                await db.commit()

            get_status = MagicMock(return_value=_status(active_state, "OLD_SUBTASK"))
            with (
                patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
                patch("backend.app.services.print_scheduler.async_session", db_session),
                patch("backend.app.core.database.async_session", db_session),
            ):
                await PrintScheduler._watchdog_print_start(
                    queue_item_id=1,
                    printer_id=42,
                    pre_state="IDLE",
                    pre_subtask_id="OLD_SUBTASK",
                    timeout=0.2,
                    poll_interval=0.05,
                )

            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                assert item.status == "printing", (
                    f"transition IDLE -> {active_state} must be treated as a "
                    f"valid 'command landed' signal — watchdog must not revert"
                )

    @pytest.mark.asyncio
    async def test_default_timeout_is_90_seconds(self):
        """The default timeout must cover slow H2D FINISH→PREPARE transitions
        (~50 s observed). A 45 s default would trip on the exact scenario the
        subtask_id check is guarding against, leaving no fallback for printers
        that don't echo subtask_id."""
        import inspect

        sig = inspect.signature(PrintScheduler._watchdog_print_start)
        assert sig.parameters["timeout"].default == 90.0

    @pytest.mark.asyncio
    async def test_default_phase_b_timeout_is_180_seconds(self):
        """Phase B (subtask_id advanced, waiting for active state) must
        comfortably exceed the H2D FINISH→PREPARE delay (~50 s observed)
        before declaring a printer-side wedge. 180 s gives ~3.5× headroom
        and reverts the queue item in well under the previous 2-hour
        expected_print TTL (#1678)."""
        import inspect

        sig = inspect.signature(PrintScheduler._watchdog_print_start)
        assert sig.parameters["phase_b_timeout"].default == 180.0

    @pytest.mark.asyncio
    async def test_reverts_when_subtask_advanced_but_state_never_active(self, db_session):
        """Regression for #1678: P1S on old firmware, power-cycled mid-print,
        cloud+LAN re-auth dance in flight. Printer accepts project_file
        (gcode_file updates, subtask_id advances to our submission id) but
        never transitions from IDLE/FINISH to PREPARE/RUNNING. The pre-fix
        watchdog returned SUCCESS as soon as subtask_id advanced and the
        queue item stayed in 'printing' until container restart. Phase B now
        keeps watching; if the active-state transition never arrives, the
        item reverts to 'pending' so the user can retry without restarting.
        """
        get_status = MagicMock(
            return_value=_status("IDLE", "NEW_SUBTASK_12345", gcode_file="/new.3mf"),
        )
        client = MagicMock()  # NOT None — must verify reconnect isn't called
        get_client = MagicMock(return_value=client)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="IDLE",
                pre_subtask_id="OLD_SUBTASK_99999",
                pre_gcode_file="/old.3mf",
                timeout=0.2,
                phase_b_timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending", (
                "subtask_id advanced (Phase A → B) but state never reached an "
                "active value — printer-side wedge; the queue item must be "
                "reverted to 'pending' (#1678)"
            )
            assert item.started_at is None

        # File landed (subtask_id advance proves this), so a forced reconnect
        # would trigger 0500_4003 mid-parse (#1150) — skip.
        client.force_reconnect_stale_session.assert_not_called()


class TestWatchdogFallbackBehaviour:
    """Backwards-compat and defensive behaviour around missing data."""

    @pytest.mark.asyncio
    async def test_pre_subtask_id_none_falls_back_to_state_only(self, db_session):
        """When we never captured a pre-dispatch subtask_id (e.g. printer just
        connected), the watchdog must still work on the state signal alone —
        and still revert when state stays unchanged, so half-broken sessions
        are still recovered."""
        get_status = MagicMock(return_value=_status("FINISH", "SOMETHING"))
        get_client = MagicMock(return_value=None)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id=None,
                timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending"

    @pytest.mark.asyncio
    async def test_current_subtask_id_none_does_not_trigger_early_exit(self, db_session):
        """If the printer transiently reports subtask_id=None (e.g. during
        reconnect), that must not be treated as "changed" — otherwise the
        watchdog would exit early without a real pickup signal and leave the
        item stuck in "printing" after a genuinely broken session."""
        get_status = MagicMock(return_value=_status("FINISH", None))
        get_client = MagicMock(return_value=None)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending"

    @pytest.mark.asyncio
    async def test_printer_disconnected_returns_without_reverting(self, db_session):
        """If the printer drops during the watchdog window, don't touch the DB —
        the reconnect path will sort the queue state out."""
        get_status = MagicMock(return_value=None)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "printing"

    @pytest.mark.asyncio
    async def test_no_revert_if_item_already_completed(self, db_session):
        """If the print completed between watchdog arm-time and timeout (item is
        no longer "printing"), the watchdog must not clobber whatever status it
        ended up in — #967 race guard. Additionally it must NOT run the MQTT
        session-recovery path (forced reconnect): when on_print_complete has
        already moved the row, the print clearly landed on the printer and a
        forced reconnect on a healthy session would break ongoing prints on
        the same printer.
        """
        # Move item on to "completed" before the watchdog fires.
        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            item.status = "completed"
            await db.commit()

        get_status = MagicMock(return_value=_status("FINISH", "OLD_SUBTASK"))
        client = MagicMock()  # NOT None — must verify reconnect isn't called
        get_client = MagicMock(return_value=client)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "completed"  # untouched

        client.force_reconnect_stale_session.assert_not_called()


class TestGcodeFileDiscriminator:
    """#1150 vs #887/#936: skip the forced reconnect when gcode_file changed
    (project_file landed, slow parse — reconnecting causes 0500_4003).
    Reconnect when gcode_file is unchanged (publish dropped — half-broken
    session needs the original recovery)."""

    @pytest.mark.asyncio
    async def test_skips_reconnect_when_gcode_file_changed(self, db_session):
        get_status = MagicMock(
            return_value=_status("FINISH", "OLD_SUBTASK", gcode_file="/new.3mf"),
        )
        client = MagicMock()
        get_client = MagicMock(return_value=client)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                pre_gcode_file="/old.3mf",
                timeout=0.2,
                poll_interval=0.05,
            )

        # Item still reverts (the user-facing failure stays correct), but the
        # MQTT session is left intact so the slow printer can finish parsing.
        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending"
        client.force_reconnect_stale_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_reconnects_when_gcode_file_unchanged(self, db_session):
        get_status = MagicMock(
            return_value=_status("FINISH", "OLD_SUBTASK", gcode_file="/old.3mf"),
        )
        client = MagicMock()
        get_client = MagicMock(return_value=client)

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                pre_gcode_file="/old.3mf",
                timeout=0.2,
                poll_interval=0.05,
            )

        client.force_reconnect_stale_session.assert_called_once()


class TestWatchdogRetryBudget:
    """A revert hands the item straight back to the next queue pass, which
    re-uploads the whole 3MF and waits the watchdog out again. For a printer
    that is genuinely wedged that loop never terminates — the #2555 reporter had
    one printer "since this morning still not launch" — and every lap also burns
    an upload slot the rest of the farm is queueing for. Retrying is right;
    retrying forever is not.
    """

    @staticmethod
    async def _wedge(db_session, *, item_id: int = 1):
        """Run one watchdog cycle against a printer that accepts but never starts."""
        get_status = MagicMock(return_value=_status("IDLE", "NEW_SUBTASK", gcode_file="/new.3mf"))
        get_client = MagicMock(return_value=MagicMock())

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
            patch(
                "backend.app.services.notification_service.notification_service.on_queue_job_failed",
                AsyncMock(),
            ) as notify,
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=item_id,
                printer_id=42,
                pre_state="IDLE",
                pre_subtask_id="OLD_SUBTASK",
                pre_gcode_file="/old.3mf",
                timeout=0.2,
                phase_b_timeout=0.2,
                poll_interval=0.05,
            )
        return notify

    @pytest.mark.asyncio
    async def test_early_wedges_still_revert_for_retry(self, db_session):
        """Attempts below the budget must keep the existing #1678 behaviour.

        The transient causes are real and the watchdog already recovers from
        them (a publish lost on a half-broken session is fixed by the forced
        reconnect on the very next attempt), so the first wedges must not fail
        the job.
        """
        await self._wedge(db_session)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending", "first wedge must still be retried"
            assert item.dispatch_attempts == 1
            assert item.started_at is None

    @pytest.mark.asyncio
    async def test_attempts_accumulate_across_wedges(self, db_session):
        """The counter is what bounds the loop, so it must survive the revert."""
        for expected in (1, 2):
            # Each pass starts from a fresh dispatch, i.e. the row is 'printing' again.
            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                item.status = "printing"
                await db.commit()

            await self._wedge(db_session)

            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                assert item.dispatch_attempts == expected
                assert item.status == "pending"

    @pytest.mark.asyncio
    async def test_gives_up_and_fails_the_item_at_the_budget(self, db_session):
        """The third wedge fails the row instead of queueing a fourth re-upload."""
        notify = None
        for _ in range(DISPATCH_MAX_ATTEMPTS):
            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                item.status = "printing"
                await db.commit()
            notify = await self._wedge(db_session)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed", f"after {DISPATCH_MAX_ATTEMPTS} wedges the item must stop going round again"
            assert item.dispatch_attempts == DISPATCH_MAX_ATTEMPTS
            assert item.completed_at is not None
            # The message has to tell the user where to look — the fault is on
            # the printer, and no amount of retrying from our side will fix it.
            assert "never started printing" in item.error_message

        notify.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_send_that_never_started_drops_its_colour_note(self, db_session):
        """#3279: the note says a slot printed in another colour; a print that
        never started printed in none, on the pending row or the failed one."""
        note = '[{"slot_id": 1, "type": "PLA", "wanted": "#A4AAAC", "got": "#000000", "tray": 1}]'
        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            item.color_substitutions = note
            await db.commit()

        await self._wedge(db_session)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending"
            assert item.color_substitutions is None

    @pytest.mark.asyncio
    async def test_a_successful_start_never_touches_the_counter(self, db_session):
        """Only the revert path increments. A printer that picks the job up
        must not accumulate attempts towards a future give-up."""
        get_status = MagicMock(return_value=_status("RUNNING", "NEW_SUBTASK"))
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="IDLE",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.2,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "printing"
            assert item.dispatch_attempts == 0


class TestWatchdogCommandRejected:
    """A printer reporting HMS 0500_0500_0001_0007 refused the command outright.

    It is not wedged and it is not slow: its authorization check rejected a
    command it could not verify, and it will reject the next two identically.
    Spending the full 270 s and two more full 3MF uploads on that is 15 minutes
    of a farm's upload capacity buying nothing, and it ends with a message about
    SD cards (#2732).
    """

    @staticmethod
    def _rejected_status(state: str = "IDLE", subtask_id: str | None = "NEW_SUBTASK"):
        from backend.app.services.bambu_mqtt import HMS_MQTT_VERIFY_FAILED

        return SimpleNamespace(
            state=state,
            subtask_id=subtask_id,
            gcode_file="/new.3mf",
            hms_errors=[SimpleNamespace(full_code=HMS_MQTT_VERIFY_FAILED)],
        )

    @staticmethod
    async def _run(db_session, status):
        get_status = MagicMock(return_value=status)
        get_client = MagicMock(return_value=MagicMock())
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", get_client),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
            patch(
                "backend.app.services.notification_service.notification_service.on_queue_job_failed",
                AsyncMock(),
            ) as notify,
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="IDLE",
                pre_subtask_id="OLD_SUBTASK",
                pre_gcode_file="/old.3mf",
                timeout=0.2,
                phase_b_timeout=0.2,
                poll_interval=0.05,
            )
        return get_client, notify

    @pytest.mark.asyncio
    async def test_fails_on_the_first_attempt(self, db_session):
        await self._run(db_session, self._rejected_status())

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed", "a refused command must not be retried"
            assert item.dispatch_attempts == 1, "it must not burn the whole budget"
            assert item.completed_at is not None

    @pytest.mark.asyncio
    async def test_error_message_names_the_fix(self, db_session):
        """The old wording sent this user to check their SD card."""
        await self._run(db_session, self._rejected_status())

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert "0500-0500-0001-0007" in item.error_message
            assert "Developer Mode" in item.error_message
            assert "SD card" not in item.error_message

    @pytest.mark.asyncio
    async def test_detected_in_phase_a_before_any_subtask_advance(self, db_session):
        """The printer can refuse without ever echoing a subtask_id."""
        await self._run(db_session, self._rejected_status(subtask_id="OLD_SUBTASK"))

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed"
            assert item.dispatch_attempts == 1

    @pytest.mark.asyncio
    async def test_skips_the_forced_reconnect(self, db_session):
        """The MQTT session is fine — reconnecting would only add 0500_4003 (#1150)."""
        get_client, _ = await self._run(db_session, self._rejected_status(subtask_id="OLD_SUBTASK"))
        get_client.return_value.force_reconnect_stale_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_notifies_with_the_rejection_reason(self, db_session):
        _, notify = await self._run(db_session, self._rejected_status())

        notify.assert_awaited_once()
        assert "rejected" in notify.await_args.kwargs["reason"]

    @pytest.mark.asyncio
    async def test_unrelated_hms_still_takes_the_retry_path(self, db_session):
        """Only this code short-circuits; every other fault keeps its retries."""
        status = self._rejected_status()
        status.hms_errors = [SimpleNamespace(full_code="0300020000018012")]

        await self._run(db_session, status)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending"
            assert item.dispatch_attempts == 1

    @pytest.mark.asyncio
    async def test_a_printer_that_actually_starts_is_unaffected(self, db_session):
        """A stale HMS from a previous job must not kill a print that is running."""
        await self._run(db_session, self._rejected_status(state="RUNNING"))

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "printing"
            assert item.dispatch_attempts == 0


def _fault(full_code: str, severity: int = 1, description: str | None = None):
    """An HMSError stand-in with the fields the start-failure message reads."""
    return SimpleNamespace(full_code=full_code, severity=severity, description=description)


_SLICE_INCOMPLETE = "The slice file is incomplete."


class TestWatchdogStartFailed:
    """The printer answered the start with FAILED (#3886).

    An H3C refused a file with HMS 0502-4014 and went PREPARE -> FAILED
    between two polls. The watchdog never saw an active state, waited out the
    full window and put the item back to pending, so the same file would have
    been sent again. It now fails the item at once with the printer's text.
    """

    @staticmethod
    def _failed_status(subtask_id: str = "NEW_SUBTASK", faults=None):
        return SimpleNamespace(
            state="FAILED",
            subtask_id=subtask_id,
            gcode_file="/new.3mf",
            hms_errors=[_fault("05024014", description=_SLICE_INCOMPLETE)] if faults is None else faults,
        )

    @staticmethod
    async def _run(db_session, statuses, *, pre_state: str = "IDLE", pre_fault_codes=frozenset()):
        """Run the watchdog over ``statuses``; the last one repeats."""
        seq = itertools.chain(statuses, itertools.repeat(statuses[-1]))
        get_status = MagicMock(side_effect=lambda _pid: next(seq))
        client = MagicMock(last_start_refusal=None)
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
            patch(
                "backend.app.services.notification_service.notification_service.on_queue_job_failed",
                AsyncMock(),
            ) as notify,
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state=pre_state,
                pre_subtask_id="OLD_SUBTASK",
                pre_gcode_file="/old.3mf",
                timeout=0.3,
                phase_b_timeout=0.3,
                poll_interval=0.05,
                pre_fault_codes=pre_fault_codes,
            )
        return client, notify

    @pytest.mark.asyncio
    async def test_fails_on_the_first_attempt(self, db_session):
        await self._run(db_session, [self._failed_status()])

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed", "a file the printer refused must not be sent again"
            assert item.dispatch_attempts == 1
            assert item.completed_at is not None

    @pytest.mark.asyncio
    async def test_error_message_quotes_the_printer(self, db_session):
        await self._run(db_session, [self._failed_status()])

        async with db_session() as db:
            message = (await db.get(PrintQueueItem, 1)).error_message
        assert "HMS 0502-4014" in message
        assert _SLICE_INCOMPLETE in message
        assert "SD card" not in message

    @pytest.mark.asyncio
    async def test_a_fault_arriving_after_the_state_is_quoted(self, db_session):
        """FAILED can come one push before the fault that explains it."""
        statuses = [self._failed_status(faults=[]), self._failed_status()]
        await self._run(db_session, statuses)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed"
            assert "0502-4014" in item.error_message

    @pytest.mark.asyncio
    async def test_a_fault_from_an_earlier_job_is_not_quoted(self, db_session):
        old = _fault("0300400000020001", description="Old fault.")
        statuses = [self._failed_status(faults=[old, _fault("05024014", description=_SLICE_INCOMPLETE)])]
        await self._run(db_session, statuses, pre_fault_codes=frozenset({old.full_code}))

        async with db_session() as db:
            message = (await db.get(PrintQueueItem, 1)).error_message
        assert "0502-4014" in message
        assert "Old fault." not in message

    @pytest.mark.asyncio
    async def test_waits_past_an_old_fault_for_the_new_one(self, db_session):
        old = _fault("0300400000020001", description="Old fault.")
        statuses = [
            self._failed_status(faults=[old]),
            self._failed_status(faults=[old]),
            self._failed_status(faults=[old, _fault("05024014", description=_SLICE_INCOMPLETE)]),
        ]
        await self._run(db_session, statuses, pre_fault_codes=frozenset({old.full_code}))

        async with db_session() as db:
            message = (await db.get(PrintQueueItem, 1)).error_message
        assert "0502-4014" in message

    @pytest.mark.asyncio
    async def test_no_fault_after_the_wait_says_so(self, db_session):
        await self._run(db_session, [self._failed_status(faults=[])])

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed"
            assert "no error code" in item.error_message

    @pytest.mark.asyncio
    async def test_a_print_that_starts_during_the_wait_wins(self, db_session):
        statuses = [self._failed_status(faults=[]), _status("PREPARE", "NEW_SUBTASK")]
        await self._run(db_session, statuses)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "printing"
            assert (item.dispatch_attempts or 0) == 0

    @pytest.mark.asyncio
    async def test_a_rejected_command_keeps_its_own_message(self, db_session):
        """HMS 0500-0500-0001-0007 with FAILED is still the #2732 case."""
        from backend.app.services.bambu_mqtt import HMS_MQTT_VERIFY_FAILED

        await self._run(db_session, [self._failed_status(faults=[_fault(HMS_MQTT_VERIFY_FAILED)])])

        async with db_session() as db:
            assert "Developer Mode" in (await db.get(PrintQueueItem, 1)).error_message

    @pytest.mark.asyncio
    async def test_detected_after_the_subtask_advanced(self, db_session):
        """The file landed first (phase B), then the printer refused it."""
        statuses = [_status("IDLE", "NEW_SUBTASK"), _status("IDLE", "NEW_SUBTASK"), self._failed_status()]
        await self._run(db_session, statuses)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed"
            assert "0502-4014" in item.error_message

    @pytest.mark.asyncio
    async def test_detected_before_any_subtask_advance(self, db_session):
        """The printer can answer FAILED without echoing the new subtask_id."""
        status = self._failed_status(subtask_id="OLD_SUBTASK")
        status.gcode_file = "/old.3mf"
        client, _ = await self._run(db_session, [status])

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "failed"
            assert item.dispatch_attempts == 1
        client.force_reconnect_stale_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_the_forced_reconnect(self, db_session):
        """The printer answered; reconnecting would only add 0500_4003 (#1150)."""
        client, _ = await self._run(db_session, [self._failed_status(subtask_id="OLD_SUBTASK")])
        client.force_reconnect_stale_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_sent_print_is_forgotten(self, db_session):
        """A failed item must not vouch for the printer's next print."""
        from backend.app.services.print_scheduler import scheduler

        scheduler._sent_unstarted_print[1] = (42, None, None)
        try:
            await self._run(db_session, [self._failed_status()])
            assert 1 not in scheduler._sent_unstarted_print
        finally:
            scheduler._sent_unstarted_print.pop(1, None)

    @pytest.mark.asyncio
    async def test_notifies_with_the_refusal(self, db_session):
        _, notify = await self._run(db_session, [self._failed_status()])

        notify.assert_awaited_once()
        assert "refused" in notify.await_args.kwargs["reason"]

    @pytest.mark.asyncio
    async def test_a_failed_state_left_from_the_last_print_keeps_the_retry(self, db_session):
        """Already FAILED before the send and never anything else: that is the
        previous print's state, not an answer to this one."""
        await self._run(db_session, [self._failed_status(subtask_id="OLD_SUBTASK")], pre_state="FAILED")

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "pending"
            assert item.dispatch_attempts == 1

    @pytest.mark.asyncio
    async def test_failed_again_after_leaving_the_old_failure_counts(self, db_session):
        statuses = [_status("IDLE", "OLD_SUBTASK"), self._failed_status()]
        await self._run(db_session, statuses, pre_state="FAILED")

        async with db_session() as db:
            assert (await db.get(PrintQueueItem, 1)).status == "failed"

    @pytest.mark.asyncio
    async def test_a_print_that_starts_is_unaffected(self, db_session):
        statuses = [_status("PREPARE", "NEW_SUBTASK")]
        await self._run(db_session, statuses)

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
            assert item.status == "printing"
            assert (item.dispatch_attempts or 0) == 0


class TestStartFailureMessage:
    def test_stopping_faults_are_preferred(self):
        from backend.app.services.print_scheduler import _start_failure_message

        status = SimpleNamespace(
            hms_errors=[
                _fault("0300020000018012", severity=3, description="Chamber is hot."),
                _fault("05024014", severity=1, description=_SLICE_INCOMPLETE),
            ]
        )
        message = _start_failure_message(status)
        assert "0502-4014" in message
        assert "Chamber is hot." not in message

    def test_other_faults_are_quoted_when_none_stopped_the_task(self):
        from backend.app.services.print_scheduler import _start_failure_message

        status = SimpleNamespace(hms_errors=[_fault("0300020000018012", severity=2)])
        assert "HMS 0300-0200-0001-8012" in _start_failure_message(status)

    def test_the_verification_fault_is_not_quoted(self):
        from backend.app.services.bambu_mqtt import HMS_MQTT_VERIFY_FAILED
        from backend.app.services.print_scheduler import _start_failure_message

        status = SimpleNamespace(hms_errors=[_fault(HMS_MQTT_VERIFY_FAILED)])
        assert "0500-0500" not in _start_failure_message(status)

    def test_no_fault_code(self):
        from backend.app.services.print_scheduler import _start_failure_message

        message = _start_failure_message(SimpleNamespace(hms_errors=[]))
        assert "no error code" in message


def _drying_status(state: str, subtask_id: str | None = None, *, drying: dict[int, int] | None = None, **kw):
    """``_status`` plus the ``raw_data['ams']`` shape the drying probe reads.

    ``drying`` maps AMS unit id -> dry_time in minutes (0 = idle unit).
    """
    st = _status(state, subtask_id, **kw)
    st.raw_data = {"ams": [{"id": i, "dry_time": t} for i, t in (drying or {}).items()]}
    return st


class TestDryingAmsIds:
    """``_drying_ams_ids`` is a diagnostic read of firmware telemetry (#2758)."""

    def test_reports_units_with_time_remaining(self):
        from backend.app.services.print_scheduler import _drying_ams_ids

        assert _drying_ams_ids(_drying_status("IDLE", drying={0: 45, 1: 0, 128: 12})) == [0, 128]

    def test_no_raw_data_is_not_an_error(self):
        """Every watchdog poll calls this, including against the bare status
        objects other tests build, so a missing field must read as 'not drying'
        rather than raise inside the dispatch loop."""
        from backend.app.services.print_scheduler import _drying_ams_ids

        assert _drying_ams_ids(_status("IDLE")) == []
        assert _drying_ams_ids(SimpleNamespace(raw_data={})) == []

    def test_unparseable_entries_are_skipped_not_fatal(self):
        from backend.app.services.print_scheduler import _drying_ams_ids

        status = SimpleNamespace(raw_data={"ams": ["nonsense", {"id": 2, "dry_time": "20"}, {"dry_time": None}]})
        assert _drying_ams_ids(status) == [2]


class TestWatchdogNamesDryingAsTheObstacle:
    """#2758: an X2D with two AMS units drying accepted the file and never
    started. The watchdog waited out both phases three times, re-uploading the
    whole 3MF each lap, and closed with a message about the SD card — while the
    actual obstacle was on the printer's own screen the whole time.

    Detection only. Bambuddy does not stop the cycle: this hardware supports
    drying concurrently with an active print, so drying is not incompatible with
    printing, and it is not yet established whether the blocker is the drying or
    the power budget of an AMS drying without its external PSU.
    """

    @staticmethod
    async def _wedge_while_drying(db_session, *, drying: dict[int, int], item_id: int = 1):
        get_status = MagicMock(return_value=_drying_status("IDLE", "NEW_SUBTASK", gcode_file="/new.3mf", drying=drying))
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock()),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
            patch(
                "backend.app.services.notification_service.notification_service.on_queue_job_failed",
                AsyncMock(),
            ),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=item_id,
                printer_id=42,
                pre_state="IDLE",
                pre_subtask_id="OLD_SUBTASK",
                pre_gcode_file="/old.3mf",
                timeout=0.2,
                phase_b_timeout=0.2,
                poll_interval=0.05,
            )

    @pytest.mark.asyncio
    async def test_give_up_message_names_the_drying_units(self, db_session):
        for _ in range(DISPATCH_MAX_ATTEMPTS):
            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                item.status = "printing"
                await db.commit()
            await self._wedge_while_drying(db_session, drying={0: 45, 128: 12})

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
        assert item.status == "failed"
        assert "AMS 0, AMS 128" in item.error_message
        assert "were drying" in item.error_message
        # The old text sent the reporter to check the SD card. It must not be
        # what a drying-blocked dispatch says.
        assert "SD card" not in item.error_message

    @pytest.mark.asyncio
    async def test_single_unit_reads_naturally(self, db_session):
        for _ in range(DISPATCH_MAX_ATTEMPTS):
            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                item.status = "printing"
                await db.commit()
            await self._wedge_while_drying(db_session, drying={128: 30})

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
        assert "AMS 128 was drying" in item.error_message

    @pytest.mark.asyncio
    async def test_no_drying_keeps_the_original_message(self, db_session):
        """The generic advice is still right when drying had nothing to do with
        it — this must not become the answer to every stalled dispatch."""
        for _ in range(DISPATCH_MAX_ATTEMPTS):
            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                item.status = "printing"
                await db.commit()
            await self._wedge_while_drying(db_session, drying={0: 0})

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
        assert item.status == "failed"
        assert "SD card" in item.error_message
        assert "drying" not in item.error_message

    @pytest.mark.asyncio
    async def test_a_cycle_that_ends_mid_window_is_still_reported(self, db_session):
        """Latched, not level-tested. Drying finishing (or the user stopping it)
        part-way through the dispatch window must not erase the fact that it was
        what the printer was doing when it declined to start."""
        drying = _drying_status("IDLE", "NEW_SUBTASK", gcode_file="/new.3mf", drying={1: 5})
        finished = _drying_status("IDLE", "NEW_SUBTASK", gcode_file="/new.3mf", drying={1: 0})

        for _ in range(DISPATCH_MAX_ATTEMPTS):
            async with db_session() as db:
                item = await db.get(PrintQueueItem, 1)
                item.status = "printing"
                await db.commit()
            # Fresh per run: the first poll of each dispatch window sees the
            # cycle, every later poll sees it finished.
            get_status = MagicMock(side_effect=itertools.chain([drying], itertools.repeat(finished)))
            with (
                patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
                patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock()),
                patch("backend.app.services.print_scheduler.async_session", db_session),
                patch("backend.app.core.database.async_session", db_session),
                patch(
                    "backend.app.services.notification_service.notification_service.on_queue_job_failed",
                    AsyncMock(),
                ),
            ):
                await PrintScheduler._watchdog_print_start(
                    queue_item_id=1,
                    printer_id=42,
                    pre_state="IDLE",
                    pre_subtask_id="OLD_SUBTASK",
                    pre_gcode_file="/old.3mf",
                    timeout=0.2,
                    phase_b_timeout=0.2,
                    poll_interval=0.05,
                )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
        assert "AMS 1 was drying" in item.error_message

    @pytest.mark.asyncio
    async def test_drying_does_not_make_a_successful_start_fail(self, db_session):
        """Drying is not an error condition. A printer that starts the job while
        an AMS dries — which this hardware supports — must be left alone."""
        get_status = MagicMock(return_value=_drying_status("RUNNING", "NEW_SUBTASK", drying={0: 45}))
        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="IDLE",
                pre_subtask_id="OLD_SUBTASK",
                timeout=0.3,
                poll_interval=0.05,
            )

        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
        assert item.status == "printing"
        assert (item.dispatch_attempts or 0) == 0


class TestARefusedStart:
    """FW-C1: the printer answered the start with a refusal. Nothing will
    start, and the command was not lost: no full wait, no reconnect."""

    @pytest.mark.asyncio
    async def test_reverts_at_once_without_a_reconnect(self, db_session):
        get_status = MagicMock(return_value=_status("FINISH", "OLD_SUBTASK", gcode_file="/old.3mf"))
        client = MagicMock(last_start_refusal=("FAIL", "file not found"))

        with (
            patch("backend.app.services.print_scheduler.printer_manager.get_status", get_status),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
        ):
            await PrintScheduler._watchdog_print_start(
                queue_item_id=1,
                printer_id=42,
                pre_state="FINISH",
                pre_subtask_id="OLD_SUBTASK",
                pre_gcode_file="/old.3mf",
                timeout=30,
                poll_interval=0.05,
            )

        client.force_reconnect_stale_session.assert_not_called()
        async with db_session() as db:
            assert (await db.get(PrintQueueItem, 1)).status == "pending"


class TestARefusalDuringSetup:
    """The printer took the job, began PREPARE and then refused the file (#3886).

    Seen on an H3C with HMS 0502-4014, FAILED about 3 s after the send:
    - right after another print, the first poll landed in PREPARE, the watchdog
      took that as the start and returned, and the item stayed at 'printing';
    - with the printer still FAILED from the previous job, PREPARE fell between
      two polls, the watchdog never saw it leave FAILED, and after 270 s the
      item went back to 'pending' to be sent again.
    """

    @staticmethod
    def _st(state: str, faults=None, subtask_id: str = "NEW_SUBTASK"):
        return SimpleNamespace(state=state, subtask_id=subtask_id, gcode_file="/new.3mf", hms_errors=faults or [])

    @classmethod
    def _refused(cls):
        return cls._st("FAILED", faults=[_fault("05024014", description=_SLICE_INCOMPLETE)])

    @staticmethod
    async def _run(
        db_session,
        statuses,
        *,
        seen=(),
        pre_state: str = "FINISH",
        print_error=None,
        stopped=(),
        stop_at=None,
        stop_sent_at=None,
        completion_triggered=True,
        sent=None,
        **watchdog_kw,
    ):
        """Run the watchdog over ``statuses`` (the last one repeats). ``seen`` is
        what the MQTT client logged since the send; ``stopped`` printers had a
        stop sent before it, ``stop_at`` is the poll at which the user presses
        Stop in Bambuddy, ``stop_sent_at`` when a stop was sent (time.monotonic()).
        ``completion_triggered`` is the client's flag as the
        watchdog starts (False after a restart); ``sent`` the scheduler's
        record of the send (_sent_unstarted_print)."""
        import time

        from backend.app.services.print_scheduler import scheduler

        stop_times = {pid: time.monotonic() - 60 for pid in stopped}
        if stop_sent_at is not None:
            stop_times[42] = stop_sent_at
        polls = itertools.count()

        def get_status(_pid):
            i = next(polls)
            if stop_at is not None and i >= stop_at and 42 not in stop_times:
                stop_times[42] = time.monotonic()
            return statuses[min(i, len(statuses) - 1)]

        client = MagicMock(
            last_start_refusal=None,
            states_since_start=list(seen),
            last_print_error=print_error,
            _completion_triggered=completion_triggered,
        )
        if sent is not None:
            scheduler._sent_unstarted_print[1] = sent
        acked = AsyncMock()
        with (
            patch(
                "backend.app.services.print_scheduler.printer_manager.get_status",
                MagicMock(side_effect=get_status),
            ),
            patch("backend.app.services.print_scheduler.printer_manager.get_client", MagicMock(return_value=client)),
            patch("backend.app.services.print_scheduler.async_session", db_session),
            patch("backend.app.core.database.async_session", db_session),
            patch("backend.app.services.print_scheduler.ws_manager.send_queue_item_acked", acked),
            patch("backend.app.main._user_stop_sent_at", stop_times),
            patch(
                "backend.app.services.notification_service.notification_service.on_queue_job_failed",
                AsyncMock(),
            ) as notify,
        ):
            try:
                await PrintScheduler._watchdog_print_start(
                    queue_item_id=1,
                    printer_id=42,
                    pre_state=pre_state,
                    pre_subtask_id="OLD_SUBTASK",
                    pre_gcode_file="/old.3mf",
                    timeout=0.3,
                    phase_b_timeout=0.3,
                    poll_interval=0.05,
                    **watchdog_kw,
                )
            finally:
                if sent is None:
                    scheduler._sent_unstarted_print.pop(1, None)
        async with db_session() as db:
            item = await db.get(PrintQueueItem, 1)
        return item, acked, notify

    @pytest.mark.asyncio
    async def test_a_poll_in_prepare_then_failed_fails_the_item(self, db_session):
        item, acked, notify = await self._run(db_session, [self._st("PREPARE"), self._refused()])

        assert item.status == "failed", "PREPARE is not a start: the printer can still refuse the file"
        assert item.dispatch_attempts == 1
        assert "0502-4014" in item.error_message
        acked.assert_awaited_once()
        notify.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_prepare_between_two_polls_still_counts(self, db_session):
        """Printer FAILED before the send; no poll saw it leave FAILED."""
        item, _, _ = await self._run(db_session, [self._refused()], seen=["PREPARE", "FAILED"], pre_state="FAILED")

        assert item.status == "failed", "a refused file must not go back to pending to be sent again"
        assert "0502-4014" in item.error_message

    @pytest.mark.asyncio
    async def test_a_failed_left_from_the_previous_job_is_still_not_a_refusal(self, db_session):
        """Nothing since the send: the FAILED is the old job's (#3886 rule kept)."""
        item, _, _ = await self._run(db_session, [self._refused()], seen=[], pre_state="FAILED")

        assert item.status != "failed"

    @pytest.mark.asyncio
    async def test_a_long_setup_is_left_printing(self, db_session):
        """Heating and calibration can outlast the window: acked, never reverted."""
        item, acked, notify = await self._run(db_session, [self._st("PREPARE")])

        assert item.status == "printing"
        assert item.dispatch_attempts in (0, None)
        acked.assert_awaited_once()
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_prepare_then_running_is_a_start(self, db_session):
        item, acked, notify = await self._run(db_session, [self._st("PREPARE"), self._st("RUNNING")])

        assert item.status == "printing"
        acked.assert_awaited_once()
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_print_that_ran_and_failed_is_left_to_completion(self, db_session):
        """RUNNING between polls, then FAILED: an ordinary failed print, not a refusal."""
        item, _, notify = await self._run(db_session, [self._refused()], seen=["PREPARE", "RUNNING", "FAILED"])

        assert item.status == "printing", "the completion handler closes a print that ran"
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refusal_reporting_the_cancel_code_still_fails(self, db_session):
        """Seen on the H3C: a refusal right after a stop reports print_error
        0300_400C ("The task was canceled"); the code does not tell them apart."""
        item, _, _ = await self._run(db_session, [self._st("PREPARE"), self._refused()], print_error=0x0300400C)

        assert item.status == "failed"

    @pytest.mark.asyncio
    async def test_a_stop_pressed_after_the_refusal_does_not_hide_it(self, db_session):
        """Bambuddy's HMS dialog offers Stop for 0502-4014; pressing it after the
        printer refused must not turn the refusal into a cancel."""
        # FAILED first, its fault one push later; Stop lands while waiting for it.
        statuses = [self._st("PREPARE"), self._st("FAILED"), self._refused()]
        item, _, _ = await self._run(db_session, statuses, stop_at=2)

        assert item.status == "failed"

    @pytest.mark.asyncio
    async def test_a_prepare_seen_only_in_the_log_counts_after_the_file_landed(self, db_session):
        """Phase B, printer FAILED before the send; PREPARE fell between polls."""
        statuses = [self._st("FAILED", subtask_id="NEW_SUBTASK"), self._refused()]
        item, _, _ = await self._run(db_session, statuses, seen=["IDLE", "PREPARE", "FAILED"], pre_state="FAILED")

        assert item.status == "failed"

    @pytest.mark.asyncio
    async def test_a_stale_rejected_command_hms_does_not_fail_a_job_that_prepared(self, db_session):
        """An H3C stopped during setup goes to IDLE; an old 0500-0500-0001-0007
        must not fail a job the printer had taken."""
        from backend.app.services.bambu_mqtt import HMS_MQTT_VERIFY_FAILED

        stale = [SimpleNamespace(full_code=HMS_MQTT_VERIFY_FAILED, severity=1, description=None)]
        item, _, notify = await self._run(db_session, [self._st("PREPARE"), self._st("IDLE", faults=stale)])

        assert item.status == "printing"
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_stop_from_bambuddy_during_setup_is_not_a_refusal(self, db_session):
        """On printers whose stop during setup ends in FAILED (an H3C goes to IDLE)."""
        item, _, notify = await self._run(db_session, [self._st("PREPARE"), self._st("FAILED")], stop_at=1)

        assert item.status == "printing"
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_stop_mark_left_from_an_earlier_job_does_not_hide_a_refusal(self, db_session):
        """Seen on the H3C: a Stop during the last job's setup left the mark set."""
        item, _, _ = await self._run(db_session, [self._st("PREPARE"), self._refused()], stopped={42})

        assert item.status == "failed"

    @pytest.mark.asyncio
    async def test_already_failed_then_a_poll_in_prepare(self, db_session):
        """FAILED before the send, then seen preparing: the next FAILED is this job's."""
        item, _, _ = await self._run(db_session, [self._st("PREPARE"), self._refused()], pre_state="FAILED")

        assert item.status == "failed"

    @pytest.mark.asyncio
    async def test_prepare_after_the_file_landed_is_watched_too(self, db_session):
        """Phase B: subtask advanced at IDLE, then PREPARE, then the refusal."""
        statuses = [self._st("IDLE"), self._st("PREPARE"), self._refused()]
        item, _, _ = await self._run(db_session, statuses, pre_state="IDLE")

        assert item.status == "failed"


class TestSetupFailureOwnership:
    """Review of #3886: who withdraws and who closes a PREPARE -> FAILED.

    The send registers a print user and an expected print for the job
    (_sent_unstarted_print). A refusal must withdraw both, or the next print
    on the printer is credited to the failed job. A PREPARE -> FAILED has one
    owner: print completion (#1111) when its flag says it will fire, as after
    a restart, otherwise the watchdog.
    """

    _st = staticmethod(TestARefusalDuringSetup._st)
    _refused = TestARefusalDuringSetup._refused

    async def _run(self, db_session, statuses, **kw):
        clear_user = MagicMock()
        unregister = MagicMock()
        with (
            patch("backend.app.services.print_scheduler.printer_manager.clear_current_print_user_for_item", clear_user),
            patch("backend.app.main.unregister_expected_print", unregister),
        ):
            item, acked, notify = await TestARefusalDuringSetup._run(
                db_session, statuses, sent=(42, "/new.3mf", 7), **kw
            )
        return item, notify, clear_user, unregister

    @pytest.fixture(autouse=True)
    def _forget_the_send(self):
        from backend.app.services.print_scheduler import scheduler

        yield
        scheduler._sent_unstarted_print.pop(1, None)

    @pytest.mark.asyncio
    async def test_a_refusal_after_prepare_withdraws_the_print_user_and_the_expected_print(self, db_session):
        from backend.app.services.print_scheduler import scheduler

        item, _, clear_user, unregister = await self._run(db_session, [self._st("PREPARE"), self._refused()])

        assert item.status == "failed"
        clear_user.assert_called_once_with(42, 1)
        unregister.assert_called_once_with(42, "/new.3mf", 7)
        assert 1 not in scheduler._sent_unstarted_print

    @pytest.mark.asyncio
    async def test_a_print_that_runs_keeps_both(self, db_session):
        from backend.app.services.print_scheduler import scheduler

        item, _, clear_user, unregister = await self._run(db_session, [self._st("PREPARE"), self._st("RUNNING")])

        assert item.status == "printing"
        clear_user.assert_not_called()
        unregister.assert_not_called()
        assert 1 not in scheduler._sent_unstarted_print, "nothing is left to withdraw once it runs"

    @pytest.mark.asyncio
    async def test_a_job_still_preparing_when_the_window_closes_keeps_both(self, db_session):
        from backend.app.services.print_scheduler import scheduler

        item, _, clear_user, unregister = await self._run(db_session, [self._st("PREPARE")])

        assert item.status == "printing"
        clear_user.assert_not_called()
        unregister.assert_not_called()
        assert 1 not in scheduler._sent_unstarted_print

    @pytest.mark.asyncio
    async def test_after_a_restart_completion_closes_a_setup_failure(self, db_session):
        """_completion_triggered is False: completion fires on PREPARE -> FAILED
        and closes the row with auto-off and the queue notification. The
        watchdog leaves the row and the print user to it."""
        item, notify, clear_user, unregister = await self._run(
            db_session, [self._st("PREPARE"), self._refused()], completion_triggered=False
        )

        assert item.status == "printing", "the row is completion's to close"
        notify.assert_not_awaited()
        clear_user.assert_not_called()
        unregister.assert_called_once_with(42, "/new.3mf", 7)

    @pytest.mark.asyncio
    async def test_after_a_restart_a_prepare_between_two_polls_is_completion_s_too(self, db_session):
        item, notify, _, unregister = await self._run(
            db_session, [self._refused()], seen=["PREPARE", "FAILED"], pre_state="FAILED", completion_triggered=False
        )

        assert item.status == "printing"
        notify.assert_not_awaited()
        unregister.assert_called_once()

    @pytest.mark.asyncio
    async def test_after_a_finished_print_the_watchdog_closes_it(self, db_session):
        """_completion_triggered is True: completion does not fire, so the
        watchdog fails the row as before."""
        item, notify, clear_user, _ = await self._run(
            db_session, [self._st("PREPARE"), self._refused()], completion_triggered=True
        )

        assert item.status == "failed"
        notify.assert_awaited_once()
        clear_user.assert_called_once_with(42, 1)

    @pytest.mark.asyncio
    async def test_after_a_restart_a_failed_not_from_setup_is_still_the_watchdog_s(self, db_session):
        """Completion fires only for a FAILED straight after PREPARE/SLICING."""
        item, notify, _, _ = await self._run(
            db_session, [self._refused()], seen=["IDLE", "FAILED"], pre_state="FINISH", completion_triggered=False
        )

        assert item.status == "failed"
        notify.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_completion_flag_is_the_one_from_before_the_send(self, db_session):
        """A FAILED in answer sets the client's flag before the watchdog may
        read it; the dispatch passes the value from just before the send."""
        item, notify, _, unregister = await self._run(
            db_session, [self._st("PREPARE"), self._refused()], completion_triggered=True, completion_pending=True
        )

        assert item.status == "printing", "the row is completion's to close"
        notify.assert_not_awaited()
        unregister.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_stop_during_setup_withdraws_the_expected_print_and_the_print_user(self, db_session):
        from backend.app.services.print_scheduler import scheduler

        item, notify, clear_user, unregister = await self._run(
            db_session, [self._st("PREPARE"), self._st("FAILED")], stop_at=1
        )

        assert item.status == "printing", "the stop's own handling cancels it"
        notify.assert_not_awaited()
        clear_user.assert_called_once_with(42, 1)
        unregister.assert_called_once_with(42, "/new.3mf", 7)
        assert 1 not in scheduler._sent_unstarted_print


    @pytest.mark.asyncio
    async def test_after_a_restart_a_stop_during_setup_leaves_the_print_user_to_completion(self, db_session):
        """Completion closes the stopped job's PREPARE -> FAILED (as a cancel,
        from the stop mark) and reads the print user for the print log, so the
        watchdog withdraws only the expected print."""
        from backend.app.services.print_scheduler import scheduler

        item, notify, clear_user, unregister = await self._run(
            db_session, [self._st("PREPARE"), self._st("FAILED")], stop_at=1, completion_triggered=False
        )

        assert item.status == "printing", "the stop's own handling cancels it"
        notify.assert_not_awaited()
        clear_user.assert_not_called()
        unregister.assert_called_once_with(42, "/new.3mf", 7)
        assert 1 not in scheduler._sent_unstarted_print


class TestAStopDuringSetupAgainstCompletion:
    """Review of #3886: completion discards the stop mark before it sets the
    row to cancelled. The watchdog reads when the stop was sent instead."""

    @pytest.mark.asyncio
    async def test_a_stop_whose_mark_completion_already_discarded_is_still_not_a_refusal(self, db_session):
        st = TestARefusalDuringSetup._st
        # The mark set is empty throughout, as after completion discarded it.
        with patch("backend.app.main._user_stopped_printers", set()):
            item, _, notify = await TestARefusalDuringSetup._run(db_session, [st("PREPARE"), st("FAILED")], stop_at=1)

        assert item.status == "printing", "the stop's own handling cancels it"
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_stop_sent_before_this_print_does_not_hide_its_refusal(self, db_session):
        item, _, _ = await TestARefusalDuringSetup._run(
            db_session,
            [TestARefusalDuringSetup._st("PREPARE"), TestARefusalDuringSetup._refused()],
            stopped={42},
        )

        assert item.status == "failed"

    @pytest.mark.asyncio
    async def test_a_stop_sent_between_the_send_and_the_watchdog_start_is_this_job_s(self, db_session):
        """The watchdog task starts a moment after the print command. A stop
        sent in that moment is still a stop of this job, not a refusal: the
        watchdog compares with the send time it is given, not its own start."""
        import time

        sent_at = time.monotonic() - 10
        item, _, notify = await TestARefusalDuringSetup._run(
            db_session,
            [TestARefusalDuringSetup._st("PREPARE"), TestARefusalDuringSetup._st("FAILED")],
            stop_sent_at=sent_at + 5,
            sent_at=sent_at,
        )

        assert item.status == "printing", "the stop's own handling cancels it"
        notify.assert_not_awaited()

    def test_marking_a_stop_records_when_it_was_sent(self):
        import time

        from backend.app import main

        before = time.monotonic()
        with patch.object(main, "_user_stop_sent_at", {}), patch.object(main, "_user_stopped_printers", set()):
            main.mark_printer_stopped_by_user(42)
            stopped_at = main.user_stop_sent_at(42)
            # Completion discards the mark, not the time.
            main._user_stopped_printers.discard(42)
            assert main.user_stop_sent_at(42) == stopped_at
        assert stopped_at is not None and stopped_at >= before


class TestStatesSinceStart:
    """The MQTT client keeps every state since the last start it sent (#3886)."""

    @staticmethod
    def _client():
        from backend.app.services.bambu_mqtt import BambuMQTTClient

        return BambuMQTTClient(ip_address="192.0.2.1", serial_number="TEST3886", access_code="12345678")

    def test_records_each_change_once(self):
        client = self._client()
        for state in ("FINISH", "PREPARE", "PREPARE", "FAILED", "FAILED"):
            client._process_message({"print": {"gcode_state": state}})

        assert client.states_since_start == ["FINISH", "PREPARE", "FAILED"]

    def test_cleared_when_the_next_start_is_sent(self):
        client = self._client()
        client._process_message({"print": {"gcode_state": "FAILED"}})
        client._client = MagicMock()
        client.state.connected = True

        client.start_print("next.3mf")

        assert client.states_since_start == []

    def test_bounded(self):
        client = self._client()
        for i in range(100):
            client._process_message({"print": {"gcode_state": "PREPARE" if i % 2 else "FAILED"}})

        assert len(client.states_since_start) == 32
