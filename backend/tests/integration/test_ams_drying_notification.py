"""AMS completion notifications use the spool's classification and telemetry (#3714)."""

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.models.notification_template import DEFAULT_TEMPLATES, NotificationTemplate
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services import bambu_mqtt as mqtt
from backend.app.services.bambu_mqtt import DryingCycleEnd
from backend.app.services.notification_service import NotificationService
from backend.app.services.spool_drying import drying_record, ran_to_term, record_drying_cycle

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

FULL = DryingCycleEnd(
    ams_id=128, remaining_minutes=1, peak_minutes=480, start_seen=True, target_temp=55, target_hours=8
)


@pytest.fixture
async def notification(db_session, notification_provider_factory):
    provider = await notification_provider_factory(on_ams_drying_complete=True)
    template = next(t for t in DEFAULT_TEMPLATES if t["event_type"] == "ams_drying_complete")
    db_session.add(NotificationTemplate(**template))
    await db_session.commit()
    service = NotificationService()
    with patch.object(service, "_send_to_providers", new_callable=AsyncMock) as send:
        yield service, provider, send


@pytest.mark.parametrize(
    ("cycle", "completed", "recorded"),
    [
        (FULL, True, True),
        (replace(FULL, remaining_minutes=5), True, True),
        (replace(FULL, remaining_minutes=6), False, True),
        (replace(FULL, remaining_minutes=470), False, False),
        (replace(FULL, remaining_minutes=180), False, True),  # partially dried, not completed
        (replace(FULL, interrupted=True), False, True),
        (replace(FULL, remaining_minutes=668, peak_minutes=720, target_hours=12, interrupted=True), False, False),
    ],
)
async def test_completion_agrees_with_spool_data(cycle, completed, recorded, notification, db_session, printer_factory):
    service, _, send = notification
    printer = await printer_factory(name="Workshop")
    spool = Spool(material="PLA", rgba="FF0000FF")
    db_session.add(spool)
    await db_session.flush()
    db_session.add(SpoolAssignment(spool_id=spool.id, printer_id=printer.id, ams_id=128, tray_id=0))
    await db_session.commit()

    with patch("backend.app.core.websocket.ws_manager.broadcast", new_callable=AsyncMock):
        assert await record_drying_cycle(db_session, printer.id, cycle) == int(recorded)
    await service.on_ams_drying_complete(printer.id, printer.name, cycle, db_session)

    assert ran_to_term(cycle) is completed
    assert send.await_count == int(completed)
    if completed:
        args = send.call_args.args
        variables = send.call_args.kwargs["variables"]
        assert args[4] == "ams_drying_complete"
        assert args[5:7] == (printer.id, printer.name)
        assert variables["printer"] == printer.name
        assert variables["ams_label"] == "HT-A"
        assert variables["duration"] == str(spool.last_dried_hours)
        assert variables["temperature"] == str(spool.last_dried_temp)
        assert "drying complete" in args[2]


@pytest.mark.parametrize(("temp", "hours", "start_seen"), [(None, None, False), (None, None, True), (55, None, False)])
async def test_missing_optional_telemetry(temp, hours, start_seen, notification, db_session):
    service, _, send = notification
    cycle = replace(FULL, ams_id=0, target_temp=temp, target_hours=hours, start_seen=start_seen)
    await service.on_ams_drying_complete(1, "Workshop", cycle, db_session)
    variables = send.call_args.kwargs["variables"]
    assert variables["ams_label"] == "AMS-A"
    assert variables["temperature"] == (str(temp) if temp is not None else "?")
    assert variables["duration"] == ("8.0" if start_seen else "?")
    assert "None" not in send.call_args.args[2]
    assert "{" not in send.call_args.args[2]


async def test_disabled_event_does_not_send(notification, db_session):
    service, provider, send = notification
    provider.on_ams_drying_complete = False
    await db_session.commit()
    await service.on_ams_drying_complete(1, "Workshop", FULL, db_session)
    send.assert_not_awaited()


async def test_printer_filter_is_respected(notification, db_session, printer_factory):
    service, provider, send = notification
    printer = await printer_factory()
    provider.printer_id = printer.id
    await db_session.commit()
    await service.on_ams_drying_complete(printer.id + 1, "Other printer", FULL, db_session)
    send.assert_not_awaited()


@pytest.mark.parametrize(("remaining", "power_cut"), [(668, False), (3, True)])
async def test_power_loss_reconnect_cannot_announce_completion(
    remaining, power_cut, notification, db_session, monkeypatch
):
    service, _, send = notification
    clock = {"now": 1000.0}
    monkeypatch.setattr(mqtt.time, "monotonic", lambda: clock["now"])
    ended = []
    auto_off = []
    client = mqtt.BambuMQTTClient(
        ip_address="192.168.1.100",
        serial_number="TEST-3714",
        access_code="12345678",
        on_drying_complete=auto_off.append,
        on_drying_cycle_end=ended.append,
    )
    client.state.connected = True
    client._handle_ams_data({"ams": [{"id": "128", "dry_time": remaining, "tray": []}]})
    if power_cut:
        client.mark_power_off()
    client._on_disconnect(None, None, rc=MagicMock(is_failure=True))
    clock["now"] += 31 * 60
    client.state.connected = True
    client._handle_ams_data({"ams": [{"id": "128", "dry_time": 0, "tray": []}]})

    monkeypatch.undo()  # Restore asyncio's clock before awaiting database work.
    assert len(ended) == 1
    assert ended[0].interrupted is True
    assert auto_off == []  # Existing #3662 smart-plug behavior is preserved.
    await service.on_ams_drying_complete(1, "Workshop", ended[0], db_session)
    send.assert_not_awaited()
    assert not ran_to_term(ended[0])
    if remaining == 668:
        assert drying_record(ended[0]) is None


async def test_provider_defaults_off(notification_provider_factory):
    provider = await notification_provider_factory()
    assert provider.on_ams_drying_complete is False


async def test_existing_provider_migration_is_off_and_idempotent(
    test_engine, notification_provider_factory, db_session
):
    from sqlalchemy import text

    from backend.app.core.database import run_migrations

    provider = await notification_provider_factory()
    provider_id = provider.id
    # The factory refresh opens a read transaction; release it before PostgreSQL DDL.
    await db_session.commit()
    async with test_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE notification_providers DROP COLUMN on_ams_drying_complete"))
        await run_migrations(conn)
        await run_migrations(conn)
        value = await conn.scalar(
            text("SELECT on_ams_drying_complete FROM notification_providers WHERE id = :id"), {"id": provider_id}
        )
        assert value == False  # noqa: E712 — SQLite returns 0; PostgreSQL returns False.


@pytest.mark.parametrize("record_fails", [False, True])
async def test_main_cycle_end_callback_dispatches_independently(record_fails, monkeypatch):
    import ast
    from pathlib import Path
    from types import SimpleNamespace

    from backend.app import main

    # Run the actual nested callback without starting the MQTT clients/schedulers.
    tree = ast.parse(Path(main.__file__).read_text())
    callback = next(
        node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_drying_cycle_end"
    )
    namespace = dict(vars(main))
    exec(compile(ast.Module(body=[callback], type_ignores=[]), str(main.__file__), "exec"), namespace)
    session = AsyncMock()
    session.__aenter__.return_value = AsyncMock()
    namespace["async_session"] = MagicMock(return_value=session)
    namespace["printer_manager"] = SimpleNamespace(get_printer=lambda _: SimpleNamespace(name="Workshop"))
    notify = AsyncMock()
    namespace["notification_service"] = SimpleNamespace(on_ams_drying_complete=notify)
    record = AsyncMock(side_effect=RuntimeError("inventory unavailable") if record_fails else None)
    monkeypatch.setattr("backend.app.services.spool_drying.record_drying_cycle", record)

    await namespace["on_drying_cycle_end"](1, FULL)

    record.assert_awaited_once()
    notify.assert_awaited_once_with(1, "Workshop", FULL, session.__aenter__.return_value)
