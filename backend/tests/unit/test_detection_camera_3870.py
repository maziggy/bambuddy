"""Failure detection only reads its own camera, and pauses otherwise (#3870)."""

from types import SimpleNamespace

import pytest

from backend.app.services import failure_detection_camera as fdc


class _Session:
    def __init__(self, printer):
        self.printer = printer

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, _model, _pid):
        return self.printer


def _printer(**kw):
    base = {
        "external_camera_enabled": False,
        "external_camera_url": None,
        "detection_camera": None,
        "ip_address": "127.0.0.1",
        "access_code": "x",
        "model": "H3C",
    }
    return SimpleNamespace(**{**base, **kw})


def _state(live, cams=(5, 4)):
    return SimpleNamespace(liveview_camera=live, liveview_cameras=list(cams))


@pytest.mark.asyncio
async def test_birdseye_live_pauses_chamber_detection(monkeypatch):
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: _state(5))
    with pytest.raises(fdc.CameraNotLiveError) as err:
        await fdc.capture_detection_frame(1, session_factory=lambda: _Session(_printer()))
    assert (err.value.wanted, err.value.live) == ("chamber", "birdseye")


@pytest.mark.asyncio
async def test_birdseye_detection_reads_birdseye(monkeypatch):
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: _state(5))
    monkeypatch.setattr("backend.app.api.routes.camera.is_stream_active", lambda pid: True)
    monkeypatch.setattr("backend.app.api.routes.camera.try_get_active_buffered_frame", lambda pid: b"jpeg")
    frame = await fdc.capture_detection_frame(
        1, session_factory=lambda: _Session(_printer(detection_camera="birdseye"))
    )
    assert frame == b"jpeg"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [None, _state(None), _state(4, cams=(4,)), _state(4, cams=())])
async def test_single_camera_or_unknown_is_unchanged(monkeypatch, state):
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: state)
    monkeypatch.setattr("backend.app.api.routes.camera.is_stream_active", lambda pid: True)
    monkeypatch.setattr("backend.app.api.routes.camera.try_get_active_buffered_frame", lambda pid: b"jpeg")
    assert await fdc.capture_detection_frame(1, session_factory=lambda: _Session(_printer())) == b"jpeg"


@pytest.mark.asyncio
async def test_external_camera_ignores_live_view(monkeypatch):
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: _state(5))
    monkeypatch.setattr("backend.app.api.routes.camera.live_frame_for_capture", lambda pid: (True, b"ext"))
    printer = _printer(external_camera_enabled=True, external_camera_url="rtsp://x")
    assert await fdc.capture_detection_frame(1, session_factory=lambda: _Session(printer)) == b"ext"


@pytest.mark.asyncio
async def test_unknown_camera_ids_are_ignored(monkeypatch):
    # [4, 6]: only one camera Bambuddy offers, so nothing to pause for.
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: _state(6, cams=(4, 6)))
    monkeypatch.setattr("backend.app.api.routes.camera.is_stream_active", lambda pid: True)
    monkeypatch.setattr("backend.app.api.routes.camera.try_get_active_buffered_frame", lambda pid: b"jpeg")
    printer = _printer(detection_camera="birdseye")
    assert await fdc.capture_detection_frame(1, session_factory=lambda: _Session(printer)) == b"jpeg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("printer", "state", "view"),
    [
        (_printer(detection_camera="birdseye"), _state(5), "birdseye"),
        (_printer(), _state(4), "chamber"),
        # Not yet reported: the camera detection reads, so an unreported live
        # camera never binds the print to the other camera's baseline.
        (_printer(), _state(None), "chamber"),
        (_printer(detection_camera="birdseye"), _state(None), "birdseye"),
        # One camera Bambuddy offers: nothing to pause for, and the view is
        # still the camera detection is set to.
        (_printer(detection_camera="birdseye"), _state(6, cams=(4, 6)), "birdseye"),
    ],
)
async def test_the_caller_learns_which_view_the_frame_shows(monkeypatch, printer, state, view):
    """Detection keeps its long-term state per view (#3870)."""
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: state)
    monkeypatch.setattr("backend.app.api.routes.camera.is_stream_active", lambda pid: True)
    monkeypatch.setattr("backend.app.api.routes.camera.try_get_active_buffered_frame", lambda pid: b"jpeg")
    seen: list[str] = []
    await fdc.capture_detection_frame(1, session_factory=lambda: _Session(printer), on_view=seen.append)
    assert seen == [view]


@pytest.mark.asyncio
async def test_an_external_cameras_view_is_its_own(monkeypatch):
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: _state(5))
    monkeypatch.setattr("backend.app.api.routes.camera.live_frame_for_capture", lambda pid: (True, b"ext"))
    printer = _printer(external_camera_enabled=True, external_camera_url="rtsp://x")
    seen: list[str] = []
    await fdc.capture_detection_frame(1, session_factory=lambda: _Session(printer), on_view=seen.append)
    assert seen == ["external"]


@pytest.mark.asyncio
async def test_a_paused_camera_names_no_view(monkeypatch):
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: _state(5))
    seen: list[str] = []
    with pytest.raises(fdc.CameraNotLiveError):
        await fdc.capture_detection_frame(1, session_factory=lambda: _Session(_printer()), on_view=seen.append)
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("switched", "expected"), [(False, b"fresh"), (True, None)])
async def test_a_switch_during_a_fresh_capture_drops_the_frame(monkeypatch, switched, expected):
    """The frame may show the other camera: scored against this view's baseline
    it would bend it (#3870). The poll is skipped instead."""
    from backend.app.services import camera_switch

    camera_switch.reset()
    monkeypatch.setattr(fdc.printer_manager, "get_status", lambda pid: _state(4))
    monkeypatch.setattr("backend.app.api.routes.camera.is_stream_active", lambda pid: False)

    async def capture(**_kw):
        if switched:
            camera_switch.note_switch(1)
        return b"fresh"

    monkeypatch.setattr("backend.app.services.camera.capture_camera_frame_bytes", capture)
    try:
        frame = await fdc.capture_detection_frame(1, session_factory=lambda: _Session(_printer()))
    finally:
        camera_switch.reset()
    assert frame == expected
