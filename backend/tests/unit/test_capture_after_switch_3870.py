"""One-shot captures right after a live-view switch wait for the new camera (#3870).

A switch makes the buffered frame stale while the stream restarts (1-3 s), so
the buffer reads empty with the stream still registered. Captures that opened
their own camera connection on an empty buffer then competed with the
restarting stream on printers that allow one. They now wait briefly for the
stream's next frame, as ``live_frame_for_capture`` callers defer, and skip
rather than compete.
"""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.app import main as main_module
from backend.app.api.routes import camera
from backend.app.services import camera_switch

pytestmark = pytest.mark.asyncio

PRINTER_ID = 3871
STREAM = f"{PRINTER_ID}-fanout-abcd1234"
NEW = b"\xff\xd8new-camera\xff\xd9"


@pytest.fixture(autouse=True)
def _stream(monkeypatch):
    monkeypatch.setattr(camera, "LIVE_FRAME_WAIT_SECONDS", 0.6)
    monkeypatch.setattr(camera, "_LIVE_FRAME_POLL_SECONDS", 0.05)
    camera._active_streams[STREAM] = object()
    camera._last_frames[PRINTER_ID] = b"\xff\xd8old-camera\xff\xd9"
    camera._last_frame_times[PRINTER_ID] = time.time() - 5
    camera._last_frame_monotonic[PRINTER_ID] = time.monotonic() - 5
    camera_switch.note_switch(PRINTER_ID)  # the buffered frame is now stale
    yield
    camera._active_streams.pop(STREAM, None)
    camera._release_printer_frame_state(PRINTER_ID)


def _new_frame_in(seconds: float) -> None:
    def _arrive():
        camera._store_built_in_frame(PRINTER_ID, NEW, time.time())

    asyncio.get_running_loop().call_later(seconds, _arrive)


# ---------------------------------------------------------------------------
# The shared wait
# ---------------------------------------------------------------------------


async def test_the_new_cameras_first_frame_is_waited_for():
    _new_frame_in(0.15)
    assert await camera.wait_for_live_frame(PRINTER_ID) == (True, NEW)


async def test_no_frame_in_time_means_skip_not_capture():
    started = time.monotonic()
    assert await camera.wait_for_live_frame(PRINTER_ID) == (True, None)
    assert time.monotonic() - started >= 0.6


async def test_without_a_stream_it_captures_at_once():
    camera._active_streams.pop(STREAM)
    started = time.monotonic()
    assert await camera.wait_for_live_frame(PRINTER_ID) == (False, None)
    assert time.monotonic() - started < 0.5


async def test_a_stream_that_ends_during_the_wait_frees_the_camera():
    asyncio.get_running_loop().call_later(0.1, camera._active_streams.pop, STREAM)
    assert await camera.wait_for_live_frame(PRINTER_ID) == (False, None)


@pytest.fixture
def _external_viewer(monkeypatch):
    """Only an external camera's live view is open, e.g. on the Cam Wall."""
    camera._active_streams.pop(STREAM)
    monkeypatch.setitem(camera._external_live_readers, PRINTER_ID, 1)
    monkeypatch.setitem(camera._last_frames, PRINTER_ID, b"\xff\xd8external\xff\xd9")
    camera._external_frame_printers.add(PRINTER_ID)


@pytest.mark.usefixtures("_external_viewer")
async def test_an_external_cameras_viewer_does_not_hold_the_built_in_camera():
    """Nor is its frame the built-in camera's picture."""
    started = time.monotonic()
    assert await camera.wait_for_live_frame(PRINTER_ID) == (False, None)
    assert time.monotonic() - started < 0.5


@pytest.mark.usefixtures("_external_viewer")
@pytest.mark.parametrize(
    "buffered", [None, b"\xff\xd8" + b"0" * 2_600_000], ids=["external-down", "external-frame-too-large"]
)
async def test_a_notification_photo_falls_back_to_the_built_in_camera(monkeypatch, buffered):
    monkeypatch.setitem(camera._last_frames, PRINTER_ID, buffered)
    printer = SimpleNamespace(
        id=PRINTER_ID,
        external_camera_enabled=True,
        external_camera_url="http://camera.local/stream",
        external_camera_type="mjpeg",
        external_camera_snapshot_url=None,
        camera_rotation=0,
        ip_address="192.0.2.1",
        access_code="x",
        model="H3C",
    )
    capture = AsyncMock(return_value=NEW)
    with (
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.camera.capture_camera_frame_bytes", capture),
    ):
        assert await main_module._capture_snapshot_frame(PRINTER_ID, printer, logging.getLogger(__name__)) == NEW


@pytest.fixture
def _both_live_views(monkeypatch):
    """The built-in and an external camera's live view are both open, and the
    external one wrote the buffer last."""
    monkeypatch.setitem(camera._external_live_readers, PRINTER_ID, 1)
    monkeypatch.setitem(camera._last_frames, PRINTER_ID, b"\xff\xd8external\xff\xd9")
    camera._external_frame_printers.add(PRINTER_ID)


@pytest.mark.usefixtures("_both_live_views")
async def test_the_external_cameras_frame_is_not_taken_for_the_built_in_one():
    """The built-in stream holds the camera, so no capture of its own, and the
    external frame is the wrong camera: wait for the built-in one."""
    _new_frame_in(0.15)
    assert await camera.wait_for_live_frame(PRINTER_ID) == (True, NEW)


@pytest.mark.usefixtures("_both_live_views")
async def test_with_no_built_in_frame_in_time_it_skips_rather_than_use_the_external_one():
    assert await camera.wait_for_live_frame(PRINTER_ID) == (True, None)


async def test_an_external_rtsp_viewer_does_not_hold_the_built_in_camera(monkeypatch):
    """An external RTSP camera's live view runs its own ffmpeg, registered as
    ``<id>-ext-...`` (#2707): it is not the built-in camera's stream, so a
    notification photo still comes from the built-in camera."""
    camera._active_streams.pop(STREAM)
    monkeypatch.setitem(camera._active_streams, f"{PRINTER_ID}-ext-abcd1234", object())
    monkeypatch.setitem(camera._external_live_readers, PRINTER_ID, 1)
    monkeypatch.setitem(camera._last_frames, PRINTER_ID, None)
    camera._external_frame_printers.add(PRINTER_ID)
    printer = SimpleNamespace(
        id=PRINTER_ID,
        external_camera_enabled=True,
        external_camera_url="rtsp://camera.local/live",
        external_camera_type="rtsp",
        external_camera_snapshot_url=None,
        camera_rotation=0,
        ip_address="192.0.2.1",
        access_code="x",
        model="H3C",
    )
    capture = AsyncMock(return_value=NEW)
    with (
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value=None)),
        patch("backend.app.services.camera.capture_camera_frame_bytes", capture),
        patch("backend.app.services.external_camera.capture_frame", AsyncMock(return_value=None)),
    ):
        assert await main_module._capture_snapshot_frame(PRINTER_ID, printer, logging.getLogger(__name__)) == NEW


@pytest.mark.parametrize("registry", ["_active_streams", "_active_chamber_streams"])
async def test_either_built_in_stream_holds_the_camera(monkeypatch, registry):
    """RTSP printers stream through ffmpeg, A1/P1 through chamber images: a
    capture defers to either rather than opening a second connection (#1348)."""
    camera._active_streams.pop(STREAM)
    monkeypatch.setitem(getattr(camera, registry), f"{PRINTER_ID}-fanout-ef567890", object())
    _new_frame_in(0.15)
    assert await camera.wait_for_live_frame(PRINTER_ID) == (True, NEW)


async def test_a_current_frame_is_used_without_waiting():
    camera._store_built_in_frame(PRINTER_ID, NEW, time.time() + 1)
    started = time.monotonic()
    assert await camera.wait_for_live_frame(PRINTER_ID) == (True, NEW)
    assert time.monotonic() - started < 0.5


# ---------------------------------------------------------------------------
# Its callers never open a second connection while the stream runs
# ---------------------------------------------------------------------------


def _printer():
    return SimpleNamespace(
        id=PRINTER_ID,
        ip_address="192.0.2.71",
        access_code="x",
        model="H2D",
        external_camera_enabled=False,
        external_camera_url=None,
        external_camera_type=None,
        external_camera_snapshot_url=None,
        camera_rotation=0,
    )


async def _snapshot(fresh: AsyncMock) -> bytes | None:
    with (
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
        patch("backend.app.services.camera.capture_camera_frame_bytes", fresh),
    ):
        return await main_module._capture_snapshot_frame(PRINTER_ID, _printer(), main_module.logging.getLogger())


async def test_a_notification_snapshot_takes_the_new_cameras_frame():
    fresh = AsyncMock(return_value=b"\xff\xd8fresh\xff\xd9")
    _new_frame_in(0.15)
    assert await _snapshot(fresh) == NEW
    fresh.assert_not_awaited()


async def test_a_notification_snapshot_skips_rather_than_competing():
    fresh = AsyncMock(return_value=b"\xff\xd8fresh\xff\xd9")
    assert await _snapshot(fresh) is None
    fresh.assert_not_awaited()


async def test_a_notification_snapshot_without_a_stream_still_captures():
    camera._active_streams.pop(STREAM)
    fresh = AsyncMock(return_value=b"\xff\xd8fresh\xff\xd9")
    assert await _snapshot(fresh) == b"\xff\xd8fresh\xff\xd9"
    fresh.assert_awaited_once()


async def test_the_plate_check_capture_skips_rather_than_competing():
    from backend.app.services import plate_detection

    with patch("backend.app.services.camera.capture_camera_frame", AsyncMock(return_value=True)) as fresh:
        image, _source = await plate_detection.capture_camera_image(
            printer_id=PRINTER_ID, ip_address="192.0.2.71", access_code="x", model="H2D"
        )
    assert image is None
    fresh.assert_not_awaited()


async def test_the_plate_check_capture_takes_the_new_cameras_frame():
    from backend.app.services import plate_detection

    _new_frame_in(0.15)
    with patch("backend.app.services.camera.capture_camera_frame", AsyncMock(return_value=True)) as fresh:
        image, source = await plate_detection.capture_camera_image(
            printer_id=PRINTER_ID, ip_address="192.0.2.71", access_code="x", model="H2D"
        )
    assert image == NEW
    assert source == "built-in (buffered)"
    fresh.assert_not_awaited()


async def test_a_caller_can_wait_less_than_the_default(monkeypatch):
    """A caller's own timeout wins over the default wait (#4063)."""
    monkeypatch.setattr(camera, "LIVE_FRAME_WAIT_SECONDS", 30.0)
    assert await asyncio.wait_for(camera.wait_for_live_frame(PRINTER_ID, timeout=0.1), 5) == (True, None)
