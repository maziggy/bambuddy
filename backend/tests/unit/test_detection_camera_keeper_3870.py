"""Switch back to the detection camera when nobody watches the other one (#3870).

With the per-printer opt-in, a print whose live view was left on the camera
detection does not read goes back to the detection camera once that has
lasted a minute with no Bambuddy viewer on the printer's stream. A fake clock
drives the grace period; nothing sleeps.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import camera_switch, detection_camera_keeper as keeper_module
from backend.app.services.detection_camera_keeper import GRACE_SECONDS, DetectionCameraKeeper


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _printer(**overrides):
    fields = {
        "id": 1,
        "detection_camera_at_print_start": True,
        "detection_camera": None,
        "external_camera_enabled": False,
        "external_camera_url": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _state(live=5, cams=(4, 5), state="RUNNING", connected=True, gcode_file="/sdcard/benchy.gcode.3mf"):
    return SimpleNamespace(
        connected=connected,
        state=state,
        liveview_camera=live,
        liveview_cameras=list(cams),
        gcode_file=gcode_file,
        subtask_name="benchy",
    )


class Client:
    """Switches when told to, or not (``confirms=False``), or cannot send."""

    def __init__(self, state, *, sends=True, confirms=True):
        self.state = state
        self.sends = sends
        self.confirms = confirms
        self.sent: list[int] = []

    def set_liveview_camera(self, camera: int) -> bool:
        self.sent.append(camera)
        if self.sends and self.confirms:
            self.state.liveview_camera = camera
        return self.sends


class Harness:
    def __init__(self, *, printer=None, state=None, viewers=0, watched=True, client=None, snapshot_age=None):
        self.clock = Clock()
        self.keeper = DetectionCameraKeeper(clock=self.clock)
        self.printer = printer if printer is not None else _printer()
        self.state = state if state is not None else _state()
        self.viewers = viewers
        self.watched = watched
        # Seconds since printer 1's last /camera/snapshot; None: never.
        self.snapshot_age = snapshot_age
        self.client = client or Client(self.state)
        self.loads = 0

    async def tick_at(self, seconds: float):
        """Run the check ``seconds`` after the harness started."""
        self.clock.now = 1000.0 + seconds
        pm = MagicMock()
        pm.get_all_statuses.return_value = {1: self.state}
        pm.get_client.return_value = self.client

        async def load(ids):
            self.loads += 1
            return {self.printer.id: self.printer} if self.printer.id in ids else {}

        with (
            patch.object(keeper_module, "printer_manager", pm),
            patch.object(keeper_module, "get_subscriber_count", lambda key: self.viewers if key == "printer-1" else 0),
            patch.object(keeper_module, "_load_printers", load),
            patch.object(keeper_module, "detection_watches", AsyncMock(return_value=lambda pid: self.watched)),
            patch.object(keeper_module, "CONFIRM_TIMEOUT", 0.05),
            patch(
                "backend.app.api.routes.camera.seconds_since_snapshot",
                lambda pid: self.snapshot_age if pid == 1 else None,
            ),
        ):
            await self.keeper.tick()

    @property
    def sent(self) -> list[int]:
        return self.client.sent


@pytest.fixture(autouse=True)
def _no_switches():
    camera_switch.reset()
    yield
    camera_switch.reset()


@pytest.mark.asyncio
async def test_switches_back_after_the_grace_with_nobody_watching(caplog):
    h = Harness()
    await h.tick_at(0)
    await h.tick_at(GRACE_SECONDS - 1)
    assert h.sent == []

    with caplog.at_level("INFO", logger=keeper_module.__name__):
        await h.tick_at(GRACE_SECONDS)

    assert h.sent == [4]
    assert h.state.liveview_camera == 4
    # Recorded like any switch, so the stream drops the old camera's frames
    assert camera_switch.switched_at(1) is not None
    assert "switched back to chamber for failure detection (nobody watching)" in caplog.text


@pytest.mark.asyncio
async def test_a_snapshot_viewer_holds_it_until_its_snapshots_stop():
    """A Cam Wall tile in snapshot mode polls /camera/snapshot and is on no
    stream: it still watches the printer (#3870)."""
    h = Harness(snapshot_age=5.0)
    await h.tick_at(0)
    await h.tick_at(GRACE_SECONDS + 30)
    assert h.sent == []

    # The wall closed: its last snapshot ages past the window.
    h.snapshot_age = keeper_module.SNAPSHOT_VIEWER_SECONDS + 1
    await h.tick_at(GRACE_SECONDS + 40)
    await h.tick_at(2 * GRACE_SECONDS + 40)
    assert h.sent == [4]


@pytest.mark.asyncio
async def test_switches_back_to_birdseye_when_detection_reads_it():
    h = Harness(printer=_printer(detection_camera="birdseye"), state=_state(live=4))
    await h.tick_at(0)
    await h.tick_at(GRACE_SECONDS)
    assert h.sent == [5]


@pytest.mark.asyncio
async def test_a_viewer_holds_it_and_leaving_starts_the_grace_over():
    h = Harness()
    await h.tick_at(0)
    h.viewers = 1
    await h.tick_at(30)
    await h.tick_at(GRACE_SECONDS + 30)
    assert h.sent == []

    h.viewers = 0
    await h.tick_at(GRACE_SECONDS + 40)  # the grace starts here
    await h.tick_at(2 * GRACE_SECONDS + 39)
    assert h.sent == []
    await h.tick_at(2 * GRACE_SECONDS + 40)
    assert h.sent == [4]


@pytest.mark.asyncio
async def test_back_on_the_detection_camera_resets_the_grace():
    h = Harness()
    await h.tick_at(0)
    h.state.liveview_camera = 4  # someone switched back themselves
    await h.tick_at(30)
    h.state.liveview_camera = 5  # and away again
    await h.tick_at(40)
    await h.tick_at(GRACE_SECONDS + 39)
    assert h.sent == []
    await h.tick_at(GRACE_SECONDS + 40)
    assert h.sent == [4]


@pytest.mark.asyncio
async def test_no_viewer_check_while_a_viewer_is_connected():
    h = Harness(viewers=2)
    for seconds in (0, GRACE_SECONDS, 3 * GRACE_SECONDS):
        await h.tick_at(seconds)
    assert h.sent == []
    # Nothing printing unwatched: no query either
    assert h.loads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness_args"),
    [
        pytest.param({"printer": _printer(detection_camera_at_print_start=False)}, id="opt-in-off"),
        pytest.param({"printer": _printer(detection_camera_at_print_start=None)}, id="opt-in-unset"),
        pytest.param({"state": _state(state="IDLE")}, id="not-printing"),
        pytest.param({"state": _state(state="FINISH")}, id="finished"),
        pytest.param({"state": _state(state="PAUSE")}, id="paused"),
        pytest.param({"state": _state(live=4, cams=(4,))}, id="single-camera"),
        pytest.param({"state": _state(live=None)}, id="live-camera-unknown"),
        pytest.param({"state": _state(connected=False)}, id="disconnected"),
        pytest.param(
            {"printer": _printer(external_camera_enabled=True, external_camera_url="rtsp://192.0.2.5/live")},
            id="external-camera",
        ),
        pytest.param({"watched": False}, id="detection-disabled"),
        pytest.param({"state": _state(live=4)}, id="already-on-the-chamber"),
        pytest.param(
            {"printer": _printer(detection_camera="birdseye"), "state": _state(live=5)}, id="already-on-birdseye"
        ),
        pytest.param({"state": _state(gcode_file="/usr/etc/print/auto_cali_for_user.gcode")}, id="printer-own-job"),
    ],
)
async def test_never_switches(harness_args):
    h = Harness(**harness_args)
    for seconds in (0, GRACE_SECONDS, 2 * GRACE_SECONDS, 10 * GRACE_SECONDS):
        await h.tick_at(seconds)
    assert h.sent == []


@pytest.mark.asyncio
async def test_preparing_counts_as_printing():
    h = Harness(state=_state(state="PREPARE"))
    await h.tick_at(0)
    await h.tick_at(GRACE_SECONDS)
    assert h.sent == [4]


@pytest.mark.asyncio
async def test_a_pause_resets_the_grace():
    """A paused print may be someone looking (or the plate check's pause)."""
    h = Harness()
    await h.tick_at(0)
    h.state.state = "PAUSE"
    await h.tick_at(30)
    h.state.state = "RUNNING"
    await h.tick_at(40)
    await h.tick_at(GRACE_SECONDS + 39)
    assert h.sent == []
    await h.tick_at(GRACE_SECONDS + 40)
    assert h.sent == [4]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sends", "wording"), [(True, "was not confirmed"), (False, "could not be sent")])
async def test_a_failed_switch_is_tried_again_only_after_another_grace(sends, wording, caplog):
    state = _state()
    h = Harness(state=state, client=Client(state, sends=sends, confirms=False))
    await h.tick_at(0)
    with caplog.at_level("INFO", logger=keeper_module.__name__):
        await h.tick_at(GRACE_SECONDS)
    assert h.sent == [4]
    assert wording in caplog.text
    assert "retrying in 60 s" in caplog.text
    assert camera_switch.switched_at(1) is None

    for seconds in (GRACE_SECONDS + 10, GRACE_SECONDS + 30, 2 * GRACE_SECONDS - 1):
        await h.tick_at(seconds)
    assert h.sent == [4]

    await h.tick_at(2 * GRACE_SECONDS)
    assert h.sent == [4, 4]


@pytest.mark.asyncio
async def test_switching_away_again_starts_a_new_grace():
    h = Harness()
    await h.tick_at(0)
    await h.tick_at(GRACE_SECONDS)
    assert h.sent == [4]

    await h.tick_at(GRACE_SECONDS + 10)  # on the chamber: nothing to do
    h.state.liveview_camera = 5  # Studio switched to BirdsEye and left
    await h.tick_at(GRACE_SECONDS + 20)
    await h.tick_at(2 * GRACE_SECONDS + 19)
    assert h.sent == [4]
    await h.tick_at(2 * GRACE_SECONDS + 20)
    assert h.sent == [4, 4]


@pytest.mark.asyncio
async def test_a_failing_check_does_not_end_the_loop():
    keeper = DetectionCameraKeeper()
    calls = 0

    async def tick():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database gone")
        raise keeper_module.asyncio.CancelledError

    async def no_sleep(_seconds):
        return None

    with (
        patch.object(keeper, "tick", tick),
        patch.object(keeper_module.asyncio, "sleep", no_sleep),
        pytest.raises(keeper_module.asyncio.CancelledError),
    ):
        await keeper._loop()
    assert calls == 2


def _settings(**overrides):
    obico = {"enabled": False, "ml_url": "http://ml:3333", "enabled_printers": None}
    octo = {"enabled": False, "api_key": "key", "enabled_printers": None}
    obico.update(overrides.get("obico", {}))
    octo.update(overrides.get("octo", {}))
    return obico, octo


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("obico", "octo", "watched"),
    [
        pytest.param({}, {}, {1: False, 2: False}, id="no-provider"),
        pytest.param({"enabled": True}, {}, {1: True, 2: True}, id="obico-all-printers"),
        pytest.param({"enabled": True, "enabled_printers": {2}}, {}, {1: False, 2: True}, id="obico-some-printers"),
        pytest.param({"enabled": True, "ml_url": ""}, {}, {1: False, 2: False}, id="obico-without-url"),
        pytest.param({}, {"enabled": True, "enabled_printers": {1}}, {1: True, 2: False}, id="octoeverywhere"),
        pytest.param({}, {"enabled": True, "api_key": ""}, {1: False, 2: False}, id="octoeverywhere-without-key"),
    ],
)
async def test_detection_watches_the_printers_an_active_provider_monitors(obico, octo, watched):
    from backend.app.services.obico_detection import obico_detection_service
    from backend.app.services.octoeverywhere_detection import octoeverywhere_detection_service

    obico_settings, octo_settings = _settings(obico=obico, octo=octo)
    with (
        patch.object(obico_detection_service, "_load_settings", AsyncMock(return_value=obico_settings)),
        patch.object(octoeverywhere_detection_service, "_load_settings", AsyncMock(return_value=octo_settings)),
    ):
        watches = await keeper_module.detection_watches()
    assert {pid: watches(pid) for pid in watched} == watched


def _named_like_a_calibration(gcode_file="/sdcard/pa_line_calib_mode.gcode.3mf"):
    state = _state(gcode_file=gcode_file)
    state.subtask_name = "pa_line_calib_mode"
    return state


@pytest.mark.asyncio
async def test_a_dispatched_print_named_like_a_calibration_is_still_kept():
    """Print start counts a print Bambuddy dispatched as a user's print, whatever
    its name: the keeper takes that answer rather than judging the name alone."""
    h = Harness(state=_named_like_a_calibration())
    pm = MagicMock()
    pm.get_status.return_value = h.state
    with patch.object(keeper_module, "printer_manager", pm):
        h.keeper.note_user_print(1)

    await h.tick_at(0)
    await h.tick_at(GRACE_SECONDS)
    assert h.sent == [4]


@pytest.mark.asyncio
async def test_a_user_print_noted_for_another_file_does_not_cover_the_next_job():
    h = Harness(state=_state())
    pm = MagicMock()
    pm.get_status.return_value = h.state
    with patch.object(keeper_module, "printer_manager", pm):
        h.keeper.note_user_print(1)
    # The printer's own calibration runs next on the same printer.
    calibration = _named_like_a_calibration()
    h.state.gcode_file, h.state.subtask_name = calibration.gcode_file, calibration.subtask_name

    await h.tick_at(0)
    await h.tick_at(GRACE_SECONDS)
    assert h.sent == []


def test_forgetting_a_printer_drops_its_user_print():
    keeper = DetectionCameraKeeper()
    pm = MagicMock()
    pm.get_status.return_value = _state()
    with patch.object(keeper_module, "printer_manager", pm):
        keeper.note_user_print(1)
    keeper.forget_printer(1)
    assert keeper._user_prints == {}
