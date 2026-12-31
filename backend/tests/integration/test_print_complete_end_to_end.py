"""A queued print's completion, end to end on the database.

The archive row, the print log entry, the queue item and the wallet charge are
what the rest of Bambuddy reads afterwards (archives page, statistics, project
totals, the cost centre's budget). Each was only pinned through mocks of the
function that writes it; here ``on_print_complete`` runs against real rows and
only the outside world (websocket, MQTT relay, notifications, plugs, the
printer's SD card) is mocked; the printer manager knows no printer.
"""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app import main as main_module
from backend.app.models.archive import PrintArchive
from backend.app.models.finance import CostCenter, WalletTransaction
from backend.app.models.print_log import PrintLogEntry
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.app.services.bambu_ftp import DeleteResult

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

RUN = "run-end-to-end"


@pytest.fixture(autouse=True)
def _clean():
    """The completion marks the printer as awaiting a plate clear on the real
    printer manager; the next test on this worker must not inherit that."""
    from backend.app.services.printer_manager import printer_manager

    main_module._active_prints.clear()
    yield
    main_module._active_prints.clear()
    printer_manager._awaiting_plate_clear.clear()


@pytest.fixture(autouse=True)
async def _no_finish_photo(db_session):
    """The finish photo would open the printer's camera."""
    db_session.add(Settings(key="capture_finish_photo", value="false"))
    await db_session.commit()


@pytest.fixture
async def queued_print(db_session, printer_factory):
    printer = await printer_factory(name="P")
    db_session.add(Settings(key="billing_enabled", value="true"))
    user = User(username="payer", password_hash="x", is_active=True)
    center = CostCenter(name="Lab", is_active=True, is_private=False)
    db_session.add_all([user, center])
    await db_session.flush()
    archive = PrintArchive(
        printer_id=printer.id,
        filename="part.3mf",
        print_name="part",
        file_path="archives/test/part.3mf",
        file_size=1,
        status="printing",
        started_at=datetime(2026, 10, 19, 8, 0),
        cost=5.0,
        created_by_id=user.id,
        billing_run_id=RUN,
    )
    db_session.add(archive)
    await db_session.flush()
    item = PrintQueueItem(
        printer_id=printer.id,
        archive_id=archive.id,
        status="printing",
        position=1,
        created_by_id=user.id,
        cost_center_id=center.id,
        estimated_cost=5.0,
        billing_run_id=RUN,
    )
    db_session.add(item)
    await db_session.commit()
    main_module._active_prints[(printer.id, "part.3mf")] = archive.id
    return {"printer": printer.id, "user": user.id, "center": center.id, "archive": archive.id, "item": item.id}


async def _complete(
    test_engine,
    printer_id: int,
    status: str,
    name: str = "part",
    extra: dict | None = None,
    ws_manager: MagicMock | None = None,
):
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    tasks_before = set(asyncio.all_tasks())
    with (
        patch("backend.app.main.async_session", maker),
        patch("backend.app.core.database.async_session", maker),
        patch("backend.app.main.ws_manager", ws_manager or MagicMock()) as ws,
        patch("backend.app.main.mqtt_relay") as relay,
        patch("backend.app.main.notification_service") as notif,
        patch("backend.app.main.smart_plug_manager") as plug,
        patch("backend.app.services.spoolman_tracking.async_session", maker),
        # The SD-card cleanup of the uploaded file
        patch("backend.app.services.bambu_ftp.delete_file_async", AsyncMock(return_value=DeleteResult.DELETED)),
        patch("backend.app.services.bambu_ftp.list_files_async", AsyncMock(return_value=[])),
    ):
        ws.send_print_complete = AsyncMock()
        ws.send_archive_updated = AsyncMock()
        ws.send_run_completed = AsyncMock()
        ws.broadcast = AsyncMock()
        relay.on_print_complete = AsyncMock()
        notif.on_print_complete = AsyncMock()
        plug.on_print_complete = AsyncMock()
        await main_module.on_print_complete(
            printer_id,
            {
                "status": status,
                "filename": f"{name}.gcode",
                "subtask_name": name,
                "timelapse_was_active": False,
                **(extra or {}),
            },
        )
        spawned = asyncio.all_tasks() - tasks_before
        if spawned:
            _done, pending = await asyncio.wait(spawned, timeout=10)
            # Left running, they would carry on into the next test unpatched
            assert not pending, f"background work still running: {pending}"
    return notif


async def _rows(db_session, archive_id: int, item_id: int):
    db_session.expire_all()
    archive = await db_session.get(PrintArchive, archive_id)
    item = await db_session.get(PrintQueueItem, item_id)
    logs = (await db_session.scalars(select(PrintLogEntry).where(PrintLogEntry.archive_id == archive_id))).all()
    charges = (
        await db_session.scalars(select(WalletTransaction).where(WalletTransaction.transaction_type == "print_charge"))
    ).all()
    return archive, item, logs, charges


async def test_a_completed_print(test_engine, db_session, queued_print):
    await _complete(test_engine, queued_print["printer"], "completed")

    archive, item, logs, charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert archive.status == "completed"
    assert item.status == "completed"
    assert [(log.status, log.duration_unmeasured) for log in logs] == [("completed", None)]
    assert len(charges) == 1
    charge = charges[0]
    assert (charge.user_id, charge.cost_center_id, charge.print_queue_id, charge.print_run_id) == (
        queued_print["user"],
        queued_print["center"],
        queued_print["item"],
        RUN,
    )
    assert abs(charge.amount) == pytest.approx(5.0)


async def test_the_run_that_ended_is_named_to_clients(test_engine, db_session, queued_print):
    """#3578: a client matches the run's photos by this id, not by the printer's clock."""
    ws = MagicMock()
    await _complete(test_engine, queued_print["printer"], "completed", ws_manager=ws)

    _archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    ws.send_run_completed.assert_awaited_once_with(
        queued_print["printer"], queued_print["archive"], logs[0].id, None, set()
    )


async def test_with_auth_on_only_the_runs_readers_are_told(test_engine, db_session, queued_print):
    from backend.app.models.group import Group

    db_session.add(Settings(key="auth_enabled", value="true"))
    payer = await db_session.get(User, queued_print["user"])
    payer.groups = [Group(name="readers", permissions=["archives:read_own"])]
    await db_session.commit()
    ws = MagicMock()
    await _complete(test_engine, queued_print["printer"], "completed", ws_manager=ws)

    assert ws.send_run_completed.await_args.args[3] == {queued_print["user"]}


@pytest.mark.parametrize(
    ("owner_kind", "expected"),
    [
        ("reads_own", {"owner", "manager"}),
        ("cannot_read", {"manager"}),
        ("inactive", {"manager"}),
        (None, {"manager"}),
    ],
)
async def test_a_runs_readers_are_who_the_print_log_shows_it_to(db_session, owner_kind, expected):
    """Its owner if they may read their own, and anyone who may read everyone's."""
    from backend.app.models.group import Group

    db_session.add(Settings(key="auth_enabled", value="true"))
    staff = Group(name="staff", permissions=["archives:read_all"])
    others = Group(name="others", permissions=["archives:read_own"])
    blind = Group(name="blind", permissions=["queue:create"])
    owner = User(
        username="owner",
        password_hash="x",
        role="user",
        groups=[blind if owner_kind == "cannot_read" else others],
        is_active=owner_kind != "inactive",
    )
    manager = User(username="manager", password_hash="x", role="user", groups=[staff])
    bystander = User(username="bystander", password_hash="x", role="user", groups=[others])
    gone = User(username="gone", password_hash="x", role="user", groups=[staff], is_active=False)
    db_session.add_all([staff, others, blind, owner, manager, bystander, gone])
    await db_session.commit()
    ids = {"owner": owner.id, "manager": manager.id}

    readers = await main_module._run_readers(db_session, owner.id if owner_kind else None)

    assert readers == {ids[name] for name in expected}


async def test_with_auth_off_everyone_on_the_printer_is_told(db_session):
    assert await main_module._run_readers(db_session, None) is None


async def _announce(test_engine, run_id: int, printer_id: int) -> MagicMock:
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    ws = MagicMock()
    ws.send_run_completed = AsyncMock()
    with patch("backend.app.main.async_session", maker), patch("backend.app.main.ws_manager", ws):
        await main_module._announce_run_completed(run_id, printer_id)
    return ws


async def _reprint(db_session, printer_factory, *, deleted: bool = False):
    """An archive of one user's file, printed again by another."""
    from backend.app.models.group import Group

    printer = await printer_factory(name="R")
    db_session.add(Settings(key="auth_enabled", value="true"))
    own = Group(name="own", permissions=["archives:read_own"])
    uploader = User(username="uploader", password_hash="x", role="user", groups=[own])
    reprinter = User(username="reprinter", password_hash="x", role="user", groups=[own])
    db_session.add_all([own, uploader, reprinter])
    await db_session.flush()
    archive = PrintArchive(
        printer_id=printer.id,
        filename="part.3mf",
        print_name="part",
        file_path="archives/test/part.3mf",
        file_size=1,
        status="completed",
        created_by_id=uploader.id,
        deleted_at=datetime(2026, 11, 1) if deleted else None,
    )
    db_session.add(archive)
    await db_session.flush()
    run = PrintLogEntry(archive_id=archive.id, printer_id=printer.id, status="completed", created_by_id=reprinter.id)
    db_session.add(run)
    await db_session.commit()
    return printer.id, archive.id, run.id, uploader.id


async def test_the_runs_readers_are_the_archive_owners_as_its_runs_route(test_engine, db_session, printer_factory):
    """GET /archives/{id}/runs checks the archive's owner, not the run's: who is told can load it."""
    printer_id, archive_id, run_id, uploader_id = await _reprint(db_session, printer_factory)

    ws = await _announce(test_engine, run_id, printer_id)

    ws.send_run_completed.assert_awaited_once_with(printer_id, archive_id, run_id, {uploader_id}, set())


async def test_no_run_is_named_on_an_archive_in_the_trash(test_engine, db_session, printer_factory):
    printer_id, _archive_id, run_id, _uploader_id = await _reprint(db_session, printer_factory, deleted=True)

    ws = await _announce(test_engine, run_id, printer_id)

    ws.send_run_completed.assert_not_awaited()


async def test_a_runs_reader_keys_are_the_keys_that_may_read_it(db_session):
    """As /archives/{id}/runs admits a key: it reads status, may be used, and
    acts as an owner who is a reader, or has no owner and reads everything."""
    from backend.app.models.api_key import APIKey

    reader = User(username="reader", password_hash="x", role="user")
    other = User(username="other", password_hash="x", role="user")
    db_session.add_all([reader, other])
    await db_session.flush()

    def key(name: str, **fields) -> APIKey:
        return APIKey(name=name, key_hash="x", key_prefix=f"bb_{name}", **fields)

    keys = {
        "legacy": key("legacy"),
        "legacy_blind": key("legacy_blind", can_read_status=False),
        "readers": key("readers", user_id=reader.id),
        "others": key("others", user_id=other.id),
        "disabled": key("disabled", user_id=reader.id, enabled=False),
        "expired": key("expired", user_id=reader.id, expires_at=datetime(2020, 1, 1)),
    }
    db_session.add_all(keys.values())
    await db_session.commit()

    told = await main_module._run_reader_keys(db_session, {reader.id})

    assert told == {keys["legacy"].id, keys["readers"].id}


async def test_no_run_is_named_when_the_archive_was_deleted_while_printing(test_engine, db_session, queued_print):
    archive = await db_session.get(PrintArchive, queued_print["archive"])
    await db_session.delete(archive)
    await db_session.commit()
    ws = MagicMock()
    await _complete(test_engine, queued_print["printer"], "completed", ws_manager=ws)

    ws.send_run_completed.assert_not_awaited()


async def test_a_completion_reconciled_at_reconnect_has_no_actual_duration(test_engine, db_session, queued_print):
    """DB-C9: the printer was offline and the print ended at some unknown time;
    the reconnect closes it now, so now minus its start is not its duration."""
    notif = await _complete(test_engine, queued_print["printer"], "aborted", extra={"_reconciled": True})

    archive_data = notif.on_print_complete.await_args.kwargs["archive_data"]
    assert archive_data["actual_time_seconds"] is None


async def test_completion_stops_the_start_estimate_before_writing_the_cost(test_engine, db_session, queued_print):
    """COST-4: the background estimate must not outlive the real cost."""
    with patch("backend.app.main._settle_archive_cost_estimate", new_callable=AsyncMock) as settle:
        await _complete(test_engine, queued_print["printer"], "completed")

    settle.assert_awaited_once_with(queued_print["printer"], queued_print["archive"])


async def test_a_failed_print(test_engine, db_session, queued_print):
    await _complete(test_engine, queued_print["printer"], "failed")

    archive, item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert archive.status == "failed"
    assert item.status == "failed"
    assert [log.status for log in logs] == ["failed"]


async def test_a_second_completion_charges_nothing_more(test_engine, db_session, queued_print):
    """A duplicate completion callback (reconnect replay) is idempotent."""
    await _complete(test_engine, queued_print["printer"], "completed")
    main_module._active_prints[(queued_print["printer"], "part.3mf")] = queued_print["archive"]
    await _complete(test_engine, queued_print["printer"], "completed")

    _archive, _item, _logs, charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert len(charges) == 1


async def test_a_duplicate_completion_logs_the_run_once(test_engine, db_session, queued_print):
    await _complete(test_engine, queued_print["printer"], "completed")
    main_module._active_prints[(queued_print["printer"], "part.3mf")] = queued_print["archive"]
    await _complete(test_engine, queued_print["printer"], "completed")

    _archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert [(log.status, log.queue_item_id) for log in logs] == [("completed", queued_print["item"])]


async def test_a_completion_takes_its_own_reason(test_engine, db_session, queued_print):
    """A reprint that completes carries no reason of an earlier run."""
    archive = await db_session.get(PrintArchive, queued_print["archive"])
    archive.failure_reason = "spaghetti"
    await db_session.commit()

    await _complete(test_engine, queued_print["printer"], "completed")

    archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert (archive.status, archive.failure_reason) == ("completed", None)
    assert [(log.status, log.failure_reason) for log in logs] == [("completed", None)]


class TestAStopWhileThePrinterIsOffline:
    """The stop could not reach the printer, so no completion may ever come (#2603)."""

    async def _stop(self, async_client, queued_print):
        with (
            patch("backend.app.services.print_control.stop_print_by_user", return_value=False),
            patch("backend.app.api.routes.print_queue.ws_manager") as ws,
        ):
            ws.send_archive_updated = AsyncMock()
            response = await async_client.post(f"/api/v1/queue/{queued_print['item']}/stop")
        assert response.status_code == 200, response.text
        return ws

    async def test_logs_the_run_as_cancelled_and_tells_the_archives_page(self, async_client, db_session, queued_print):
        ws = await self._stop(async_client, queued_print)

        archive, item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
        assert (archive.status, archive.failure_reason) == ("cancelled", "userCancelled")
        assert item.status == "cancelled"
        assert [(log.status, log.failure_reason, log.queue_item_id) for log in logs] == [
            ("cancelled", "userCancelled", queued_print["item"])
        ]
        assert ws.send_archive_updated.await_args.args[0] == {"id": queued_print["archive"], "status": "cancelled"}

    async def test_frees_the_budget_held_for_the_print(self, async_client, db_session, queued_print):
        """QS/I5: no completion will come to release it, which left the cost
        centre's budget reserved until Bambuddy restarted."""
        from backend.app.models.finance import BudgetReservation

        hold = BudgetReservation(
            cost_center_id=queued_print["center"], amount=5.0, source_type="print_queue", source_id=queued_print["item"]
        )
        db_session.add(hold)
        await db_session.commit()

        await self._stop(async_client, queued_print)

        await db_session.refresh(hold)
        assert hold.status == "released"

    async def test_a_stop_that_reached_the_printer_leaves_it_to_the_print_s_end(
        self, async_client, db_session, queued_print
    ):
        """The print's end charges the run and releases the hold itself."""
        from backend.app.models.finance import BudgetReservation

        hold = BudgetReservation(
            cost_center_id=queued_print["center"], amount=5.0, source_type="print_queue", source_id=queued_print["item"]
        )
        db_session.add(hold)
        await db_session.commit()

        with (
            patch("backend.app.services.print_control.stop_print_by_user", return_value=True),
            patch("backend.app.api.routes.print_queue.ws_manager"),
        ):
            await async_client.post(f"/api/v1/queue/{queued_print['item']}/stop")

        await db_session.refresh(hold)
        assert hold.status == "active"

    async def test_a_completion_that_arrives_after_all_replaces_it(
        self, async_client, test_engine, db_session, queued_print
    ):
        """The printer finished the print offline and reports it on reconnect."""
        await self._stop(async_client, queued_print)

        await _complete(test_engine, queued_print["printer"], "completed")

        archive, item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
        assert (archive.status, archive.failure_reason) == ("completed", None)
        assert item.status == "cancelled"
        assert [(log.status, log.failure_reason, log.queue_item_id) for log in logs] == [
            ("completed", None, queued_print["item"])
        ]


class TestACompletionNoArchiveWasBoundTo:
    """A print Bambuddy did not start is matched to its archive by name (L-W3)."""

    async def _printing(self, db_session, printer_id: int, name: str) -> int:
        archive = PrintArchive(
            printer_id=printer_id,
            filename=f"{name}.3mf",
            print_name=name,
            file_path=f"archives/test/{name}.3mf",
            file_size=1,
            status="printing",
        )
        db_session.add(archive)
        await db_session.commit()
        return archive.id

    @pytest.mark.parametrize(
        ("printed", "other"),
        [
            ("Clip", "Cable Clip"),  # a name inside another
            ("Clip_A", "ClipXA"),  # "_" is a LIKE wildcard
        ],
    )
    async def test_another_archive_whose_name_contains_it_is_left_alone(
        self, test_engine, db_session, printer_factory, printed, other
    ):
        printer = await printer_factory(name="P")
        other_id = await self._printing(db_session, printer.id, other)

        await _complete(test_engine, printer.id, "completed", name=printed)

        db_session.expire_all()
        assert (await db_session.get(PrintArchive, other_id)).status == "printing"

    async def test_its_own_archive_is_completed(self, test_engine, db_session, printer_factory):
        printer = await printer_factory(name="P")
        other_id = await self._printing(db_session, printer.id, "Cable Clip")
        own_id = await self._printing(db_session, printer.id, "Clip")

        await _complete(test_engine, printer.id, "completed", name="Clip")

        db_session.expire_all()
        assert (await db_session.get(PrintArchive, own_id)).status == "completed"
        assert (await db_session.get(PrintArchive, other_id)).status == "printing"

    async def test_the_printers_underscores_for_spaces_still_match(self, test_engine, db_session, printer_factory):
        printer = await printer_factory(name="P")
        own_id = await self._printing(db_session, printer.id, "Cable Clip")

        await _complete(test_engine, printer.id, "completed", name="Cable_Clip")

        db_session.expire_all()
        assert (await db_session.get(PrintArchive, own_id)).status == "completed"

    async def test_a_renamed_archive_is_found_by_its_file_name(self, test_engine, db_session, printer_factory):
        printer = await printer_factory(name="P")
        own_id = await self._printing(db_session, printer.id, "Clip")
        own = await db_session.get(PrintArchive, own_id)
        own.print_name = "Clip for the desk"
        await db_session.commit()

        await _complete(test_engine, printer.id, "completed", name="Clip")

        db_session.expire_all()
        assert (await db_session.get(PrintArchive, own_id)).status == "completed"

    async def test_a_print_started_on_the_printer_reports_its_file_name(self, test_engine, db_session, printer_factory):
        """The subtask then carries the extensions (#3009)."""
        printer = await printer_factory(name="P")
        own_id = await self._printing(db_session, printer.id, "Clip")
        own = await db_session.get(PrintArchive, own_id)
        own.filename = "Clip.gcode.3mf"
        await db_session.commit()

        await _complete(test_engine, printer.id, "completed", name="Clip.gcode.3mf")

        db_session.expire_all()
        assert (await db_session.get(PrintArchive, own_id)).status == "completed"


async def test_the_layer_timelapse_is_attached_for_the_run_that_ended(test_engine, db_session, queued_print, tmp_path):
    """The run is read before the stitch, which can take long enough for the
    archive to start printing again (TL-3)."""
    stitched = tmp_path / "stitched.mp4"
    stitched.write_bytes(b"layer video")
    attach = AsyncMock()

    with (
        patch("backend.app.services.layer_timelapse.on_print_complete", AsyncMock(return_value=stitched)),
        patch("backend.app.main._attach_layer_timelapse", attach),
    ):
        await _complete(test_engine, queued_print["printer"], "completed")

    attach.assert_awaited_once()
    archive_id, path, _plate, run_started_at = attach.await_args.args
    assert (archive_id, path, run_started_at) == (queued_print["archive"], stitched, datetime(2026, 10, 19, 8, 0))
    # And its run, which the video is for (archive redesign).
    _archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert attach.await_args.kwargs["run_id"] == logs[0].id


async def test_the_timelapse_scan_is_for_the_run_that_ended(test_engine, db_session, queued_print):
    with patch("backend.app.main._schedule_timelapse_scan") as schedule:
        await _complete(test_engine, queued_print["printer"], "completed", extra={"timelapse_was_active": True})

    _archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert schedule.call_args.kwargs["run_id"] == logs[0].id


@pytest.mark.parametrize("status", ["failed", "aborted"])
async def test_a_stopped_prints_timelapse_is_fetched_too(test_engine, db_session, queued_print, status):
    """#3481: the printer writes the video of a cancelled or failed run, and
    it is the one video that shows what went wrong."""
    with patch("backend.app.main._schedule_timelapse_scan") as schedule:
        await _complete(test_engine, queued_print["printer"], status, extra={"timelapse_was_active": True})

    _archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    schedule.assert_called_once()
    assert schedule.call_args.args[0] == queued_print["archive"]
    assert schedule.call_args.kwargs["run_id"] == logs[0].id


async def test_no_timelapse_scan_without_a_recording(test_engine, queued_print):
    with patch("backend.app.main._schedule_timelapse_scan") as schedule:
        await _complete(test_engine, queued_print["printer"], "aborted")

    schedule.assert_not_called()


async def test_the_finish_photo_is_the_ended_runs_too(test_engine, db_session, queued_print):
    from backend.app.core.tasks import spawn_background_task

    # The SQLite test database is one shared connection: tasks writing at the
    # same time fail each other, which a real database does not. They take
    # turns, but for the notification, which waits for the photo.
    turn = asyncio.Lock()

    async def in_turn(coro):
        async with turn:
            return await coro

    def spawn(coro, name=None, **kwargs):
        return spawn_background_task(coro if name == "photo-then-notify" else in_turn(coro), name=name, **kwargs)

    capture = AsyncMock(return_value=("finish.jpg", False))
    with (
        patch("backend.app.main.spawn_background_task", side_effect=spawn),
        patch("backend.app.main._capture_finish_photo_from_timelapse", capture),
        patch("backend.app.main._schedule_timelapse_scan"),
        # Off by default; the archive's 3MF-less test row still takes photos.
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
    ):
        await _complete(test_engine, queued_print["printer"], "completed", extra={"timelapse_was_active": True})

    archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert capture.await_args.kwargs["run_id"] == logs[0].id
    assert logs[0].photos == ["finish.jpg"]
    assert archive.photos == ["finish.jpg"]


async def test_a_later_prints_finish_photo_is_added_to_the_archives(test_engine, db_session, queued_print):
    """Archive #455: the second plate's photo went on its run only. The
    archive already held the first plate's, and appending to that list in
    place is no change the ORM writes."""
    from backend.app.core.tasks import spawn_background_task
    from backend.app.models.archive import PrintArchive

    archive = await db_session.get(PrintArchive, queued_print["archive"])
    archive.photos = ["plate1.jpg"]
    await db_session.commit()

    turn = asyncio.Lock()

    async def in_turn(coro):
        async with turn:
            return await coro

    def spawn(coro, name=None, **kwargs):
        return spawn_background_task(coro if name == "photo-then-notify" else in_turn(coro), name=name, **kwargs)

    capture = AsyncMock(return_value=("plate2.jpg", False))
    with (
        patch("backend.app.main.spawn_background_task", side_effect=spawn),
        patch("backend.app.main._capture_finish_photo_from_timelapse", capture),
        patch("backend.app.main._schedule_timelapse_scan"),
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
    ):
        await _complete(test_engine, queued_print["printer"], "completed", extra={"timelapse_was_active": True})

    db_session.expire_all()
    archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert logs[0].photos == ["plate2.jpg"]
    assert archive.photos == ["plate1.jpg", "plate2.jpg"]


@pytest.mark.parametrize(("live", "photos"), [((True, None), 0), ((True, b"\xff\xd8live\xff\xd9"), 1)])
async def test_the_finish_photo_never_competes_with_a_live_view(test_engine, db_session, queued_print, live, photos):
    """A running stream with no frame yet (starting, or restarting after a
    live-view switch) means no photo, not a second camera connection (#3870)."""
    from backend.app.core.tasks import spawn_background_task

    turn = asyncio.Lock()

    async def in_turn(coro):
        async with turn:
            return await coro

    def spawn(coro, name=None, **kwargs):
        return spawn_background_task(coro if name == "photo-then-notify" else in_turn(coro), name=name, **kwargs)

    fresh = AsyncMock(return_value="fresh.jpg")
    with (
        patch("backend.app.main.spawn_background_task", side_effect=spawn),
        patch("backend.app.main._schedule_timelapse_scan"),
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
        patch("backend.app.api.routes.camera.wait_for_live_frame", AsyncMock(return_value=live)),
        patch("backend.app.services.camera.capture_finish_photo", fresh),
    ):
        await _complete(test_engine, queued_print["printer"], "completed")

    archive, _item, _logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    fresh.assert_not_awaited()
    assert len(archive.photos or []) == photos


async def test_the_registered_mapping_is_drained_when_the_printer_reported_one(test_engine, db_session, queued_print):
    """PAM/I3: left behind, the archive's next run (sent without a mapping)
    would charge its usage through this run's trays."""
    main_module._print_ams_mappings[(queued_print["printer"], queued_print["archive"])] = [4]
    try:
        await _complete(test_engine, queued_print["printer"], "completed", extra={"ams_mapping": [0]})

        assert (queued_print["printer"], queued_print["archive"]) not in main_module._print_ams_mappings
    finally:
        main_module._print_ams_mappings.pop((queued_print["printer"], queued_print["archive"]), None)


async def test_a_hung_sd_cleanup_does_not_hold_up_the_print_s_end(test_engine, db_session, queued_print, monkeypatch):
    """QS/I9: the job is closed (and billed) by its end, not by the stranded-job
    closer, however long the printer takes to answer a delete."""
    import asyncio

    async def hangs(*_args, **_kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(main_module, "_SD_CLEANUP_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(main_module, "_cleanup_sd_card_after_print", hangs)

    await asyncio.wait_for(_complete(test_engine, queued_print["printer"], "completed"), timeout=15)

    _archive, item, _logs, charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert item.status == "completed"
    assert len(charges) == 1


async def test_a_reconciled_abort_says_no_status_update(test_engine, db_session, queued_print):
    await _complete(test_engine, queued_print["printer"], "aborted", extra={"_reconciled": True})

    archive, item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert (archive.status, archive.failure_reason) == ("aborted", "noStatusUpdate")
    assert [(log.status, log.duration_seconds, log.duration_unmeasured) for log in logs] == [("aborted", 0, True)]


async def test_a_print_that_finished_while_bambuddy_restarted_is_completed(test_engine, db_session, queued_print):
    """#3310: the reconnect closes it as completed, ended at its estimate."""
    ended = datetime(2026, 10, 19, 11, 0, tzinfo=timezone.utc)
    notif = await _complete(
        test_engine,
        queued_print["printer"],
        "completed",
        extra={"_reconciled": True, "_reconciled_completed_at": ended},
    )

    archive, item, logs, charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert (archive.status, archive.failure_reason) == ("completed", None)
    assert archive.completed_at.replace(tzinfo=None) == datetime(2026, 10, 19, 11, 0)
    assert item.status == "completed"
    assert [(log.status, log.failure_reason, log.duration_seconds, log.duration_unmeasured) for log in logs] == [
        ("completed", None, 3 * 3600, True)
    ]
    assert len(charges) == 1
    assert notif.on_print_complete.await_args.kwargs["archive_data"]["actual_time_seconds"] == 3 * 3600


async def test_a_reconciled_completion_without_an_estimate_keeps_no_duration(test_engine, db_session, queued_print):
    await _complete(test_engine, queued_print["printer"], "completed", extra={"_reconciled": True})

    archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert (archive.status, archive.failure_reason) == ("completed", None)
    assert [(log.status, log.duration_seconds, log.duration_unmeasured) for log in logs] == [("completed", 0, True)]


@pytest.mark.parametrize(
    ("hms_errors", "reason"),
    [
        ([{"code": "0x4057", "attr": 0x0300_0000, "module": 0x03, "severity": 1}], "layerShift"),
        ([], "noStatusUpdate"),
    ],
)
async def test_a_reconciled_failure_takes_the_printer_s_reason(
    test_engine, db_session, queued_print, hms_errors, reason
):
    await _complete(
        test_engine,
        queued_print["printer"],
        "failed",
        extra={"_reconciled": True, "hms_errors": hms_errors},
    )

    archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    assert (archive.status, archive.failure_reason) == ("failed", reason)
    assert [(log.status, log.duration_seconds, log.duration_unmeasured) for log in logs] == [("failed", 0, True)]


async def test_the_reconcile_reads_the_plate_the_queue_job_printed(test_engine, db_session, queued_print):
    """#3310: a reprint of plate 3 reuses an archive that says plate 1."""
    from types import SimpleNamespace

    archive = await db_session.get(PrintArchive, queued_print["archive"])
    archive.subtask_id, archive.plate_id = "JOB1", 1
    item = await db_session.get(PrintQueueItem, queued_print["item"])
    item.plate_id = 3
    # An earlier run of the archive, of another plate.
    db_session.add(
        PrintQueueItem(
            printer_id=queued_print["printer"],
            archive_id=archive.id,
            status="completed",
            position=2,
            plate_id=5,
        )
    )
    await db_session.commit()
    state = SimpleNamespace(
        state="FINISH",
        subtask_id="JOB1",
        subtask_name="part",
        connected=True,
        raw_data={},
        progress=100,
        layer_num=0,
        hms_errors=[],
    )
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    with (
        patch("backend.app.main.async_session", maker),
        patch("backend.app.main.printer_manager") as pm,
        patch("backend.app.main._reconciled_end_time", return_value=None) as end_time,
        patch("backend.app.main.on_print_complete", new=AsyncMock()) as complete,
    ):
        pm.get_status.return_value = state
        assert await main_module.reconcile_stale_active_prints(queued_print["printer"]) == 1

    assert end_time.call_args.args[2] == 3
    assert complete.call_args.args[1]["status"] == "completed"


async def test_the_completions_media_work_holds_the_archive(test_engine, db_session, queued_print):
    """The scan, the layer stitch and the finish-photo upgrade find their
    print by the archive's id: held against a merge (archive redesign P2)."""
    from backend.app.services import archive_work

    held = []
    real = archive_work.held_while

    def spy(archive_id, work):
        held.append((archive_id, work.__name__))
        return real(archive_id, work)

    from backend.app.core.tasks import spawn_background_task

    # One shared SQLite connection: tasks take turns, but for the notification.
    turn = asyncio.Lock()

    async def in_turn(coro):
        async with turn:
            return await coro

    def spawn(coro, name=None, **kwargs):
        return spawn_background_task(coro if name == "photo-then-notify" else in_turn(coro), name=name, **kwargs)

    with (
        patch("backend.app.main.spawn_background_task", side_effect=spawn),
        patch("backend.app.services.camera.capture_finish_photo", AsyncMock(return_value=None)),
        patch.object(archive_work, "held_while", side_effect=spy),
        patch("backend.app.main._scan_for_timelapse_with_retries", AsyncMock()),
        patch("backend.app.main._capture_finish_photo_from_timelapse", AsyncMock(return_value=(None, True))),
        patch("backend.app.main._upgrade_finish_photo_from_timelapse", AsyncMock()),
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
    ):
        await _complete(test_engine, queued_print["printer"], "completed", extra={"timelapse_was_active": True})

    assert {name for archive_id, name in held if archive_id == queued_print["archive"]} >= {
        "_background_layer_timelapse"
    }
    assert sum(1 for archive_id, _ in held if archive_id == queued_print["archive"]) >= 3
    assert not archive_work.is_held(queued_print["archive"])


async def test_the_late_timelapse_frame_replaces_the_live_grab(test_engine, db_session, queued_print):
    """Archive 454: the video landed 2s after the notification's wait, and the
    archive kept both photos. The upgrade is told which one to write over."""
    from backend.app.core.tasks import spawn_background_task

    # One shared SQLite connection: tasks take turns, but for the notification.
    turn = asyncio.Lock()

    async def in_turn(coro):
        async with turn:
            return await coro

    def spawn(coro, name=None, **kwargs):
        return spawn_background_task(coro if name == "photo-then-notify" else in_turn(coro), name=name, **kwargs)

    upgrade = AsyncMock()
    with (
        patch("backend.app.main.spawn_background_task", side_effect=spawn),
        patch("backend.app.services.camera.capture_finish_photo", AsyncMock(return_value="finish_live.jpg")),
        patch("backend.app.main._scan_for_timelapse_with_retries", AsyncMock()),
        patch("backend.app.main._capture_finish_photo_from_timelapse", AsyncMock(return_value=(None, True))),
        patch("backend.app.main._upgrade_finish_photo_from_timelapse", upgrade),
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
    ):
        await _complete(test_engine, queued_print["printer"], "completed", extra={"timelapse_was_active": True})

    upgrade.assert_called_once()
    assert upgrade.call_args.kwargs["replace"] == "finish_live.jpg"


async def test_the_print_end_announces_the_run_it_wrote(test_engine, db_session, queued_print):
    """On MQTT, and in the notification's variables (archive redesign P3)."""
    publish = AsyncMock()
    with patch("backend.app.main._publish_run_completed", publish):
        notif = await _complete(test_engine, queued_print["printer"], "completed")

    _archive, _item, logs, _charges = await _rows(db_session, queued_print["archive"], queued_print["item"])
    publish.assert_awaited_once_with(logs[0].id, queued_print["printer"])
    archive_data = notif.on_print_complete.await_args.kwargs["archive_data"]
    assert (archive_data["archive_id"], archive_data["run_id"]) == (queued_print["archive"], logs[0].id)


class TestLayerTimelapseKeepsPrintersCopy:
    """#3787: with an external camera, the layer timelapse replaces the
    printer's video on the archive and removes the downloaded file. The
    printer's copy had already been deleted after archiving, so the printer's
    timelapse was gone everywhere. Whether a layer timelapse is coming is
    decided when the print finishes, while its session is still there, and
    the printer then keeps its own copy."""

    @staticmethod
    def _recording(printer_id: int, frames: int):
        from types import SimpleNamespace

        from backend.app.services import layer_timelapse

        return patch.dict(layer_timelapse._active_sessions, {printer_id: SimpleNamespace(frame_count=frames)})

    @pytest.mark.parametrize(
        ("status", "frames", "keep"),
        [
            # The layer timelapse will replace the printer's video.
            ("completed", 12, True),
            # Nothing captured: no layer timelapse, the printer's video stays the archive's.
            ("completed", 0, False),
            # A stopped print's layer session is cancelled, not stitched.
            ("failed", 12, False),
            ("aborted", 12, False),
        ],
    )
    async def test_the_scan_is_told_whether_to_keep_the_printers_copy(
        self, test_engine, queued_print, status, frames, keep
    ):
        with (
            self._recording(queued_print["printer"], frames),
            patch("backend.app.services.layer_timelapse.on_print_complete", AsyncMock(return_value=None)),
            patch("backend.app.services.layer_timelapse.cancel_session"),
            patch("backend.app.main._schedule_timelapse_scan") as schedule,
        ):
            await _complete(test_engine, queued_print["printer"], status, extra={"timelapse_was_active": True})

        schedule.assert_called_once()
        assert schedule.call_args.kwargs["keep_on_printer"] is keep

    async def test_without_an_external_camera_the_printers_copy_is_deleted_as_before(self, test_engine, queued_print):
        with patch("backend.app.main._schedule_timelapse_scan") as schedule:
            await _complete(test_engine, queued_print["printer"], "completed", extra={"timelapse_was_active": True})

        assert schedule.call_args.kwargs["keep_on_printer"] is False

    @pytest.mark.parametrize("keep_on_printer", [True, False])
    async def test_the_attach_order_from_the_report(
        self, test_engine, db_session, queued_print, tmp_path, keep_on_printer
    ):
        """The sequence of the log in #3787: the printer's video is downloaded,
        attached and (before the fix) deleted from the printer; 12 seconds
        later the layer timelapse replaces it on the archive. With
        ``keep_on_printer`` the printer still has its video at the end."""
        import logging
        from types import SimpleNamespace

        from backend.app.core.config import settings as app_settings

        name = "video_2026-11-27_02-43-49_main.mp4"
        video = {"name": name, "is_directory": False, "path": f"/timelapse/{name}", "size": 11}
        printer = SimpleNamespace(
            id=queued_print["printer"], name="P", ip_address="192.0.2.1", access_code="x", model="H3C"
        )
        stitched = tmp_path / "stitched.mp4"
        stitched.write_bytes(b"layer video")
        delete = AsyncMock(return_value=True)
        maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

        with (
            patch.object(app_settings, "base_dir", tmp_path),
            patch("backend.app.main.async_session", maker),
            patch("backend.app.main.ws_manager") as ws,
            patch("backend.app.services.bambu_ftp.download_file_bytes_async", AsyncMock(return_value=b"printer vid")),
            patch("backend.app.services.bambu_ftp.remote_file_settled", AsyncMock(return_value=True)),
            patch("backend.app.services.bambu_ftp.delete_archived_timelapse", delete),
        ):
            ws.send_archive_updated = AsyncMock()
            ws.broadcast = AsyncMock()
            attached = await main_module._attach_first_unclaimed_timelapse(
                queued_print["archive"],
                printer,
                [video],
                set(),
                set(),
                1,
                logging.getLogger(__name__),
                keep_on_printer=keep_on_printer,
            )
            assert attached is True
            db_session.expire_all()
            printer_video = (await db_session.get(PrintArchive, queued_print["archive"])).timelapse_path
            assert printer_video.endswith(name)

            await main_module._attach_layer_timelapse(
                queued_print["archive"], stitched, None, datetime(2026, 10, 19, 8, 0)
            )

        db_session.expire_all()
        archive = await db_session.get(PrintArchive, queued_print["archive"])
        # The camera's video wins on the archive, and the downloaded copy of
        # the printer's is removed, as before.
        assert archive.timelapse_path.endswith("layer_timelapse.mp4")
        assert not (tmp_path / printer_video).exists()
        if keep_on_printer:
            # So the printer's own copy is the one left.
            delete.assert_not_awaited()
        else:
            # The data loss the report describes: deleted from the printer too.
            delete.assert_awaited_once()
