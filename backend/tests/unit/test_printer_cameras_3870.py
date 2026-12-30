"""The printer's live-view cameras, from its ipcam report (#3870)."""

import json
from unittest.mock import MagicMock

import pytest

from backend.app.services import camera_switch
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


def _switches_after(*reports: dict, clients: int = 1) -> int:
    """How many of the reports counted as a switch, over one client or a new one per report."""
    camera_switch.reset()
    switches = 0
    client = None
    try:
        for report in reports:
            if client is None or clients > 1:
                client = _client()
                client.on_liveview_camera = lambda camera: camera_switch.note_report(1, camera)
            before = camera_switch.switched_at(1)
            client._update_state({"ipcam": report})
            switches += camera_switch.switched_at(1) != before
        return switches
    finally:
        camera_switch.reset()


BOTH = [5, 4]


@pytest.mark.parametrize(
    ("reports", "clients", "switches"),
    [
        pytest.param([{"current_liveview": 4, "support_liveview_cams": BOTH}], 1, 0, id="first-report"),
        pytest.param(
            [{"current_liveview": 4, "support_liveview_cams": BOTH}, {"current_liveview": 4}, {"current_liveview": 5}],
            1,
            1,
            id="one-switch",
        ),
        # The camera came before the list that says there are two.
        pytest.param(
            [{"current_liveview": 4}, {"support_liveview_cams": BOTH}, {"current_liveview": 5}], 1, 1, id="list-later"
        ),
        pytest.param(
            [
                {"current_liveview": 4, "support_liveview_cams": BOTH},
                {"current_liveview": None},
                {"current_liveview": 5},
            ],
            1,
            1,
            id="through-an-unreadable-report",
        ),
        pytest.param(
            [
                {"current_liveview": 4, "support_liveview_cams": BOTH},
                {"current_liveview": None},
                {"current_liveview": 4},
            ],
            1,
            0,
            id="unreadable-then-the-same",
        ),
        # Connect, or an edited address: the view was switched while no client listened.
        pytest.param(
            [
                {"current_liveview": 4, "support_liveview_cams": BOTH},
                {"current_liveview": 5, "support_liveview_cams": BOTH},
            ],
            2,
            1,
            id="across-a-new-client",
        ),
    ],
)
def test_a_switch_is_noted_once(reports, clients, switches):
    assert _switches_after(*reports, clients=clients) == switches


def test_liveview_change_on_a_single_camera_printer_is_no_switch():
    """Nothing to switch between, so nothing restarts the stream or drops frames."""
    seen: list[int | None] = []
    client = _client()
    client.on_liveview_camera = seen.append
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
