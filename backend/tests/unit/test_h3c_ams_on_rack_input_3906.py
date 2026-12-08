"""An AMS plugged into an AMS 3H input on the H3C (#3906).

The AMS 3H and the AMS on its input both report a bare slot: tray_now "2" is
slot 2 of either. The extruder's snow names the unit ((ams_id << 8) | slot),
and the print's mapping does too. Taken from the reporter's push (H3C fw
01.01.03.00): AMS-A (unit 0) on input 1, printing from AMS-A slot 3 with
tray_now "2", snow 2, mapping [65535, 2].
"""

import copy

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.printer_manager import resolve_expected_tray
from backend.app.utils.tray_ids import TrayLayout


def _tray(slot: int, kind: str, colour: str) -> dict:
    return {"id": str(slot), "state": 11, "tray_type": kind, "tray_color": colour, "remain": -1}


FRAME = {
    "command": "push_status",
    "ams": {
        "tray_now": "2",
        "tray_pre": "2",
        "tray_tar": "2",
        "ams_exist_bits": "2001",
        "tray_exist_bits": "1de000000f",
        "ams": [
            {
                "id": "0",
                "info": "50002003",
                "tray": [_tray(k, "PETG", "000000FF") for k in range(4)],
            },
            {
                "id": "32",
                "info": "240002006",
                "tray": [_tray(k, "PLA", "E24585FF") for k in range(9)],
            },
        ],
    },
    "mapping": [65535, 2],
    "device": {"extruder": {"state": 1, "info": [{"id": 0, "snow": 2, "spre": 2, "star": 2}]}},
}


def _frame(tray_now: str = "2", snow: int | None = 2) -> dict:
    frame = copy.deepcopy(FRAME)
    frame["ams"]["tray_now"] = tray_now
    if snow is None:
        del frame["device"]
    else:
        frame["device"]["extruder"]["info"][0]["snow"] = snow
    return frame


def _client() -> BambuMQTTClient:
    return BambuMQTTClient(ip_address="10.0.0.1", serial_number="H3C", access_code="c", model="H3C")


def _ingested(frame: dict) -> BambuMQTTClient:
    client = _client()
    client._process_message({"print": frame})
    return client


class TestTrayNow:
    def test_snow_on_the_ams_names_its_tray(self):
        assert _ingested(_frame()).state.tray_now == 2

    def test_snow_on_the_ams3h_keeps_the_rack_slot(self):
        assert _ingested(_frame(snow=(32 << 8) | 2)).state.tray_now == 30

    def test_an_empty_snow_leaves_the_slot_on_the_rack(self):
        assert _ingested(_frame(snow=0xFFFF)).state.tray_now == 30

    def test_without_snow_the_slot_stays_on_the_rack(self):
        assert _ingested(_frame(snow=None)).state.tray_now == 30

    def test_an_earlier_snow_counts_only_while_it_agrees(self):
        client = _ingested(_frame())
        assert client.state.tray_now == 2
        # A bare AMS push, no extruder data: snow 2 still names slot 2 ...
        client._process_message({"print": {"ams": {"tray_now": "2"}}})
        assert client.state.tray_now == 2
        # ... but not slot 3, which is the rack's.
        client._process_message({"print": {"ams": {"tray_now": "3"}}})
        assert client.state.tray_now == 31

    def test_the_print_start_seeds_the_ams_tray(self):
        idle = _frame()
        idle["gcode_state"] = "IDLE"
        client = _ingested(idle)
        frame = _frame()
        frame.update(gcode_state="RUNNING", gcode_file="part.3mf", subtask_name="part")
        frame["layer_num"] = 0
        client._process_message({"print": frame})
        assert client.state.tray_change_log == [(2, 0)]


class TestRunoutSlots:
    LAYOUT = TrayLayout.from_units([{"id": 0, "ams_type": 1}, {"id": 32, "ams_type": 6}])
    UNITS = [(0, False), (32, False)]

    def test_the_mapping_names_the_ams_tray(self):
        assert resolve_expected_tray(2, self.UNITS, [65535, 2], tray_layout=self.LAYOUT) == 2

    def test_the_mapping_names_the_rack_slot(self):
        assert resolve_expected_tray(2, self.UNITS, [(32 << 8) | 2], tray_layout=self.LAYOUT) == 30

    def test_unplaceable_is_none_not_the_rack(self):
        assert resolve_expected_tray(2, self.UNITS, None, tray_layout=self.LAYOUT) is None
        assert resolve_expected_tray(2, self.UNITS, [2, (32 << 8) | 2], tray_layout=self.LAYOUT) is None

    def test_rack_slots_above_3_stay_on_the_rack(self):
        assert resolve_expected_tray(6, self.UNITS, None, tray_layout=self.LAYOUT) == 34

    def test_rack_only_is_unchanged(self):
        layout = TrayLayout.from_units([{"id": 32, "ams_type": 6}])
        assert resolve_expected_tray(2, [(32, False)], None, tray_layout=layout) == 30
