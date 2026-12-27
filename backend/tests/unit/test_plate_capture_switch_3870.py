"""A live-view switch during a plate capture drops the picture (#3870).

The caller picks the camera the references belong to from the live view, then
the capture takes up to a few seconds. A switch in that time (Studio, Handy)
hands back the other camera's picture: saved as a reference, it would stay
among this camera's; checked, it would be compared with the wrong ones.
"""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from backend.app.services import camera as camera_service, camera_switch, plate_detection
from backend.app.services.plate_detection import calibrate_plate, check_plate_empty, get_calibration_status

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


@pytest.mark.asyncio
async def test_a_shared_capture_from_before_the_switch_saves_no_reference():
    """Captures of one printer are shared: a snapshot running since before the
    switch hands its old picture to a reference added after it."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*_args, **_kw):
        started.set()
        await release.wait()
        return b"old-camera"

    detector = MagicMock()
    with (
        patch.object(camera_service, "_capture_camera_frame_bytes_uncoalesced", slow),
        patch.object(plate_detection, "OPENCV_AVAILABLE", True),
        patch.object(plate_detection, "PlateDetector", return_value=detector),
    ):
        snapshot = asyncio.create_task(camera_service.capture_camera_frame_bytes("192.0.2.1", "x", "H2D"))
        await started.wait()
        camera_switch.note_switch(1)
        calibrating = asyncio.create_task(calibrate_plate(**PRINTER, camera="birdseye"))
        await asyncio.sleep(0.05)
        release.set()
        success, message, _index = await calibrating
        await snapshot

    assert success is False
    assert "changed camera" in message
    detector.calibrate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("camera", "switches"),
    [
        pytest.param("birdseye", False, id="no-switch"),
        # One camera or an external one: the live-view switch does not move it.
        pytest.param(None, True, id="no-live-view-camera"),
    ],
)
async def test_otherwise_the_check_compares_with_that_cameras_references(camera, switches):
    """Only the references of the camera that took the picture: the other
    camera's would never match it."""
    detector = MagicMock()
    detector.analyze_frame.return_value = MagicMock(message="empty")
    with (
        patch.object(plate_detection, "OPENCV_AVAILABLE", True),
        patch.object(plate_detection, "capture_camera_image", _capture(switches=switches)),
        patch.object(plate_detection, "PlateDetector", return_value=detector),
    ):
        await check_plate_empty(**PRINTER, camera=camera)

    detector.analyze_frame.assert_called_once()
    assert detector.analyze_frame.call_args.kwargs["camera"] == camera


def test_the_status_counts_only_that_cameras_references():
    """Calibrated means calibrated for the camera the check will use."""
    detector = MagicMock()
    detector.has_calibration.return_value = False
    detector.get_calibration_count.return_value = 0
    detector.MAX_REFERENCES = 5
    with (
        patch.object(plate_detection, "OPENCV_AVAILABLE", True),
        patch.object(plate_detection, "PlateDetector", return_value=detector),
    ):
        status = get_calibration_status(1, camera="birdseye")

    assert status["calibrated"] is False
    assert detector.has_calibration.call_args.kwargs["camera"] == "birdseye"


@pytest.mark.asyncio
async def test_a_shared_capture_started_after_the_switch_saves_the_reference():
    """Only a capture from before the switch shows the old camera."""
    camera_switch.note_switch(1)
    await asyncio.sleep(0.01)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*_args, **_kw):
        started.set()
        await release.wait()
        return b"new-camera"

    detector = MagicMock()
    detector.calibrate.return_value = (True, "saved", 0)
    with (
        patch.object(camera_service, "_capture_camera_frame_bytes_uncoalesced", slow),
        patch.object(plate_detection, "OPENCV_AVAILABLE", True),
        patch.object(plate_detection, "PlateDetector", return_value=detector),
    ):
        snapshot = asyncio.create_task(camera_service.capture_camera_frame_bytes("192.0.2.1", "x", "H2D"))
        await started.wait()
        calibrating = asyncio.create_task(calibrate_plate(**PRINTER, camera="birdseye"))
        await asyncio.sleep(0.05)
        release.set()
        success, _message, _index = await calibrating
        await snapshot

    assert success is True
    detector.calibrate.assert_called_once()
