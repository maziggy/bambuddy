"""The printer's live-view cameras, from its ipcam report (#3870)."""

import json
from unittest.mock import MagicMock

from backend.app.services.bambu_mqtt import BambuMQTTClient, PrinterState
from backend.app.services.printer_manager import printer_state_to_dict
from backend.app.utils.printer_cameras import (
    BIRDSEYE,
    CHAMBER,
    camera_id,
    camera_name,
    exposed_cameras,
    parse_camera_ids,
)


def test_names_and_ids():
    assert camera_name(4) == CHAMBER
    assert camera_name(5) == BIRDSEYE
    assert camera_name(1) is None  # internal calibration camera
    assert camera_name(None) is None
    assert camera_id("birdseye") == 5
    assert camera_id("chamber") == 4
    assert camera_id("nozzle") is None


def test_parse_ignores_junk():
    assert parse_camera_ids([5, 4]) == [5, 4]
    assert parse_camera_ids([5, "4", True, None, 4.0]) == [5]
    assert parse_camera_ids("5,4") == []


def test_exposed_cameras_chamber_first_and_known_only():
    assert exposed_cameras([5, 4]) == [CHAMBER, BIRDSEYE]
    assert exposed_cameras([1, 5, 4]) == [CHAMBER, BIRDSEYE]
    assert exposed_cameras([4]) == [CHAMBER]
    assert exposed_cameras([]) == []


def _client():
    return BambuMQTTClient(ip_address="127.0.0.1", serial_number="TEST", access_code="00000000")


def test_ipcam_report_sets_state():
    client = _client()
    client._update_state({"ipcam": {"current_liveview": 5, "support_liveview_cams": [5, 4], "cam_present": [1, 5, 4]}})
    assert client.state.liveview_camera == 5
    assert client.state.liveview_cameras == [5, 4]


def test_liveview_change_fires_callback_only_on_a_change():
    seen: list[int | None] = []
    client = _client()
    client.on_liveview_change = seen.append
    # first value: not a switch
    client._update_state({"ipcam": {"current_liveview": 4, "support_liveview_cams": [5, 4]}})
    client._update_state({"ipcam": {"current_liveview": 4}})
    client._update_state({"ipcam": {"current_liveview": 5}})
    assert seen == [5]


def test_liveview_change_on_a_single_camera_printer_is_no_switch():
    """Nothing to switch between, so nothing restarts the stream or drops frames."""
    seen: list[int | None] = []
    client = _client()
    client.on_liveview_change = seen.append
    client._update_state({"ipcam": {"current_liveview": 4, "support_liveview_cams": [4]}})
    client._update_state({"ipcam": {"current_liveview": 5}})
    client._update_state({"ipcam": {"current_liveview": 4, "support_liveview_cams": []}})
    assert seen == []
    assert client.state.liveview_camera == 4  # the state still follows the report


def test_set_liveview_camera_sends_what_studio_sends():
    client = _client()
    client._client = MagicMock()
    client.state.connected = True

    assert client.set_liveview_camera(5) is True

    topic, payload = client._client.publish.call_args[0][:2]
    assert topic == client.topic_publish
    sent = json.loads(payload)["camera"]
    assert sent["command"] == "change_liveview_cam_idx"
    assert isinstance(sent["sequence_id"], str) and sent["sequence_id"].isdigit()
    assert sent["camera_id"] == 5
    assert sent["peer_name"] == "studio"
    assert sent["version"] == 1


def test_set_liveview_camera_when_disconnected_sends_nothing():
    client = _client()
    client._client = MagicMock()
    client.state.connected = False

    assert client.set_liveview_camera(5) is False
    client._client.publish.assert_not_called()


def test_report_without_liveview_keeps_state():
    client = _client()
    client._update_state({"ipcam": {"current_liveview": 5, "support_liveview_cams": [5, 4]}})
    client._update_state({"ipcam": {"ipcam_record": "enable"}})
    assert client.state.liveview_camera == 5
    assert client.state.liveview_cameras == [5, 4]


def test_state_dict_carries_cameras():
    state = PrinterState()
    state.liveview_cameras = [5, 4]
    state.liveview_camera = 5
    out = printer_state_to_dict(state)
    assert out["cameras"] == ["chamber", "birdseye"]
    assert out["active_camera"] == "birdseye"


def test_state_dict_default_has_no_cameras():
    out = printer_state_to_dict(PrinterState())
    assert out["cameras"] == []
    assert out["active_camera"] is None
