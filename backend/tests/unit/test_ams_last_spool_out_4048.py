"""Taking the last spool out of the AMS empties its slot (#4048).

A printer shutting down sends one last report with tray_exist_bits 0 and
power_on_flag false, and that report must not clear the slots (#765). The H3C,
H2C and X1C send power_on_flag false in normal use too, so taking out the last
spool looked the same and the slot kept its spool until another was loaded.
An all-zero report now counts once the printer keeps reporting after it.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from backend.app.services.bambu_mqtt import AllZeroExistBitsHold, BambuMQTTClient

LOADED = {
    "ams": [{"id": "0", "tray": [{"id": "1", "tray_type": "ABS", "tray_color": "000000FF", "remain": 80}]}],
    "tray_exist_bits": "2",
    "power_on_flag": False,
}
NONE_LEFT = {
    "ams": [{"id": "0", "tray": [{"id": "1", "tray_type": "ABS"}]}],
    "tray_exist_bits": "0",
    "power_on_flag": False,
}


@pytest.fixture
def client():
    return BambuMQTTClient(ip_address="192.168.1.100", serial_number="TEST4048", access_code="12345678")


@pytest.fixture
def clock():
    now = [1000.0]
    with patch("backend.app.services.bambu_mqtt.time.monotonic", lambda: now[0]):
        yield now


def _report(client, ams=None):
    payload = {"print": {"command": "push_status", "nozzle_temper": 25}}
    if ams is not None:
        payload["print"]["ams"] = ams
    msg = MagicMock(topic=client.topic_subscribe, payload=json.dumps(payload).encode())
    client._on_message(None, None, msg)


def _slot(client):
    return client.state.raw_data["ams"][0]["tray"][0]


def test_the_report_alone_keeps_the_spool(client, clock):
    """A shutdown: the all-zero report, then nothing more."""
    _report(client, LOADED)
    _report(client, NONE_LEFT)
    clock[0] += 60
    assert _slot(client)["tray_type"] == "ABS"


def test_a_report_soon_after_keeps_it_still(client, clock):
    _report(client, LOADED)
    _report(client, NONE_LEFT)
    clock[0] += AllZeroExistBitsHold.CONFIRM_AFTER - 1
    _report(client)
    assert _slot(client)["tray_type"] == "ABS"


def test_the_printer_reporting_on_empties_the_slot(client, clock):
    changes = []
    client.on_ams_change = changes.append
    _report(client, LOADED)
    _report(client, NONE_LEFT)
    clock[0] += AllZeroExistBitsHold.CONFIRM_AFTER
    _report(client)

    assert _slot(client)["tray_type"] == ""
    assert _slot(client)["exists"] is False
    assert changes, "the inventory must hear about the empty slot"

    # The printer keeps echoing the old tray: the slot stays empty, no flicker.
    _report(client, NONE_LEFT)
    assert _slot(client)["tray_type"] == ""


def test_a_spool_back_in_time_cancels_it(client, clock):
    _report(client, LOADED)
    _report(client, NONE_LEFT)
    _report(client, LOADED)
    clock[0] += AllZeroExistBitsHold.CONFIRM_AFTER
    _report(client)
    assert _slot(client)["tray_type"] == "ABS"


def test_a_reconnect_starts_over(client, clock):
    """The printer shut down and came back: the old report is not confirmed by
    whatever the new connection sends first."""
    _report(client, LOADED)
    _report(client, NONE_LEFT)
    paho = MagicMock()
    paho.subscribe.return_value = (0, 1)
    client._on_connect(paho, None, None, 0)
    clock[0] += AllZeroExistBitsHold.CONFIRM_AFTER
    _report(client)
    assert _slot(client)["tray_type"] == "ABS"


def test_hold_passes_other_reports_through():
    hold = AllZeroExistBitsHold()
    assert hold.power_on_flag("2", False, 0) is False
    assert hold.power_on_flag("0", True, 0) is True
    assert hold.power_on_flag(None, False, 0) is False
    assert not hold.held


@pytest.mark.parametrize("confirmed, kept", [(False, True), (True, False)])
def test_the_vp_follows_the_clients_decision(confirmed, kept):
    from backend.app.services.virtual_printer.mqtt_bridge import MQTTBridge

    target = MagicMock()
    target.exist_bits_hold.confirmed = confirmed
    bridge = MQTTBridge(
        vp_id=1,
        vp_name="vp",
        vp_serial="VPSERIAL",
        target_printer_id=1,
        mqtt_server=MagicMock(),
        printer_manager=MagicMock(),
    )
    bridge._target_client = target
    bridge._target_serial = "SN4048"
    for ams in (LOADED, NONE_LEFT):
        bridge._on_printer_raw(
            "device/SN4048/report", json.dumps({"print": {"command": "push_status", "ams": ams}}).encode()
        )
    tray = bridge.get_latest_print_state()["ams"]["ams"][0]["tray"][0]
    assert (tray["tray_type"] == "ABS") is kept
