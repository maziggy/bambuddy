"""The USB camera list the camera settings pick a device from.

Only devices a USB camera can stream from are listed (streaming accepts
/dev/video0 to /dev/video99), and the listing, which runs v4l2-ctl for each
device, does not hold up the server while it runs.
"""

import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import AsyncClient

from backend.app.services import external_camera
from backend.app.services.external_camera import list_usb_cameras


def _devices(tmp_path: Path, *names: str) -> Path:
    for name in names:
        (tmp_path / name).touch()
    return tmp_path


def test_only_device_paths_streaming_accepts_are_listed(tmp_path):
    dev = _devices(tmp_path, "video0", "video12", "video100", "video05", "video-meta", "videoX")

    with (
        patch("backend.app.services.external_camera.shutil.which", return_value=None),
        patch.object(external_camera, "get_ffmpeg_path", return_value=None),
    ):
        cameras = list_usb_cameras(dev_dir=dev)

    assert [camera["device"] for camera in cameras] == ["/dev/video0", "/dev/video12"]


def test_paths_are_listed_as_dev_paths(tmp_path):
    """The entry names the device as the camera settings store it."""
    dev = _devices(tmp_path, "video2")

    with (
        patch("backend.app.services.external_camera.shutil.which", return_value=None),
        patch.object(external_camera, "get_ffmpeg_path", return_value=None),
    ):
        cameras = list_usb_cameras(dev_dir=dev)

    assert cameras == [{"device": "/dev/video2", "name": "video2", "capabilities": []}]


@pytest.mark.asyncio
async def test_the_listing_runs_off_the_event_loop(async_client: AsyncClient):
    seen: list[threading.Thread] = []

    def listing():
        seen.append(threading.current_thread())
        return [{"device": "/dev/video0", "name": "Webcam", "capabilities": ["capture"]}]

    with patch("backend.app.services.external_camera.list_usb_cameras", side_effect=listing):
        response = await async_client.get("/api/v1/printers/usb-cameras")

    assert response.status_code == 200
    assert response.json()["cameras"][0]["device"] == "/dev/video0"
    assert seen and seen[0] is not threading.main_thread()


def test_mjpeg_sizes_without_v4l2_ctl(tmp_path):
    dev = _devices(tmp_path, "video3")
    formats = """[video4linux2,v4l2 @ 0x1] Raw       :     yuyv422 :           YUYV 4:2:2 : 640x360
[video4linux2,v4l2 @ 0x1] Compressed:       mjpeg :          Motion-JPEG : 1280x720 1920x1080 1280x720
[video4linux2,v4l2 @ 0x1] Compressed:        h264 :                 H264 : 3840x2160
[video4linux2,v4l2 @ 0x1] Compressed:       mjpeg :          Motion-JPEG : 320x240 - 2560x1440
"""
    with (
        patch("shutil.which", return_value=None),
        patch.object(external_camera, "get_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
        patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stderr=formats)) as probe,
    ):
        (camera,) = list_usb_cameras(dev_dir=dev)

    assert probe.call_args.args[0][-4:] == ["-list_formats", "all", "-i", "/dev/video3"]
    assert camera["mjpeg_sizes"] == ["1280x720", "1920x1080"]
    assert camera["capabilities"] == ["capture"]


def test_probe_timeout_keeps_the_device(tmp_path):
    dev = _devices(tmp_path, "video0")
    with (
        patch("shutil.which", return_value=None),
        patch.object(external_camera, "get_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 3)),
    ):
        assert list_usb_cameras(dev_dir=dev) == [{"device": "/dev/video0", "name": "video0", "capabilities": []}]


@pytest.mark.parametrize(
    "query", ["?", "?mjpeg=", "?mjpeg=0x720", "?mjpeg=1920x1080&foo=1", "?mjpeg=1x2\n", "?size=hd"]
)
def test_invalid_usb_modes_are_rejected(query):
    with patch.object(Path, "exists", return_value=True):
        assert external_camera._usb_input_args("/dev/video0" + query) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "?mjpeg=1920x1080"])
async def test_live_and_still_capture_request_the_same_input(suffix):
    with (
        patch.object(Path, "exists", return_value=True),
        patch.object(external_camera, "get_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
        patch("asyncio.create_subprocess_exec", side_effect=OSError("camera busy")) as start,
    ):
        url = "/dev/video2" + suffix
        await external_camera._capture_usb_frame(url, timeout=1)
        assert [frame async for frame in external_camera._stream_usb(url, 15)] == []

    assert start.await_count == 2
    mode = ["-input_format", "mjpeg", "-video_size", "1920x1080"] if suffix else []
    for call, rate in zip(start.await_args_list, [[], ["-framerate", "15"]], strict=True):
        args = list(call.args)
        assert args[1 : args.index("-i") + 2] == ["-f", "v4l2", *rate, *mode, "-i", "/dev/video2"]
