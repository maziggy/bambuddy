"""Opt-in: put the live view on the detection camera when a print starts (#3870).

Failure detection pauses while the other camera is live. A printer can opt in
to have Bambuddy switch to the camera detection reads at print start, so a view
left on the other camera does not pause detection for the whole print. Never
waited on. The same opt-in's switch back during the print is in
test_detection_camera_keeper_3870.py.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app import main as main_module


def _printer(**overrides):
    fields = {
        "detection_camera_at_print_start": True,
        "detection_camera": None,
        "external_camera_enabled": False,
        "external_camera_url": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _state(live=5, cams=(4, 5), connected=True):
    return SimpleNamespace(connected=connected, liveview_camera=live, liveview_cameras=list(cams))


async def _switch(printer, state, watched=True):
    client = MagicMock()
    client.set_liveview_camera = MagicMock(return_value=True)
    pm = MagicMock()
    pm.get_status.return_value = state
    pm.get_client.return_value = client if state is not None else None
    with (
        patch.object(main_module, "printer_manager", pm),
        patch.object(main_module, "detection_watches", AsyncMock(return_value=lambda pid: watched)),
    ):
        await main_module._switch_to_detection_camera(1, printer, main_module.logging.getLogger())
    return client.set_liveview_camera


@pytest.mark.asyncio
async def test_switches_to_the_chamber_from_birdseye():
    sent = await _switch(_printer(), _state(live=5))
    sent.assert_called_once_with(4)


@pytest.mark.asyncio
async def test_switches_to_birdseye_when_detection_reads_it():
    sent = await _switch(_printer(detection_camera="birdseye"), _state(live=4))
    sent.assert_called_once_with(5)


@pytest.mark.asyncio
async def test_not_for_a_printer_no_detection_provider_watches():
    """The keeper's rule: nothing reads the camera, so the view stays where
    the user left it (#3870)."""
    sent = await _switch(_printer(), _state(live=5), watched=False)
    sent.assert_not_called()


@pytest.mark.parametrize(
    ("printer", "state"),
    [
        pytest.param(_printer(detection_camera_at_print_start=False), _state(live=5), id="off"),
        pytest.param(_printer(detection_camera_at_print_start=None), _state(live=5), id="unset"),
        pytest.param(_printer(), _state(live=4), id="already-on-it"),
        pytest.param(_printer(detection_camera="birdseye"), _state(live=5), id="already-on-birdseye"),
        pytest.param(_printer(), _state(live=4, cams=(4,)), id="single-camera"),
        pytest.param(_printer(), _state(live=None), id="live-camera-unknown"),
        pytest.param(
            _printer(external_camera_enabled=True, external_camera_url="rtsp://192.0.2.5/live"),
            _state(live=5),
            id="external-camera",
        ),
        pytest.param(_printer(), _state(live=5, connected=False), id="disconnected"),
        pytest.param(_printer(), None, id="no-client"),
    ],
)
@pytest.mark.asyncio
async def test_no_command(printer, state):
    sent = await _switch(printer, state)
    sent.assert_not_called()


@pytest.mark.asyncio
async def test_a_failure_never_breaks_the_print_start():
    pm = MagicMock()
    pm.get_status.side_effect = RuntimeError("gone")
    with patch.object(main_module, "printer_manager", pm):
        await main_module._switch_to_detection_camera(1, _printer(), main_module.logging.getLogger())


@pytest.mark.asyncio
async def test_a_print_start_sends_it_once():
    """Wired into on_print_start, beside its other side effects."""
    from backend.tests.unit.test_plate_check_chamber_light import _printer as plate_printer, _run_print_start

    printer = plate_printer()
    printer.plate_detection_enabled = False
    printer.detection_camera_at_print_start = True
    printer.detection_camera = None
    sent: list[int] = []
    with patch(
        "backend.app.main._switch_to_detection_camera",
        side_effect=lambda pid, p, _logger: sent.append((pid, p is printer)),
    ):
        await _run_print_start([], check_plate_empty=AsyncMock(), printer=printer, live=_state(live=5))

    assert sent == [(1, True)]


@pytest.mark.asyncio
async def test_a_print_start_tells_the_keeper_it_is_a_users_print():
    """The keeper skips the printer's own jobs by name alone; print start
    knows better (a print Bambuddy sent is a user's, whatever its name), and
    the keeper uses that answer."""
    from backend.tests.unit.test_plate_check_chamber_light import _printer as plate_printer, _run_print_start

    printer = plate_printer()
    printer.plate_detection_enabled = False
    noted = MagicMock()
    with (
        patch("backend.app.main.detection_camera_keeper.note_user_print", noted),
        patch("backend.app.main._switch_to_detection_camera", AsyncMock()),
    ):
        await _run_print_start([], check_plate_empty=AsyncMock(), printer=printer, live=_state(live=5))

    noted.assert_called_once_with(1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("is_empty", "switched"), [(False, False), (True, True)])
async def test_not_when_the_plate_check_paused_the_print(is_empty, switched):
    """Objects on the plate pause the print: someone is about to look at the
    plate, so their view is left where it is."""
    from backend.tests.unit.test_plate_check_chamber_light import _printer as plate_printer, _run_print_start

    printer = plate_printer()
    printer.detection_camera_at_print_start = True
    check = AsyncMock(
        return_value=SimpleNamespace(
            needs_calibration=False, is_empty=is_empty, confidence=0.9, difference_percent=12.0
        )
    )
    switch = AsyncMock()
    with patch("backend.app.main._switch_to_detection_camera", switch):
        await _run_print_start([], check_plate_empty=check, printer=printer, live=_state(live=5))

    assert switch.called is switched
