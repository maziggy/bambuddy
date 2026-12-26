"""A printer waiting for plate confirmation is not switched on for its queue (#3345).

A job queued on one printer used to power that printer on through its smart
plug even while the plate-clear gate held it, so the printer booted only to
wait again and Auto Off or a manual off was undone on the next pass. It now
stays off until the plate is confirmed, unless the user asks for it to be
switched on anyway.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import plate_clear
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.unit import test_scheduler_loaded_filament_first_3587 as queue_tests

ctx = queue_tests.ctx

_PLUG = SimpleNamespace(
    id=1, name="plug", auto_on=True, enabled=True, printer_id=1, ha_entity_id=None, controls_printer_power=True
)


@pytest.fixture(autouse=True)
def _no_overrides():
    plate_clear.load_overrides({})
    yield
    plate_clear.load_overrides({})


async def _pass(ctx, scheduler, *, awaiting=frozenset({1})):
    """One pass with printer 1 offline behind an Auto On plug; returns the power-on mock."""
    power_on = AsyncMock(return_value=False)
    await queue_tests._run(
        ctx,
        scheduler,
        connected=lambda pid: pid != 1,
        extra_patches=(
            patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[_PLUG])),
            patch.object(scheduler, "_power_on_and_wait", power_on),
            patch(
                "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
                MagicMock(side_effect=lambda pid: pid in awaiting),
            ),
        ),
    )
    return power_on


async def _setup(ctx, *, wake=None):
    await queue_tests._set(ctx, "require_plate_clear", "true")
    if wake is not None:
        await queue_tests._set(ctx, "queue_wake_awaiting_plate_clear", "true" if wake else "false")
    return await queue_tests._add_item(ctx, printer_id=1)


@pytest.mark.asyncio
async def test_stays_off_while_waiting_for_the_plate(ctx):
    item_id = await _setup(ctx)

    power_on = await _pass(ctx, PrintScheduler())

    power_on.assert_not_awaited()
    item = await queue_tests._get(ctx, item_id)
    assert item.status == "pending"
    assert item.waiting_reason == "Waiting for plate confirmation: X1C-1"


@pytest.mark.asyncio
async def test_the_setting_off_keeps_it_off_too(ctx):
    await _setup(ctx, wake=False)

    power_on = await _pass(ctx, PrintScheduler())

    power_on.assert_not_awaited()


@pytest.mark.asyncio
async def test_powered_on_once_the_plate_is_confirmed(ctx):
    item_id = await _setup(ctx)
    scheduler = PrintScheduler()
    await _pass(ctx, scheduler)

    power_on = await _pass(ctx, scheduler, awaiting=frozenset())

    power_on.assert_awaited_once()
    assert (await queue_tests._get(ctx, item_id)).waiting_reason != "Waiting for plate confirmation: X1C-1"


@pytest.mark.asyncio
async def test_the_setting_on_powers_it_on_anyway(ctx):
    await _setup(ctx, wake=True)

    power_on = await _pass(ctx, PrintScheduler())

    power_on.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_printer_without_the_gate_is_powered_on(ctx):
    """The printer's own setting turns the gate off for it (#2860)."""
    await _setup(ctx)
    plate_clear.set_override(1, False)

    power_on = await _pass(ctx, PrintScheduler())

    power_on.assert_awaited_once()


@pytest.mark.asyncio
async def test_without_plate_clear_it_is_powered_on(ctx):
    await queue_tests._set(ctx, "require_plate_clear", "false")
    await queue_tests._add_item(ctx, printer_id=1)

    power_on = await _pass(ctx, PrintScheduler())

    power_on.assert_awaited_once()


@pytest.mark.asyncio
async def test_logged_once_not_every_pass(ctx, caplog):
    await _setup(ctx)
    scheduler = PrintScheduler()

    with caplog.at_level(logging.INFO, logger="backend.app.services.print_scheduler"):
        await _pass(ctx, scheduler)
        await _pass(ctx, scheduler)

    lines = [r for r in caplog.records if r.getMessage().startswith("Not powering on printer 1 ")]
    assert len(lines) == 1
