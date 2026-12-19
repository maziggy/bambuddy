"""A live-view switch during a plate capture drops the picture (#3870).

The caller picks the camera the references belong to from the live view, then
the capture takes up to a few seconds. A switch in that time (Studio, Handy)
hands back the other camera's picture: saved as a reference, it would stay
among this camera's; checked, it would be compared with the wrong ones.
"""

from unittest.mock import MagicMock, patch

import pytest

from backend.app.services import camera_switch, plate_detection
from backend.app.services.plate_detection import calibrate_plate, check_plate_empty

PRINTER = {"printer_id": 1, "ip_address": "192.0.2.1", "access_code": "x", "model": "H2D"}


@pytest.fixture(autouse=True)
def _no_switches():
    camera_switch.reset()
    yield
    camera_switch.reset()


def _capture(switches: bool):
    async def capture(*_args, **_kw):
        if switches:
            camera_switch.note_switch(1)
        return b"jpeg", "built-in (buffered)"

    return capture


@pytest.mark.asyncio
async def test_calibrating_through_a_switch_saves_no_reference():
    detector = MagicMock()
    with (
        patch.object(plate_detection, "OPENCV_AVAILABLE", True),
        patch.object(plate_detection, "capture_camera_image", _capture(switches=True)),
        patch.object(plate_detection, "PlateDetector", return_value=detector),
    ):
        success, message, index = await calibrate_plate(**PRINTER, camera="chamber")

    assert (success, index) == (False, -1)
    assert "changed camera" in message
    detector.calibrate.assert_not_called()


@pytest.mark.asyncio
async def test_checking_through_a_switch_reports_no_usable_frame():
    detector = MagicMock()
    with (
        patch.object(plate_detection, "OPENCV_AVAILABLE", True),
        patch.object(plate_detection, "capture_camera_image", _capture(switches=True)),
        patch.object(plate_detection, "PlateDetector", return_value=detector),
    ):
        result = await check_plate_empty(**PRINTER, camera="chamber")

    assert result.failure_reason == "no_camera_frame"
    detector.analyze_frame.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("camera", "switches"),
    [
        pytest.param("chamber", False, id="no-switch"),
        # One camera or an external one: the live-view switch does not move it.
        pytest.param(None, True, id="no-live-view-camera"),
    ],
)
async def test_otherwise_the_reference_is_saved(camera, switches):
    detector = MagicMock()
    detector.calibrate.return_value = (True, "saved", 0)
    with (
        patch.object(plate_detection, "OPENCV_AVAILABLE", True),
        patch.object(plate_detection, "capture_camera_image", _capture(switches=switches)),
        patch.object(plate_detection, "PlateDetector", return_value=detector),
    ):
        success, _message, index = await calibrate_plate(**PRINTER, camera=camera)

    assert (success, index) == (True, 0)
    detector.calibrate.assert_called_once_with(b"jpeg", 1, None, camera=camera)
