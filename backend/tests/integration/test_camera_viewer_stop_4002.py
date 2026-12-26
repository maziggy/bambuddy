"""A viewer's /camera/stop ends its own stream from the server side (#4002).

Safari keeps an MJPEG <img> connection open after the viewer unmounts, for
every src or detach teardown, until the tab closes. That connection stayed a
subscriber of the shared upstream, so /camera/stop skipped the shutdown and
ffmpeg kept running, one more subscriber per reopen. The frontend sends a
viewer id on both its stream and its stop; the stop now ends that viewer's
streams, and only those.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.api.routes import camera
from backend.app.core.auth import StreamOpener
from backend.app.models.printer import Printer
from backend.app.services import camera_fanout

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class _Upstream:
    """An endless camera that records when it is closed."""

    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0

    async def __call__(self, *_args, disconnect_event=None, stop_event=None, on_frame=None, **_kwargs):
        self.opened += 1
        stop = disconnect_event or stop_event
        try:
            while stop is None or not stop.is_set():
                if on_frame is not None:
                    on_frame(b"\xff\xd8f\xff\xd9")
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8f\xff\xd9\r\n"
                await asyncio.sleep(0.01)
        finally:
            self.closed += 1


@pytest.fixture
def upstream(monkeypatch):
    fake = _Upstream()
    monkeypatch.setattr(camera_fanout, "_GRACE_SECONDS", 0.05)
    with (
        patch.object(camera, "generate_rtsp_mjpeg_stream", fake),
        patch("backend.app.services.external_camera.generate_mjpeg_stream", fake),
    ):
        yield fake


@pytest.fixture
async def own_camera(async_client, db_session) -> int:  # noqa: ARG001 - points the session factory at the test DB
    row = Printer(name="P2S", serial_number="CAM-4002", ip_address="192.0.2.81", access_code="x", model="P2S")
    db_session.add(row)
    await db_session.commit()
    yield row.id
    await camera.forget_printer(row.id)


@pytest.fixture
async def external_camera(async_client, db_session) -> int:  # noqa: ARG001
    row = Printer(
        name="USB",
        serial_number="CAM-4002-EXT",
        ip_address="192.0.2.82",
        access_code="x",
        external_camera_enabled=True,
        external_camera_url="/dev/video0",
        external_camera_type="usb",
    )
    db_session.add(row)
    await db_session.commit()
    yield row.id
    await camera.forget_printer(row.id)


@pytest.fixture(params=["own", "external"])
async def any_camera(request, async_client, db_session) -> int:  # noqa: ARG001
    """The printer's own camera and an external one: both fan out."""
    if request.param == "own":
        row = Printer(name="P2S", serial_number="CAM-4002-ANY", ip_address="192.0.2.83", access_code="x", model="P2S")
    else:
        row = Printer(
            name="USB",
            serial_number="CAM-4002-ANY",
            ip_address="192.0.2.83",
            access_code="x",
            external_camera_enabled=True,
            external_camera_url="/dev/video0",
            external_camera_type="usb",
        )
    db_session.add(row)
    await db_session.commit()
    yield row.id
    await camera.forget_printer(row.id)


def _connected() -> MagicMock:
    """A client that never reports leaving: Safari's open <img> connection."""
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    return request


async def _open(printer_id: int, viewer: str | None):
    response = await camera.camera_stream(
        printer_id, _connected(), fps=5, opener=StreamOpener(auth_on=False), viewer=viewer
    )
    stream = response.body_iterator
    await asyncio.wait_for(anext(stream), 2)
    return stream


async def _ended(stream) -> bool:
    try:
        for _ in range(200):
            await asyncio.wait_for(anext(stream), 2)
    except StopAsyncIteration:
        return True
    return False


async def test_a_viewers_stop_ends_its_stream_and_then_the_upstream(upstream, any_camera):
    printer_id = any_camera
    overlay = await _open(printer_id, "overlay-1")

    result = await camera.stop_camera_stream(printer_id, _=None, viewer="overlay-1")

    assert result["viewer_streams"] == 1
    assert await _ended(overlay)
    await asyncio.sleep(0.2)  # the grace window
    assert upstream.closed == 1
    assert not camera._viewer_stops


async def test_another_viewer_keeps_watching(upstream, any_camera):
    printer_id = any_camera
    overlay = await _open(printer_id, "overlay-1")
    tile = await _open(printer_id, "tile-2")

    await camera.stop_camera_stream(printer_id, _=None, viewer="overlay-1")

    assert await _ended(overlay)
    assert await asyncio.wait_for(anext(tile), 2)
    assert upstream.closed == 0
    assert set(camera._viewer_stops) == {(printer_id, "tile-2")}
    await tile.aclose()
    assert not camera._viewer_stops


async def test_reopened_streams_of_one_viewer_all_end(upstream, own_camera):
    """Every reconnect of a Safari viewer left one more connection behind."""
    first = await _open(own_camera, "overlay-1")
    second = await _open(own_camera, "overlay-1")

    result = await camera.stop_camera_stream(own_camera, _=None, viewer="overlay-1")

    assert result["viewer_streams"] == 2
    assert await _ended(first)
    assert await _ended(second)


async def test_a_stop_for_another_printer_leaves_the_stream(upstream, own_camera, external_camera):
    overlay = await _open(own_camera, "overlay-1")

    await camera.stop_camera_stream(external_camera, _=None, viewer="overlay-1")

    assert await asyncio.wait_for(anext(overlay), 2)
    await overlay.aclose()


async def test_a_stop_without_a_viewer_still_spares_attached_viewers(upstream, own_camera):
    overlay = await _open(own_camera, "overlay-1")

    result = await camera.stop_camera_stream(own_camera, _=None)

    assert result.get("skipped") is True
    assert await asyncio.wait_for(anext(overlay), 2)
    await overlay.aclose()
