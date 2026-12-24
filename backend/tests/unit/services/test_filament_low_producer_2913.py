"""The "Low Filament" notification has a producer now (issue #2913).

Every layer of this feature existed -- a column on notification_providers, a
schema field, a route, a message template, thirteen locales and a UI toggle --
except the thing that fires it. `_get_providers_for_event(db, "on_filament_low")`
appeared only inside the method that would be called, so the toggle could be
switched on and could never produce a notification.

The reason it shipped is visible in the old test file: the only occurrence of
`on_filament_low` in test_notification_service.py is a fixture setting the flag
to False. Nothing ever asserted the event reaches a provider. The last test here
does exactly that.
"""

import logging
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.notification import NotificationProvider
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services.notification_content import NotificationFilament
from backend.app.services.print_scheduler import PrintScheduler, _ams_slot_label, _remaining_percent
from backend.app.services.spoolman import SpoolmanUnavailableError
from backend.app.utils.tray_ids import TrayLayout


async def _printer(db, name: str = "X2D") -> Printer:
    p = Printer(name=name, serial_number=f"S-{name}", ip_address="1.1.1.1", access_code="c", model="X2D")
    db.add(p)
    await db.flush()
    return p


async def _assigned_spool(
    db,
    printer,
    *,
    weight_used: float,
    threshold_pct: int | None = None,
    ams=0,
    tray=0,
    color_name=None,
    rgba=None,
    extra_colors=None,
):
    spool = Spool(
        material="PLA",
        color_name=color_name,
        rgba=rgba,
        extra_colors=extra_colors,
        label_weight=1000,
        core_weight=250,
        weight_used=weight_used,
        low_stock_threshold_pct=threshold_pct,
    )
    spool.k_profiles = []
    spool.assignments = []
    db.add(spool)
    await db.flush()
    db.add(SpoolAssignment(printer_id=printer.id, spool_id=spool.id, ams_id=ams, tray_id=tray))
    await db.flush()
    return spool


# -- the arithmetic ---------------------------------------------------------


def test_remaining_percent_matches_the_inventory_page_rule():
    """`remaining = label - used`, as a percentage of label. The same expression
    the Low Stock count uses, so the alert and the badge cannot disagree."""
    assert _remaining_percent(1000, 850.0) == pytest.approx(15.0)
    assert _remaining_percent(1000, 0.0) == pytest.approx(100.0)


def test_remaining_percent_is_none_without_a_label_weight():
    """A spool that cannot say how full it started cannot say how empty it is."""
    assert _remaining_percent(0, 100.0) is None
    assert _remaining_percent(None, 100.0) is None


def test_remaining_percent_floors_at_zero_when_overdrawn():
    assert _remaining_percent(1000, 1200.0) == pytest.approx(0.0)


def test_slot_labels_are_the_ones_the_notification_side_already_uses():
    """Every kind of slot, against the spelling the rest of the app produces.

    The four cases after the first two are the ones the hand-rolled version got
    wrong: 254 is a real ams_id (InventoryPage.tsx:286, usage_tracker.py:55) and
    fell into its ``>= 128`` branch as ``HT-`` plus ``chr(191)``; an external
    assignment stores 255 with tray_id choosing the side, so both externals came
    out as one label and a two-external printer could not tell them apart; and
    an A2L AMS-Lite normalises to unit 6, which read as ``AMS-G``.
    """
    assert _ams_slot_label(0, 0) == "A1"
    assert _ams_slot_label(1, 3) == "B4"
    assert _ams_slot_label(128, 0) == "HT-A"
    assert _ams_slot_label(254, 0) == "Ext-L"
    assert _ams_slot_label(255, 0) == "Ext-L"
    assert _ams_slot_label(255, 1) == "Ext-R"
    assert _ams_slot_label(6, 0) == "Lite-1"


def test_slot_label_names_an_h3c_external_input_ext_n():
    """An H3C's external inputs are one per hotend, "Ext-n" like Bambu Studio.

    Without the printer's layout, 247-253 read as "HT-" plus a Latin-1 character.
    """
    h3c = TrayLayout.ams3h()
    assert _ams_slot_label(255, 0, h3c) == "Ext-2"
    assert _ams_slot_label(255, 1, h3c) == "Ext-1"
    assert _ams_slot_label(255, 2, h3c) == "Ext-9"
    assert _ams_slot_label(255, 8, h3c) == "Ext-3"
    assert _ams_slot_label(32, 4, h3c) == "3H-5"
    # 247-253 are only ever such inputs, so they read so without a layout too.
    assert _ams_slot_label(255, 4) == "Ext-7"


# -- the producer -----------------------------------------------------------


@pytest.fixture
def scheduler():
    return PrintScheduler()


@pytest.fixture(autouse=True)
def stored_alerts_in_test_db(test_engine):
    """The sent alerts are stored (#3877) through the service's own sessions; keep them in the test database."""
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    with patch("backend.app.services.filament_low_notified.async_session", maker):
        yield


async def _pass(scheduler, db):
    """Run one low-filament check, stepping over the inter-pass time gate.

    ``_check_filament_low`` refuses to run again within
    ``_FILAMENT_LOW_MIN_INTERVAL``, so consecutive calls in a test would be
    swallowed by the gate and every multi-pass assertion below would pass
    without exercising what it names. The gate has its own test.
    """
    scheduler._filament_low_next_check = 0.0
    await scheduler._check_filament_low(db)


@pytest.fixture
def notify():
    """The service, replaced, with one provider that wants the event.

    Every test below that is about the producer assumes someone wants the alert;
    the provider guard in front of the check has its own tests further down,
    which run the real provider query.
    """
    with patch("backend.app.services.print_scheduler.notification_service") as ns:
        ns.on_filament_low = AsyncMock()
        ns._get_providers_for_event = AsyncMock(return_value=[MagicMock()])
        yield ns


@pytest.mark.asyncio
async def test_fires_when_an_assigned_spool_is_below_the_threshold(db_session, scheduler, notify):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)  # 15% left, default threshold 20
    await db_session.commit()

    await _pass(scheduler, db_session)

    notify.on_filament_low.assert_awaited_once()
    args = notify.on_filament_low.await_args.args
    assert args[0] == printer.id
    assert args[1] == "X2D"
    assert args[2] == "A1"
    assert args[3] == 15


@pytest.mark.asyncio
async def test_an_h3c_external_input_alert_names_the_hotends_input(db_session, scheduler, notify):
    """The alert names the slot with the printer's own layout: an H3C's input (255, 1) is "Ext-1", not "Ext-R"."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0, ams=255, tray=1)
    await db_session.commit()

    with patch(
        "backend.app.services.print_scheduler.printer_tray_layout",
        return_value=TrayLayout.ams3h(),
    ):
        await _pass(scheduler, db_session)

    notify.on_filament_low.assert_awaited_once()
    assert notify.on_filament_low.await_args.args[2] == "Ext-1"


@pytest.mark.asyncio
async def test_the_spool_colour_is_passed_for_the_template(db_session, scheduler, notify):
    """on_filament_low has always accepted color= and the filament_low template
    lists {color} as a variable; with nothing passing it, the variable rendered
    empty in every custom template."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0, color_name="Jade White")
    await db_session.commit()

    await _pass(scheduler, db_session)

    assert notify.on_filament_low.await_args.kwargs["color"] == "Jade White"


@pytest.mark.asyncio
async def test_the_spool_is_passed_as_a_filament_for_its_dot_and_hex(db_session, scheduler, notify):
    """The notification gets the spool's colour as data (#3641), in the slot the alert names."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0, color_name="Lavender Purple", rgba="B39DDBFF")
    await db_session.commit()

    await _pass(scheduler, db_session)

    assert notify.on_filament_low.await_args.kwargs["filament"] == NotificationFilament(
        type="PLA", color_hex="B39DDBFF", color_name="Lavender Purple", slot="A1"
    )


@pytest.mark.asyncio
async def test_a_multicolour_spool_passes_its_other_stops(db_session, scheduler, notify):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0, rgba="FF0000FF", extra_colors="00ff00,0000ff")
    await db_session.commit()

    await _pass(scheduler, db_session)

    assert notify.on_filament_low.await_args.kwargs["filament"].extra_colors == "00ff00,0000ff"


@pytest.mark.asyncio
async def test_stays_quiet_above_the_threshold(db_session, scheduler, notify):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=500.0)  # 50% left
    await db_session.commit()

    await _pass(scheduler, db_session)

    notify.on_filament_low.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_slot_with_no_assigned_spool_produces_nothing(db_session, scheduler, notify):
    """Guessing a remaining weight for an unassigned slot is how the AMS remain
    percentage would have got back in."""
    await _printer(db_session)
    await db_session.commit()

    await _pass(scheduler, db_session)

    notify.on_filament_low.assert_not_awaited()


@pytest.mark.asyncio
async def test_does_not_repeat_on_the_next_pass(db_session, scheduler, notify):
    """The debounce. A spool sitting under the threshold must not alert every
    30 seconds until it is changed."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    await _pass(scheduler, db_session)
    await _pass(scheduler, db_session)
    await _pass(scheduler, db_session)

    assert notify.on_filament_low.await_count == 1


@pytest.mark.asyncio
async def test_re_arms_once_the_slot_goes_back_above_the_threshold(db_session, scheduler, notify):
    """Cleared by the value going back up, not by a timer -- so a refilled slot
    can alert again, and a spool hovering at the boundary cannot spam."""
    printer = await _printer(db_session)
    spool = await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    await _pass(scheduler, db_session)
    assert notify.on_filament_low.await_count == 1

    # Refilled — a fresh spool put on the same slot.
    spool.weight_used = 0.0
    await db_session.commit()
    await _pass(scheduler, db_session)
    assert notify.on_filament_low.await_count == 1

    # And down again.
    spool.weight_used = 900.0
    await db_session.commit()
    await _pass(scheduler, db_session)
    assert notify.on_filament_low.await_count == 2


@pytest.mark.asyncio
async def test_debounce_is_per_slot_not_per_printer(db_session, scheduler, notify):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0, ams=0, tray=0)
    await _assigned_spool(db_session, printer, weight_used=900.0, ams=0, tray=1)
    await db_session.commit()

    await _pass(scheduler, db_session)

    assert notify.on_filament_low.await_count == 2
    slots = {call.args[2] for call in notify.on_filament_low.await_args_list}
    assert slots == {"A1", "A2"}


@pytest.mark.asyncio
async def test_per_spool_override_beats_the_global_threshold(db_session, scheduler, notify):
    """A spool marked as needing 60% left alerts at 50%, where the global 20%
    would have stayed quiet. Same precedence the Inventory page uses."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=500.0, threshold_pct=60)
    await db_session.commit()

    await _pass(scheduler, db_session)

    notify.on_filament_low.assert_awaited_once()
    assert notify.on_filament_low.await_args.args[3] == 50


@pytest.mark.asyncio
async def test_global_setting_is_honoured(db_session, scheduler, notify):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=600.0)  # 40% left
    db_session.add(Settings(key="low_stock_threshold", value="50"))
    await db_session.commit()

    await _pass(scheduler, db_session)

    notify.on_filament_low.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failing_provider_does_not_break_the_pass(db_session, scheduler, notify):
    """A notification provider being down must not take the scheduler with it."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()
    notify.on_filament_low.side_effect = RuntimeError("provider down")

    await _pass(scheduler, db_session)  # must not raise

    notify.on_filament_low.assert_awaited_once()


# -- the pass is time-gated -------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_pass_inside_the_interval_does_no_work(db_session, scheduler, notify):
    """The gate, which every multi-pass test above steps over deliberately.

    run() sleeps _fast_check_interval -- 3 seconds -- on any productive pass,
    and the early-return path counts as productive while an upload is in flight
    (#2602). Ungated, this check would re-read every assigned spool on that
    cadence for the length of a batch drain, which in Spoolman mode means the
    whole collection over HTTP against a third-party service.
    """
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    with patch.object(scheduler, "_get_low_stock_threshold", new_callable=AsyncMock) as work:
        work.return_value = 20.0
        await scheduler._check_filament_low(db_session)
        await scheduler._check_filament_low(db_session)
        await scheduler._check_filament_low(db_session)

    # Not "no notification" -- the debounce would give that too. No work at all.
    assert work.await_count == 1


@pytest.mark.asyncio
async def test_an_archived_spool_is_not_stock(db_session, scheduler, notify):
    """Archiving a spool takes it out of the Low Stock count (InventoryPage.tsx:1089).

    Spoolman mode gets this for free -- get_all_spools without allow_archived
    does not return them -- so without the explicit filter the internal path
    would be the only mode that alerts on a spool the user has retired.
    """
    printer = await _printer(db_session)
    spool = await _assigned_spool(db_session, printer, weight_used=850.0)
    spool.archived_at = datetime(2026, 8, 1, 12, 0, 0)
    await db_session.commit()

    await _pass(scheduler, db_session)

    notify.on_filament_low.assert_not_awaited()


# -- Spoolman mode ----------------------------------------------------------


def _spoolman_spool(spool_id: int, remaining_weight: float, label_weight: int = 1000, color_name=None) -> dict:
    """A raw Spoolman spool, in the shape _map_spoolman_spool reads."""
    filament = {"id": 1, "name": "PLA Basic", "material": "PLA", "weight": label_weight, "vendor": {"name": "X"}}
    if color_name is not None:
        filament["color_name"] = color_name
    return {
        "id": spool_id,
        "remaining_weight": remaining_weight,
        "used_weight": label_weight - remaining_weight,
        "filament": filament,
    }


async def _spoolman_slot(db, printer, spool_id: int, *, ams=0, tray=0):
    db.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=ams, tray_id=tray, spoolman_spool_id=spool_id))
    db.add(Settings(key="spoolman_enabled", value="true"))
    await db.flush()


def _spoolman_client(spools, *, unavailable: bool = False):
    client = MagicMock()
    if unavailable:
        client.get_all_spools = AsyncMock(side_effect=SpoolmanUnavailableError("Cannot reach Spoolman"))
    else:
        client.get_all_spools = AsyncMock(return_value=spools)
    return client


@pytest.mark.asyncio
async def test_spoolman_mode_alerts_from_the_collection_read(db_session, scheduler, notify):
    """The half with the client in it, which had no coverage at all.

    The threshold is meant to mean the same thing in both inventory modes, so
    the mode that reaches a third-party service for its numbers needs its own
    tests rather than inheriting the internal path's.
    """
    printer = await _printer(db_session)
    await _spoolman_slot(db_session, printer, 7, ams=0, tray=1)
    await db_session.commit()
    client = _spoolman_client([_spoolman_spool(7, remaining_weight=150.0, color_name="Jade White")])  # 15% left

    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
        await _pass(scheduler, db_session)

    notify.on_filament_low.assert_awaited_once()
    args = notify.on_filament_low.await_args.args
    assert args[2] == "A2"
    assert args[3] == 15
    assert notify.on_filament_low.await_args.kwargs["color"] == "Jade White"
    assert notify.on_filament_low.await_args.kwargs["filament"].type == "PLA"
    assert notify.on_filament_low.await_args.kwargs["filament"].slot == "A2"
    # One request for the whole collection, not one per assigned slot.
    client.get_all_spools.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_spoolman_slot_whose_spool_is_gone_is_skipped(db_session, scheduler, notify):
    """A spool deleted in Spoolman leaves the assignment row behind. It has no
    remaining weight, so it produces nothing rather than a guess."""
    printer = await _printer(db_session)
    await _spoolman_slot(db_session, printer, 7)
    await db_session.commit()
    client = _spoolman_client([_spoolman_spool(99, remaining_weight=150.0)])

    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
        await _pass(scheduler, db_session)

    notify.on_filament_low.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreachable_spoolman_resolves_nothing_and_stays_quiet(db_session, scheduler, notify, caplog):
    """An outage is an ordinary state for a third-party service, not an error here.

    The assertion is the log, not the silence. Letting SpoolmanUnavailableError
    reach _check_filament_low's broad except produces the same absence of
    notifications -- so "nothing was sent" cannot tell the two apart -- while
    writing a full traceback on every pass for the length of the outage. What
    the catch buys is that it is handled where it is expected.
    """
    printer = await _printer(db_session)
    await _spoolman_slot(db_session, printer, 7)
    await db_session.commit()
    client = _spoolman_client(None, unavailable=True)

    with (
        caplog.at_level(logging.WARNING, logger="backend.app.services.print_scheduler"),
        patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)),
    ):
        await _pass(scheduler, db_session)  # must not raise

    notify.on_filament_low.assert_not_awaited()
    assert "Low-filament check failed" not in caplog.text


@pytest.mark.asyncio
async def test_an_outage_does_not_re_alert_everything_when_it_clears(db_session, scheduler, notify):
    """The reason a pass that resolves nothing leaves the notified set alone.

    Clearing the set on an empty pass would make a brief Spoolman outage
    indistinguishable from every spool being refilled, and the alerts would all
    fire again the moment it came back.
    """
    printer = await _printer(db_session)
    await _spoolman_slot(db_session, printer, 7)
    await db_session.commit()
    low = [_spoolman_spool(7, remaining_weight=150.0)]

    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=_spoolman_client(low))):
        await _pass(scheduler, db_session)
    assert notify.on_filament_low.await_count == 1

    outage = _spoolman_client(None, unavailable=True)
    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=outage)):
        await _pass(scheduler, db_session)

    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=_spoolman_client(low))):
        await _pass(scheduler, db_session)
    assert notify.on_filament_low.await_count == 1


@pytest.mark.asyncio
async def test_a_replacement_spool_in_the_same_slot_can_alert(db_session, scheduler, notify):
    """Why the notified key carries the spool id.

    Pull a low spool and put a different part-used one in the same slot. The
    key survives the pass where the slot resolves to nothing -- deliberately --
    and the replacement never goes above the threshold, so keyed on the slot
    alone it could never re-arm and the second spool would run out silently.
    """
    printer = await _printer(db_session)
    await _spoolman_slot(db_session, printer, 7)
    await db_session.commit()

    first = _spoolman_client([_spoolman_spool(7, remaining_weight=150.0)])
    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=first)):
        await _pass(scheduler, db_session)
    assert notify.on_filament_low.await_count == 1

    # The slot resolves to nothing for a pass while the roll is swapped.
    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=_spoolman_client([]))):
        await _pass(scheduler, db_session)

    assignment = (await db_session.execute(select(SpoolmanSlotAssignment))).scalars().one()
    assignment.spoolman_spool_id = 8
    await db_session.commit()

    second = _spoolman_client([_spoolman_spool(8, remaining_weight=100.0)])  # 10% left
    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=second)):
        await _pass(scheduler, db_session)

    assert notify.on_filament_low.await_count == 2
    assert notify.on_filament_low.await_args.args[3] == 10


# -- nobody wants the alert ------------------------------------------------


async def _provider(db, *, enabled: bool, on_filament_low: bool) -> None:
    db.add(
        NotificationProvider(
            name=f"p-{enabled}-{on_filament_low}",
            provider_type="ntfy",
            config="{}",
            enabled=enabled,
            on_filament_low=on_filament_low,
        )
    )
    await db.flush()


@pytest.fixture
def real_providers():
    """The real service, with only the send replaced.

    The guard is one query against notification_providers, so these tests run
    it for real rather than mocking the answer -- otherwise a guard asking about
    the wrong event, or ignoring ``enabled``, would pass.
    """
    from backend.app.services.print_scheduler import notification_service

    with patch.object(notification_service, "on_filament_low", new_callable=AsyncMock) as send:
        yield send


@pytest.mark.asyncio
async def test_no_spoolman_call_when_no_provider_wants_the_event(db_session, scheduler, real_providers):
    """on_filament_low defaults to off, so on most installs nobody wants this.

    Unguarded, every Spoolman install with slot assignments read its whole spool
    collection every interval, forever, for an alert that was switched off. The
    two providers here are the two ways of not wanting it: enabled with the
    event off, and the event on but the provider disabled.
    """
    printer = await _printer(db_session)
    await _spoolman_slot(db_session, printer, 7)
    await _provider(db_session, enabled=True, on_filament_low=False)
    await _provider(db_session, enabled=False, on_filament_low=True)
    await db_session.commit()
    get_client = AsyncMock(return_value=_spoolman_client([_spoolman_spool(7, remaining_weight=150.0)]))

    with patch("backend.app.services.spoolman.get_spoolman_client", get_client):
        await _pass(scheduler, db_session)

    get_client.assert_not_awaited()
    real_providers.assert_not_awaited()


@pytest.mark.asyncio
async def test_internal_mode_does_no_spool_work_when_no_provider_wants_the_event(db_session, scheduler, real_providers):
    """Same guard, internal mode: no spool query at all, not just no send."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    with patch.object(scheduler, "_get_low_stock_threshold", new_callable=AsyncMock) as work:
        work.return_value = 20.0
        await _pass(scheduler, db_session)

    work.assert_not_awaited()
    real_providers.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_provider_wanting_the_event_is_enough(db_session, scheduler, real_providers):
    """The other side of the guard, through the same real query: one enabled
    provider with the event on and the check runs. Without this, a guard that
    always returned would pass the two tests above."""
    printer = await _printer(db_session)
    await _spoolman_slot(db_session, printer, 7)
    await _provider(db_session, enabled=True, on_filament_low=False)
    await _provider(db_session, enabled=True, on_filament_low=True)
    await db_session.commit()
    client = _spoolman_client([_spoolman_spool(7, remaining_weight=150.0)])

    with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
        await _pass(scheduler, db_session)

    client.get_all_spools.assert_awaited_once()
    real_providers.assert_awaited_once()


@pytest.mark.asyncio
async def test_switching_the_event_off_and_on_again_re_arms(db_session, scheduler, real_providers):
    """While the event is off no pass runs, so none can see a slot go back above
    its threshold and re-arm it. A spool refilled under the same id meanwhile
    would stay silenced once the event is back on. Switching it off forgets what
    was sent; switching it on reports the spools that are low now."""
    printer = await _printer(db_session)
    spool = await _assigned_spool(db_session, printer, weight_used=850.0)
    provider = NotificationProvider(name="p", provider_type="ntfy", config="{}", enabled=True, on_filament_low=True)
    db_session.add(provider)
    await db_session.commit()

    await _pass(scheduler, db_session)
    assert real_providers.await_count == 1

    # Off; refilled and run low again while no pass was looking; on again.
    provider.on_filament_low = False
    await db_session.commit()
    await _pass(scheduler, db_session)
    spool.weight_used = 900.0
    provider.on_filament_low = True
    await db_session.commit()
    await _pass(scheduler, db_session)

    assert real_providers.await_count == 2


# -- the event actually reaches a provider ----------------------------------


@pytest.mark.asyncio
async def test_the_event_reaches_a_provider_with_the_toggle_on():
    """The assertion that was missing, and the reason this shipped unfired.

    Everything above proves the producer calls the service. This proves the
    service does not drop it: a provider with on_filament_low enabled is handed
    the rendered message.
    """
    from backend.app.services.notification_service import NotificationService

    service = NotificationService()
    provider = MagicMock()
    provider.id = 1
    provider.on_filament_low = True

    with (
        patch.object(service, "_get_providers_for_event", new_callable=AsyncMock) as mock_get,
        patch.object(service, "_send_to_providers", new_callable=AsyncMock) as mock_send,
        patch.object(service, "_build_message_from_template", new_callable=AsyncMock) as mock_build,
    ):
        mock_get.return_value = [provider]
        mock_build.return_value = ("Filament Low", "X2D A1 is at 15%")

        await service.on_filament_low(1, "X2D", "A1", 15, AsyncMock(), color="Jade White")

    mock_get.assert_awaited_once()
    assert mock_get.await_args.args[1] == "on_filament_low"
    mock_send.assert_awaited_once()
    variables = mock_send.await_args.kwargs["variables"]
    assert variables["printer"] == "X2D"
    assert variables["slot"] == "A1"
    assert variables["remaining_percent"] == "15"
    assert variables["color"] == "Jade White"


# -- the MQTT relay ------------------------------------------------------------


@pytest.fixture
def relay():
    """The MQTT relay, switched on and connected, with the publish replaced."""
    with patch("backend.app.services.print_scheduler.mqtt_relay") as relay:
        relay.enabled = True
        relay.connected = True
        relay.on_filament_low = AsyncMock()
        yield relay


@pytest.mark.asyncio
async def test_the_relay_gets_the_slot_with_its_printer_and_spool(db_session, scheduler, notify, relay):
    printer = await _printer(db_session)
    spool = await _assigned_spool(db_session, printer, weight_used=850.0, color_name="Jade White")
    await db_session.commit()

    await _pass(scheduler, db_session)

    relay.on_filament_low.assert_awaited_once_with(printer.id, "X2D", "S-X2D", "A1", 15, "Jade White", spool.id)
    notify.on_filament_low.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_relay_is_told_once_per_crossing(db_session, scheduler, notify, relay):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    await _pass(scheduler, db_session)
    await _pass(scheduler, db_session)

    assert relay.on_filament_low.await_count == 1


@pytest.mark.asyncio
async def test_the_relay_alone_is_enough_to_run_the_check(db_session, scheduler, real_providers, relay):
    """No provider wants the alert, but the relay is on: the check runs for the
    relay, and no notification is attempted."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    await _pass(scheduler, db_session)

    relay.on_filament_low.assert_awaited_once()
    real_providers.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_disconnected_relay_does_not_run_the_check(db_session, scheduler, real_providers, relay):
    relay.connected = False
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    with patch.object(scheduler, "_get_low_stock_threshold", new_callable=AsyncMock) as work:
        work.return_value = 20.0
        await _pass(scheduler, db_session)

    work.assert_not_awaited()
    relay.on_filament_low.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_relay_does_not_stop_the_notification(db_session, scheduler, notify, relay):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()
    relay.on_filament_low.side_effect = RuntimeError("broker down")

    await _pass(scheduler, db_session)

    notify.on_filament_low.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_provider_switched_on_after_a_relay_only_send_is_still_notified(
    db_session, scheduler, real_providers, relay
):
    """Each channel has its own once-per-crossing record: the relay having been
    told must not silence the notification switched on afterwards."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    await _pass(scheduler, db_session)
    assert relay.on_filament_low.await_count == 1
    real_providers.assert_not_awaited()

    await _provider(db_session, enabled=True, on_filament_low=True)
    await db_session.commit()
    await _pass(scheduler, db_session)

    real_providers.assert_awaited_once()
    assert relay.on_filament_low.await_count == 1


@pytest.mark.asyncio
async def test_a_crossing_while_the_relay_was_down_reaches_it_after_reconnecting(db_session, scheduler, notify, relay):
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    relay.connected = False
    await _pass(scheduler, db_session)
    relay.on_filament_low.assert_not_awaited()

    relay.connected = True
    await _pass(scheduler, db_session)
    await _pass(scheduler, db_session)

    assert relay.on_filament_low.await_count == 1
    assert notify.on_filament_low.await_count == 1


@pytest.mark.asyncio
async def test_a_relay_reconnect_does_not_resend_every_low_slot(db_session, scheduler, real_providers, relay):
    """A broker blip is not the relay being switched off: what it was told stays told."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    await _pass(scheduler, db_session)
    relay.connected = False
    await _pass(scheduler, db_session)
    relay.connected = True
    await _pass(scheduler, db_session)

    assert relay.on_filament_low.await_count == 1


@pytest.mark.asyncio
async def test_switching_the_relay_off_and_on_again_re_arms(db_session, scheduler, real_providers, relay):
    """The relay counterpart of re-arming the notification: switched off, it
    forgets what it sent, and switched on again it reports what is low now."""
    printer = await _printer(db_session)
    await _assigned_spool(db_session, printer, weight_used=850.0)
    await db_session.commit()

    await _pass(scheduler, db_session)
    relay.enabled = False
    relay.connected = False
    await _pass(scheduler, db_session)
    relay.enabled = True
    relay.connected = True
    await _pass(scheduler, db_session)

    assert relay.on_filament_low.await_count == 2
