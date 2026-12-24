"""A spool's own preset the printer refused after a reload is sent once more (#4037).

A P3C read a reloaded Bambu spool's tag and put the slot on the tag's profile.
Bambuddy sent the spool's own preset (#3514) 0.4 s later; the printer answered
result=fail, and the slot kept reporting the tag's id. The wait for the
printer's answer took every later report for one from before the send, so
nothing tried again and the next slice used the stock profile. Now the read-back
timing out sends it once more, once per load.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.services import tag_preset
from backend.tests.integration.test_tag_preset_3514 import (
    TAG_IDX,
    _ams_change,
    _fake_cloud,
    _kept,
    _sent_idx,
    _spool,
    _status,
    _tray,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

SENT = "SUN20011"  # the spool's own preset, as the fake cloud resolves it


@pytest.fixture(autouse=True)
def _fresh_loads():
    tag_preset._seen.clear()
    yield
    tag_preset._seen.clear()


def _not_confirmed(actual: str | None = TAG_IDX, expected: str = SENT) -> dict:
    """The read-back timing out, as ``_check_assignment_verifications`` reports it (upper case)."""
    return {"expected_tray_info_idx": expected.upper(), "actual_tray_info_idx": actual, "saw_tray": True}


async def _read_back_failed(
    db_session: AsyncSession,
    printer_id: int,
    detail: dict,
    *,
    idx: str = TAG_IDX,
    state: str = "IDLE",
    ams_main=None,
    sleep=None,
) -> MagicMock:
    from backend.app.main import _retry_unconfirmed_tag_preset
    from backend.tests.integration.test_printers_api import _patch_async_session_to

    client = MagicMock()
    client.ams_set_filament_setting.return_value = True
    client.extrusion_cali_sel.return_value = True
    status = _status([{"id": 0, "tray": [_tray(idx)]}])
    status.state = state
    if ams_main is not None:
        status.ams_status_main = ams_main
    with (
        patch("backend.app.services.tag_preset.asyncio.sleep", new=sleep or AsyncMock()),
        patch("backend.app.main.printer_manager") as pm_main,
        patch("backend.app.api.routes.printers.printer_manager") as pm_route,
        patch("backend.app.services.printer_manager.printer_manager") as pm_inv,
        patch("backend.app.core.websocket.ws_manager") as core_ws,
        patch("backend.app.main._slot_feeds_print", return_value=True),
        patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=_fake_cloud(SENT)),
        _patch_async_session_to(db_session),
    ):
        for pm in (pm_main, pm_route, pm_inv):
            pm.get_status.return_value = status
            pm.get_client.return_value = client
            pm.get_model.return_value = "H2C"
        core_ws.broadcast = AsyncMock()
        await _retry_unconfirmed_tag_preset(printer_id, 0, 0, detail)
    return client


async def _reloaded(db_session: AsyncSession, printer_factory):
    """Kept assignment, spool pulled and put back: the preset is sent and the printer refuses it."""
    printer = await printer_factory(name="P3C")
    spool = await _spool(db_session)
    await _kept(db_session, printer.id, spool.id)
    await _ams_change(printer.id, _tray(loaded=False))
    load = await _ams_change(printer.id, _tray())
    assert _sent_idx(load) == [SENT]
    refused = await _ams_change(printer.id, _tray())  # still the tag's id: the refusal
    assert _sent_idx(refused) == []
    return printer


class TestRefusedAfterReload:
    async def test_the_preset_is_sent_once_more(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await _reloaded(db_session, printer_factory)

        retry = await _read_back_failed(db_session, printer.id, _not_confirmed())

        assert _sent_idx(retry) == [SENT]

    async def test_a_second_refusal_is_not_sent_again(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await _reloaded(db_session, printer_factory)
        await _read_back_failed(db_session, printer.id, _not_confirmed())

        again = await _read_back_failed(db_session, printer.id, _not_confirmed())

        assert _sent_idx(again) == []

    async def test_the_next_load_may_retry_again(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await _reloaded(db_session, printer_factory)
        await _read_back_failed(db_session, printer.id, _not_confirmed())
        await _ams_change(printer.id, _tray(loaded=False))
        await _ams_change(printer.id, _tray())  # loaded again: sent again
        await _ams_change(printer.id, _tray())  # and refused again

        retry = await _read_back_failed(db_session, printer.id, _not_confirmed())

        assert _sent_idx(retry) == [SENT]

    async def test_a_filament_picked_for_the_slot_since_stays(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await _reloaded(db_session, printer_factory)
        await _ams_change(printer.id, _tray("P4d64437"))  # picked in the slicer

        retry = await _read_back_failed(db_session, printer.id, _not_confirmed("P4D64437"), idx="P4d64437")

        assert _sent_idx(retry) == []

    async def test_not_on_a_slot_feeding_a_running_print_and_the_retry_is_kept(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await _reloaded(db_session, printer_factory)

        printing = await _read_back_failed(db_session, printer.id, _not_confirmed(), state="RUNNING")
        idle = await _read_back_failed(db_session, printer.id, _not_confirmed())

        assert _sent_idx(printing) == [] and _sent_idx(idle) == [SENT]

    async def test_another_assignments_read_back_is_not_ours(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """A manual assign of another preset timing out is not this module's send."""
        printer = await _reloaded(db_session, printer_factory)

        retry = await _read_back_failed(db_session, printer.id, _not_confirmed(expected="GFL99"))

        assert _sent_idx(retry) == []


class TestReadBackCallback:
    async def test_a_failed_read_back_asks_for_the_retry(self):
        """The callback the printer manager runs on every read-back result."""
        from backend.app.main import _on_assignment_verified

        detail = _not_confirmed()
        with (
            patch("backend.app.main._broadcast_assignment_verified", new=AsyncMock()) as broadcast,
            patch("backend.app.main._retry_unconfirmed_tag_preset", new=AsyncMock()) as retry,
        ):
            await _on_assignment_verified(3, 33, 2, False, detail)
            await _on_assignment_verified(3, 33, 2, True, {"tray_info_idx": SENT})

        assert broadcast.await_count == 2
        retry.assert_awaited_once_with(3, 33, 2, detail)


class TestWaitForTheLoad:
    """A P3C refuses the setting while it loads, and its load outlasts the 30 s
    read-back: the send waits until the AMS is idle again (#4037, #4051)."""

    async def test_the_retry_waits_until_the_load_ends(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await _reloaded(db_session, printer_factory)
        status_box = {}

        async def load_ends(_seconds):
            # The poll sees the load still running once, then the AMS idle.
            status_box["polls"] = status_box.get("polls", 0) + 1
            from backend.app.services.printer_manager import printer_manager

            printer_manager.get_status.return_value.ams_status_main = 0

        sleep = AsyncMock(side_effect=load_ends)
        retry = await _read_back_failed(db_session, printer.id, _not_confirmed(), ams_main=1, sleep=sleep)

        assert status_box["polls"] == 1
        assert _sent_idx(retry) == [SENT]

    async def test_a_status_that_never_settles_does_not_hold_it_for_ever(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await _reloaded(db_session, printer_factory)

        with patch.object(tag_preset, "AMS_SETTLE_TIMEOUT", 0.0):
            retry = await _read_back_failed(db_session, printer.id, _not_confirmed(), ams_main=1)

        assert _sent_idx(retry) == [SENT]

    async def test_a_send_during_the_load_waits_for_it(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await printer_factory(name="P3C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray(loaded=False))
        spawned = []
        with (
            patch.object(tag_preset, "_ams_busy", return_value=True),
            patch("backend.app.core.tasks.spawn_background_task", side_effect=lambda coro, **_: spawned.append(coro)),
        ):
            during = await _ams_change(printer.id, _tray())
            again = await _ams_change(printer.id, _tray())
            # A Re-read RFID during the load decides again: it joins the wait.
            rereads_held = tag_preset._held_for_load((printer.id, 0, 0), None)

        assert _sent_idx(during) == [] and _sent_idx(again) == []
        assert rereads_held is True
        assert len(spawned) == 1  # one wait per load, not one per report
        spawned[0].close()


class TestAmsBusy:
    @pytest.mark.parametrize(
        ("main", "busy"),
        [(1, True), (2, True), (0, False), (None, False), (True, False), ("1", False)],
    )
    async def test_only_a_non_zero_status_is_busy(self, main, busy):
        from types import SimpleNamespace

        with patch("backend.app.services.printer_manager.printer_manager") as pm:
            pm.get_status.return_value = SimpleNamespace(ams_status_main=main)
            assert tag_preset._ams_busy(1) is busy

    async def test_no_status_is_not_busy(self):
        with patch("backend.app.services.printer_manager.printer_manager") as pm:
            pm.get_status.return_value = None
            assert tag_preset._ams_busy(1) is False
