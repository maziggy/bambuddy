"""Frames from before a live-view switch are never served (#3870)."""

import asyncio
import dataclasses
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.api.routes import camera
from backend.app.services import camera_switch
from backend.app.services.camera_fanout import MjpegBroadcaster, get_or_create_broadcaster
from backend.app.services.camera_profiles import CameraProfile
from backend.app.services.printer_manager import PrinterManager
from backend.tests.unit.test_camera_frozen_output_3218 import _Clock, _collect, _FakeServer, _jpeg, _Proc


@pytest.fixture(autouse=True)
def _clean_printer_1():
    """Printer 1's frame state, before and after: a leftover external-frame
    mark would exempt the next test's frame from the stale filter."""

    def _clean():
        camera_switch.forget(1)
        camera._release_printer_frame_state(1)
        camera._external_frame_printers.clear()

    _clean()
    yield
    _clean()


def test_is_stale():
    assert camera_switch.is_stale(1, time.time()) is False  # never switched
    camera_switch.note_switch(1, at=100.0)
    assert camera_switch.is_stale(1, 99.0) is True
    assert camera_switch.is_stale(1, None) is True
    assert camera_switch.is_stale(1, 101.0) is False


def test_buffered_frame_from_before_the_switch_is_dropped(monkeypatch):
    monkeypatch.setattr(camera, "is_stream_active", lambda pid: True)
    camera._last_frames[1] = b"old"
    camera._last_frame_monotonic[1] = 100.0
    camera_switch.note_switch(1, at=101.0)
    assert camera.get_buffered_frame(1) is None
    assert camera.try_get_active_buffered_frame(1) is None
    assert camera.live_frame_for_capture(1) == (True, None)  # defer, but no old frame


def test_frame_after_the_switch_is_served(monkeypatch):
    monkeypatch.setattr(camera, "is_stream_active", lambda pid: True)
    camera_switch.note_switch(1, at=101.0)
    camera._last_frames[1] = b"new"
    camera._last_frame_monotonic[1] = 102.0
    assert camera.get_buffered_frame(1) == b"new"
    assert camera.live_frame_for_capture(1) == (True, b"new")


async def test_an_external_cameras_frame_survives_a_switch(monkeypatch):
    """Studio can switch the built-in view of a printer whose live view is an
    external camera; that camera's picture did not change."""
    monkeypatch.setattr(camera, "is_stream_active", lambda pid: True)
    seen: dict = {}

    async def _frames(*_args, on_frame=None, **_kwargs):
        on_frame(b"external")
        yield b"chunk"
        camera_switch.note_switch(1, at=time.monotonic() + 1)
        seen["buffered"] = camera.get_buffered_frame(1)
        seen["capture"] = camera.live_frame_for_capture(1)
        yield b"chunk"

    upstream = camera._external_upstream(_frames, 1, "http://192.0.2.9/stream", "mjpeg", 5, asyncio.Event())
    async for _ in upstream:
        pass

    assert seen["buffered"] == b"external"
    assert seen["capture"] == (True, b"external")


async def test_a_built_in_frame_after_an_external_one_is_filtered_again(monkeypatch):
    """The exemption is the external frame's, not the printer's for good."""
    monkeypatch.setattr(camera, "is_stream_active", lambda pid: True)

    async def _frames(*_args, on_frame=None, **_kwargs):
        on_frame(b"external")
        yield b"chunk"

    async for _ in camera._external_upstream(_frames, 1, "http://192.0.2.9/stream", "mjpeg", 5, asyncio.Event()):
        pass
    camera._store_built_in_frame(1, b"built-in", at=100.0)
    camera_switch.note_switch(1)

    assert camera.get_buffered_frame(1) is None


async def _primed_broadcaster(printer_id):
    """A broadcaster that pumped one frame and keeps its upstream open."""
    release = asyncio.Event()

    async def _factory(_disconnect):
        yield b"old-camera"
        await release.wait()

    bc = MjpegBroadcaster("printer-1", _factory, printer_id=printer_id)
    first = await bc.subscribe()
    assert await asyncio.wait_for(first.get(), timeout=2) == b"old-camera"
    return bc, release


async def test_a_late_joiner_is_not_primed_with_the_old_camera():
    bc, release = await _primed_broadcaster(printer_id=1)
    camera_switch.note_switch(1, at=time.monotonic() + 1)

    late = await bc.subscribe()

    assert late.empty()
    release.set()
    await bc.force_shutdown()


async def test_a_late_joiner_is_still_primed_without_a_switch():
    bc, release = await _primed_broadcaster(printer_id=1)

    late = await bc.subscribe()

    assert late.get_nowait() == b"old-camera"
    release.set()
    await bc.force_shutdown()


async def test_the_registry_makes_a_broadcaster_that_knows_its_printer():
    """The live view gets its broadcaster from the registry: without the
    printer it can't tell a switch, and primes a late joiner with the old
    camera's frame."""
    release = asyncio.Event()

    async def _factory(_disconnect):
        yield b"old-camera"
        await release.wait()

    bc = await get_or_create_broadcaster("printer-1-switch", _factory, printer_id=1)
    first = await bc.subscribe()
    assert await asyncio.wait_for(first.get(), timeout=2) == b"old-camera"
    camera_switch.note_switch(1, at=time.monotonic() + 1)

    late = await bc.subscribe()

    assert late.empty()
    release.set()
    await bc.force_shutdown()


async def test_a_frame_after_the_switch_primes_late_joiners_again():
    """The switch drops only the frames before it."""
    more = asyncio.Event()
    release = asyncio.Event()

    async def _factory(_disconnect):
        yield b"old-camera"
        await more.wait()
        yield b"new-camera"
        await release.wait()

    bc = MjpegBroadcaster("printer-1", _factory, printer_id=1)
    first = await bc.subscribe()
    assert await asyncio.wait_for(first.get(), timeout=2) == b"old-camera"
    camera_switch.note_switch(1)
    more.set()
    assert await asyncio.wait_for(first.get(), timeout=2) == b"new-camera"

    late = await bc.subscribe()

    assert late.get_nowait() == b"new-camera"
    release.set()
    await bc.force_shutdown()


async def test_the_mqtt_callback_notes_a_switch_for_that_printer():
    manager = PrinterManager()
    printer = SimpleNamespace(
        id=1, name="H3C", ip_address="10.0.0.1", access_code="x", serial_number="H3C0001", model="H3C"
    )
    with (
        patch("backend.app.services.printer_manager.BambuMQTTClient") as mock_client,
        patch("backend.app.services.printer_manager.asyncio.sleep", AsyncMock()),
    ):
        await manager.connect_printer(printer)
    on_liveview_camera = mock_client.call_args.kwargs["on_liveview_camera"]

    on_liveview_camera(4)
    assert camera_switch.switched_at(1) is None  # the first report, not a switch
    on_liveview_camera(5)
    assert camera_switch.switched_at(1) is not None

    # A reconnect runs disconnect_printer too: the switch must survive it, or
    # a frame from before it could be served again.
    manager.disconnect_printer(1)
    assert camera_switch.switched_at(1) is not None


# The RTSP stream restarts on a switch, modelled on the #3218 fake ffmpeg.

PRINTER_ID = 3870
STREAM_ID = f"{PRINTER_ID}-fanout-switch"
RECONNECT_DELAY = 0.2


@pytest.fixture
def rtsp(monkeypatch):
    clock = _Clock()
    sessions: list = []
    spawned: list[_Proc] = []
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_exec(*_args, **_kwargs):
        proc = _Proc(sessions.pop(0) if sessions else [], clock)
        spawned.append(proc)
        return proc

    async def _fake_proxy(_ip: str, _port: int):
        return 48997, _FakeServer()

    async def _record_sleep(seconds, *args, **kwargs):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(camera, "get_ffmpeg_path", lambda: "/fake/ffmpeg")
    monkeypatch.setattr(camera, "create_tls_proxy", _fake_proxy)
    monkeypatch.setattr(camera.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(camera.asyncio, "sleep", _record_sleep)
    monkeypatch.setattr(camera.time, "time", clock)
    monkeypatch.setattr(
        camera,
        "get_camera_profile",
        lambda _m: CameraProfile(rtsp_reconnect_max=3, rtsp_reconnect_delay=RECONNECT_DELAY),
    )
    camera_switch.forget(PRINTER_ID)
    yield clock, sessions, spawned, sleeps
    camera_switch.forget(PRINTER_ID)
    camera._release_printer_frame_state(PRINTER_ID)


def _rtsp_stream():
    return camera.generate_rtsp_mjpeg_stream(
        ip_address="192.0.2.41",
        access_code="test-code",
        model="H3C",
        fps=30,
        stream_id=STREAM_ID,
        disconnect_event=asyncio.Event(),
        printer_id=PRINTER_ID,
    )


async def test_switch_restarts_ffmpeg_without_backoff(rtsp):
    clock, sessions, spawned, sleeps = rtsp
    sessions.append([_jpeg(n) for n in range(1, 50)])  # the old camera
    sessions.append([_jpeg(n) for n in range(100, 150)])  # the new one

    stream = _rtsp_stream()
    first = await asyncio.wait_for(stream.__anext__(), timeout=5)
    assert _jpeg(1) in first
    camera_switch.note_switch(PRINTER_ID)

    frames = await asyncio.wait_for(_collect(stream, limit=10), timeout=5)

    assert len(spawned) == 2
    assert spawned[0].terminated
    # Restarted at once: no reconnect backoff was slept.
    assert not any(s >= RECONNECT_DELAY for s in sleeps), sleeps
    # The old session's remaining frames were dropped, and the viewer kept going.
    assert frames == [_jpeg(n) for n in range(100, 110)]


async def test_a_switch_after_failed_attempts_restarts_at_once(rtsp):
    """A switch is not a failure: the attempts that failed before it don't
    slow its restart or count against the reconnect budget."""
    _clock, sessions, spawned, sleeps = rtsp
    sessions.extend([[], []])  # two attempts the printer refused
    sessions.append([_jpeg(n) for n in range(1, 50)])
    sessions.append([_jpeg(n) for n in range(100, 150)])

    stream = _rtsp_stream()
    await asyncio.wait_for(stream.__anext__(), timeout=5)
    before_switch = len(sleeps)
    camera_switch.note_switch(PRINTER_ID)

    frames = await asyncio.wait_for(_collect(stream, limit=3), timeout=5)

    assert len(spawned) == 4
    assert not any(s >= RECONNECT_DELAY for s in sleeps[before_switch:]), sleeps
    assert frames == [_jpeg(n) for n in range(100, 103)]


class _EndlessStdout:
    """A real ffmpeg: it keeps writing until it is terminated.

    ``_Stdout`` ends on its own once its frames run out, so a session could end
    by EOF and look like it ended by the switch.
    """

    def __init__(self, proc: _Proc) -> None:
        self._proc = proc
        self.reads = 0

    async def read(self, _size: int = -1) -> bytes:
        self.reads += 1
        # The cap only turns a missed switch into a failure instead of a hang.
        return b"" if self._proc.terminated or self.reads > 200 else _jpeg(self.reads)


async def test_switch_restarts_an_ffmpeg_that_keeps_writing(rtsp, monkeypatch):
    _clock, sessions, spawned, _sleeps = rtsp
    sessions.append([])  # the old camera: replaced below by one that never stops
    sessions.append([_jpeg(n) for n in range(100, 150)])
    spawn = camera.asyncio.create_subprocess_exec
    old: dict[str, _EndlessStdout] = {}

    async def _exec(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        if len(spawned) == 1:
            proc.stdout = old["stdout"] = _EndlessStdout(proc)
        return proc

    monkeypatch.setattr(camera.asyncio, "create_subprocess_exec", _exec)
    stream = _rtsp_stream()
    await asyncio.wait_for(stream.__anext__(), timeout=5)
    camera_switch.note_switch(PRINTER_ID)

    frames = await asyncio.wait_for(_collect(stream, limit=3), timeout=5)

    assert len(spawned) == 2
    # Left at the switch, not when ffmpeg stopped writing.
    assert old["stdout"].reads < 20, old["stdout"].reads
    assert frames == [_jpeg(n) for n in range(100, 103)]


class _SilentStdout:
    """Some frames, then ffmpeg stops writing without exiting."""

    def __init__(self, frames, clock: _Clock, on_silence=None) -> None:
        self._frames = list(frames)
        self._clock = clock
        self._on_silence = on_silence

    async def read(self, _size: int = -1) -> bytes:
        if self._frames:
            self._clock.now += 1.0
            return self._frames.pop(0)
        if self._on_silence is not None:
            # Once, while the stream is blocked on this read.
            asyncio.get_running_loop().call_later(0.2, self._on_silence)
            self._on_silence = None
        await asyncio.Event().wait()  # until cancelled
        return b""


async def test_switch_restarts_a_silent_ffmpeg_in_about_a_second(rtsp, monkeypatch):
    clock, sessions, spawned, sleeps = rtsp
    sessions.append([])  # placeholder, replaced below with a silent stdout
    sessions.append([_jpeg(n) for n in range(100, 150)])
    real_exec = camera.asyncio.create_subprocess_exec

    async def _exec(*args, **kwargs):
        proc = await real_exec(*args, **kwargs)
        if len(spawned) == 1:
            # The switch lands while ffmpeg is silent, not between frames.
            proc.stdout = _SilentStdout([_jpeg(1)], clock, on_silence=lambda: camera_switch.note_switch(PRINTER_ID))
        return proc

    monkeypatch.setattr(camera.asyncio, "create_subprocess_exec", _exec)
    stream = _rtsp_stream()
    first = await asyncio.wait_for(stream.__anext__(), timeout=5)
    assert _jpeg(1) in first

    started = time.monotonic()
    frames = await asyncio.wait_for(_collect(stream, limit=3), timeout=15)
    elapsed = time.monotonic() - started

    assert len(spawned) == 2
    assert spawned[0].terminated
    # About 0.2 s + one ~1 s poll; the bound only has to tell it from the 30 s
    # read timeout, with room for a loaded test machine.
    assert elapsed < 10, elapsed
    assert not any(s >= RECONNECT_DELAY for s in sleeps), sleeps
    assert frames == [_jpeg(n) for n in range(100, 103)]


async def test_a_silent_ffmpeg_without_a_switch_still_waits_the_full_read_timeout(rtsp, monkeypatch):
    """The read timeout is unchanged for everything but a switch."""
    clock, sessions, spawned, _sleeps = rtsp
    monkeypatch.setattr(camera, "_RTSP_READ_TIMEOUT", 1.5)
    # The short first-frame timeout (#4063) ends only a session without frames.
    profile = dataclasses.replace(camera.get_camera_profile("P2S"), rtsp_first_frame_timeout=0.3)
    monkeypatch.setattr(camera, "get_camera_profile", lambda _model: profile)
    monkeypatch.setattr(camera, "_RTSP_SWITCH_POLL_SECONDS", 0.2)
    sessions.append([])
    sessions.append([_jpeg(n) for n in range(100, 150)])
    real_exec = camera.asyncio.create_subprocess_exec

    async def _exec(*args, **kwargs):
        proc = await real_exec(*args, **kwargs)
        if len(spawned) == 1:
            proc.stdout = _SilentStdout([_jpeg(1)], clock)
        return proc

    monkeypatch.setattr(camera.asyncio, "create_subprocess_exec", _exec)
    stream = _rtsp_stream()
    await asyncio.wait_for(stream.__anext__(), timeout=5)

    started = time.monotonic()
    frames = await asyncio.wait_for(_collect(stream, limit=1), timeout=15)
    elapsed = time.monotonic() - started

    assert len(spawned) == 2
    # The whole (scaled) read timeout, not one 0.2 s poll. The read's deadline
    # is set after ``started``, so the lower bound holds on any machine; no
    # upper bound beyond the wait_for above.
    assert elapsed >= 1.5, elapsed
    assert frames == [_jpeg(100)]


def test_a_wall_clock_step_back_does_not_make_new_frames_stale(monkeypatch):
    """NTP stepping the clock back after a switch (#3870 review): the switch
    and frame times are monotonic, so a frame after the switch stays fresh."""
    monkeypatch.setattr(camera, "is_stream_active", lambda pid: True)
    camera_switch.note_switch(1)
    monkeypatch.setattr(camera.time, "time", lambda: 1_000.0)  # an hour or more back
    camera._store_built_in_frame(1, b"new", at=camera.time.time())
    assert camera.get_buffered_frame(1) == b"new"
