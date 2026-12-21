"""E1 Air Purifier attached to a printer (#4064).

The printer reports the purifier in place with bit 37 of ``print.aux`` and its
live state in ``print.device.aps``, and takes its mode as ``part_control`` with
``module: "aps"``: the same fields and command as Bambu Studio's
DevAirPurifier. The payloads below are captures from a live P3C with an E1.
"""

import json
from unittest.mock import MagicMock

import pytest

# Verbatim from a P3C (fw 01.01.00.00) with an E1 (fw 00.00.25.92) on Auto.
P3C_AUX_WITH_PURIFIER = "2002901004"
P3C_APS = {
    "cust": {"l1": 517, "l2": 517, "l3": 517, "l4": 261, "l5": 517, "on": 0},
    "f_to": 720,
    "f_type": 1,
    "f_use": 5,
    "gear": 15,
    "pm": 3,
    "rpm": 2803,
    "type": 1,
}
# The same aux word with bit 37 cleared: the purifier unplugged.
P3C_AUX_WITHOUT_PURIFIER = format(int(P3C_AUX_WITH_PURIFIER, 16) & ~(1 << 37), "X")


@pytest.fixture
def client():
    from backend.app.services.bambu_mqtt import BambuMQTTClient

    c = BambuMQTTClient(ip_address="192.0.2.1", serial_number="TESTP3C", access_code="12345678", model="P3C")
    c._client = MagicMock()
    c.state.connected = True
    return c


def _report(aps: dict | None = None, aux: str | None = P3C_AUX_WITH_PURIFIER) -> dict:
    data: dict = {}
    if aux is not None:
        data["aux"] = aux
    if aps is not None:
        data["device"] = {"aps": aps}
    return data


def _sent(client) -> list[dict]:
    return [json.loads(c.args[1])["print"] for c in client._client.publish.call_args_list]


class TestParsing:
    def test_nothing_known_before_a_report(self, client):
        assert client.state.air_purifier.present is False
        assert client.state.air_purifier.to_dict() is None

    def test_reads_the_p3c_report(self, client):
        client._update_state(_report(P3C_APS))

        assert client.state.air_purifier.to_dict() == {
            "mode": "auto",
            "pm25": 3,
            "fan_rpm": 2803,
            "filter_used": 5,
            "filter_life": 720,
            "filter_used_percent": 1,
        }

    def test_aux_bit_37_cleared_means_unplugged(self, client):
        client._update_state(_report(P3C_APS))

        client._update_state(_report(P3C_APS, aux=P3C_AUX_WITHOUT_PURIFIER))

        assert client.state.air_purifier.present is False
        assert client.state.air_purifier.to_dict() is None

    def test_a_purifier_plugged_back_in_starts_from_its_own_readings(self, client):
        """Unplugging forgets the old unit's readings, so a report that only
        carries aux (no aps yet) shows nothing stale."""
        client._update_state(_report(P3C_APS))
        client._update_state(_report(aux=P3C_AUX_WITHOUT_PURIFIER))

        client._update_state(_report(aux=P3C_AUX_WITH_PURIFIER))

        assert client.state.air_purifier.present is True
        assert client.state.air_purifier.to_dict() == {
            "mode": None,
            "pm25": None,
            "fan_rpm": None,
            "filter_used": None,
            "filter_life": None,
            "filter_used_percent": None,
        }

    def test_aps_without_aux_bit_37_is_not_present(self, client):
        """Like Bambu Studio, only aux says the purifier is in place."""
        client._update_state(_report(P3C_APS, aux=None))

        assert client.state.air_purifier.present is False
        assert client.state.air_purifier.to_dict() is None

    def test_a_partial_frame_keeps_the_rest(self, client):
        client._update_state(_report(P3C_APS))

        client._update_state(_report({"pm": 60}, aux=None))

        state = client.state.air_purifier.to_dict()
        assert state["pm25"] == 60
        assert state["mode"] == "auto"
        assert state["fan_rpm"] == 2803

    def test_a_frame_without_aux_or_aps_changes_nothing(self, client):
        client._update_state(_report(P3C_APS))

        client._update_state({"gcode_state": "IDLE"})

        assert client.state.air_purifier.present is True

    def test_invalid_values_are_ignored(self, client):
        client._update_state(_report(P3C_APS))

        client._update_state(_report({"pm": -1, "rpm": "fast", "gear": True}, aux=None))

        state = client.state.air_purifier.to_dict()
        assert state["pm25"] == 3
        assert state["fan_rpm"] == 2803
        assert state["mode"] == "auto"

    def test_an_unknown_gear_reads_as_no_mode(self, client):
        client._update_state(_report({**P3C_APS, "gear": 7}))

        assert client.state.air_purifier.to_dict()["mode"] is None

    def test_no_filter_percent_without_a_filter_life(self, client):
        client._update_state(_report({**P3C_APS, "f_to": 0}))

        assert client.state.air_purifier.to_dict()["filter_used_percent"] is None

    def test_filter_percent_is_capped_at_100(self, client):
        client._update_state(_report({**P3C_APS, "f_use": 900}))

        assert client.state.air_purifier.to_dict()["filter_used_percent"] == 100

    def test_a_malformed_aux_is_ignored(self, client):
        client._update_state(_report(P3C_APS))

        client._update_state(_report(None, aux="not-hex"))

        assert client.state.air_purifier.present is True


class TestSetMode:
    def test_sends_part_control_like_bambu_studio(self, client):
        client._update_state(_report(P3C_APS))

        assert client.set_air_purifier_mode("silent") is True

        (sent,) = _sent(client)
        assert sent["command"] == "part_control"
        assert sent["module"] == "aps"
        assert sent["action"] == "1"
        assert "sequence_id" in sent

    @pytest.mark.parametrize(
        ("mode", "action"),
        [("off", "0"), ("silent", "1"), ("standard", "2"), ("max", "3"), ("auto", "15")],
    )
    def test_every_mode(self, client, mode, action):
        client._update_state(_report(P3C_APS))

        client.set_air_purifier_mode(mode)

        assert _sent(client)[-1]["action"] == action

    def test_unknown_mode_is_refused(self, client):
        client._update_state(_report(P3C_APS))

        assert client.set_air_purifier_mode("turbo") is False
        assert _sent(client) == []

    def test_refused_without_a_purifier(self, client):
        assert client.set_air_purifier_mode("auto") is False
        assert _sent(client) == []

    def test_refused_when_not_connected(self, client):
        client._update_state(_report(P3C_APS))
        client.state.connected = False

        assert client.set_air_purifier_mode("auto") is False

    def test_the_report_from_before_the_switch_does_not_undo_it(self, client):
        """The P3C's report catches up about 4 s after the command."""
        client._update_state(_report(P3C_APS))

        client.set_air_purifier_mode("silent")
        client._update_state(_report(P3C_APS))  # still gear 15

        assert client.state.air_purifier.to_dict()["mode"] == "silent"

    def test_the_printer_has_the_last_word_after_the_grace(self, client):
        client._update_state(_report(P3C_APS))
        client.set_air_purifier_mode("silent")
        client._air_purifier_gear_sent_at -= 11

        client._update_state(_report(P3C_APS))

        assert client.state.air_purifier.to_dict()["mode"] == "auto"


class TestSnapshot:
    def test_status_dict_carries_the_purifier(self, client):
        from backend.app.services.printer_manager import printer_state_to_dict

        client._update_state(_report(P3C_APS))

        snapshot = printer_state_to_dict(client.state, 1, "P3C")

        assert snapshot["air_purifier"]["mode"] == "auto"
        assert snapshot["air_purifier"]["pm25"] == 3

    def test_status_dict_without_a_purifier(self, client):
        from backend.app.services.printer_manager import printer_state_to_dict

        assert printer_state_to_dict(client.state, 1, "P3C")["air_purifier"] is None
