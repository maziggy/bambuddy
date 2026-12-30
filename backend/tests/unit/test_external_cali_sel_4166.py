"""The K-profile pick for a printer's one external spool (#4166).

A P1S on 01.11 refused `extrusion_cali_sel` for its external spool sent as
ams_id/tray_id 254, the form Bambu Studio used until March 2026. Current Bambu
Studio forces the one vt_tray to 255 and sends 255 for both ids. Bambuddy now
sends 255 and, when that is refused, the old 254 form once.
"""

import json
from unittest.mock import MagicMock

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.spool_assignment_notifications import _slot_label_from_global_tray
from backend.app.utils.tray_ids import TrayLayout


def _client(vt_tray: list[dict]) -> BambuMQTTClient:
    client = BambuMQTTClient(ip_address="10.0.0.1", serial_number="P1S", access_code="c", model="P1S")
    client._client = MagicMock()
    client.state.connected = True
    client.state.raw_data = {"vt_tray": vt_tray}
    return client


def _sent(client: BambuMQTTClient) -> list[dict]:
    return [json.loads(call.args[1])["print"] for call in client._client.publish.call_args_list]


def _answer(client: BambuMQTTClient, result: str, ams_id: int, tray_id: int) -> None:
    client._process_message(
        {
            "print": {
                "command": "extrusion_cali_sel",
                "cali_idx": 569,
                "filament_id": "GFL99",
                "nozzle_diameter": "0.4",
                "ams_id": ams_id,
                "tray_id": tray_id,
                "slot_id": 0,
                "sequence_id": "0",
                "reason": "",
                "result": result,
            }
        }
    )


SINGLE = [{"id": "254"}]
DUAL = [{"id": "254"}, {"id": "255"}]


def test_a_single_external_spool_is_sent_as_255():
    client = _client(SINGLE)
    assert client.extrusion_cali_sel(ams_id=255, tray_id=0, cali_idx=569, filament_id="GFL99")
    (sent,) = _sent(client)
    assert (sent["ams_id"], sent["tray_id"], sent["slot_id"]) == (255, 255, 0)


def test_a_refused_255_is_sent_once_more_as_254():
    client = _client(SINGLE)
    _answer(client, "fail", 255, 255)
    (retry,) = _sent(client)
    assert retry == {
        "command": "extrusion_cali_sel",
        "cali_idx": 569,
        "filament_id": "GFL99",
        "nozzle_diameter": "0.4",
        "ams_id": 254,
        "tray_id": 254,
        "slot_id": 0,
        "sequence_id": "0",
    }


@pytest.mark.parametrize("ams_id, tray_id", [(254, 254), (255, 254), (254, 255)])
def test_only_a_refused_255_255_is_retried(ams_id, tray_id):
    client = _client(SINGLE)
    _answer(client, "fail", ams_id, tray_id)
    assert _sent(client) == []


def test_an_accepted_255_is_not_retried():
    client = _client(SINGLE)
    _answer(client, "success", 255, 255)
    assert _sent(client) == []


def test_the_right_hand_spool_of_two_is_not_retried():
    client = _client(DUAL)
    _answer(client, "fail", 255, 255)
    assert _sent(client) == []


def test_a_refused_ams_slot_is_not_retried():
    client = _client(SINGLE)
    _answer(client, "fail", 0, 2)
    assert _sent(client) == []


def test_no_retry_while_disconnected():
    client = _client(SINGLE)
    client.state.connected = False
    _answer(client, "fail", 255, 255)
    assert _sent(client) == []


class TestSlotLabel:
    def test_one_external_spool_is_ext(self):
        layout = TrayLayout.from_units([], SINGLE)
        assert layout.single_external
        assert _slot_label_from_global_tray(254, layout) == "Ext"

    def test_two_external_spools_keep_left_and_right(self):
        layout = TrayLayout.from_units([], DUAL)
        assert not layout.single_external
        assert _slot_label_from_global_tray(254, layout) == "Ext-L"
        assert _slot_label_from_global_tray(255, layout) == "Ext-R"

    def test_the_layout_is_read_from_a_generator_too(self):
        assert TrayLayout.from_units([], (vt for vt in SINGLE)).single_external

    def test_without_external_data_it_stays_ext_l(self):
        assert _slot_label_from_global_tray(254, TrayLayout()) == "Ext-L"
