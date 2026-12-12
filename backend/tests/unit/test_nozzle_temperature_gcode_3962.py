"""The nozzle temperature command per printer (#3962).

A two-nozzle printer needs T to pick the nozzle. A single-nozzle printer gets
plain "M104 S<temp>", as its Bambu Studio profile sends: the H3C ignores
"M104 T0 S<temp>".
"""

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient


def _client(model, monkeypatch):
    client = BambuMQTTClient(ip_address="192.168.1.100", serial_number="TEST3962", access_code="12345678", model=model)
    sent: list[str] = []
    monkeypatch.setattr(client, "send_gcode", lambda gcode: sent.append(gcode) or True)
    return client, sent


@pytest.mark.parametrize("model", ["H3C", "N10", "P3C", "X1C", "P1S", "A1"])
def test_single_nozzle_printer_gets_plain_m104(model, monkeypatch):
    client, sent = _client(model, monkeypatch)

    assert client.set_nozzle_temperature(220) is True
    assert sent == ["M104 S220"]


@pytest.mark.parametrize("model", ["H2D", "H2C", "X2D"])
@pytest.mark.parametrize("nozzle", [0, 1])
def test_two_nozzle_printer_names_the_nozzle(model, nozzle, monkeypatch):
    client, sent = _client(model, monkeypatch)

    client.set_nozzle_temperature(250, nozzle)

    assert sent == [f"M104 T{nozzle} S250"]


def test_two_nozzles_seen_in_the_report_name_the_nozzle(monkeypatch):
    """A model not in the table that reports two extruders still gets T."""
    client, sent = _client(None, monkeypatch)
    client._is_dual_nozzle = True

    client.set_nozzle_temperature(240)

    assert sent == ["M104 T0 S240"]


def test_an_explicit_second_nozzle_keeps_t(monkeypatch):
    client, sent = _client("X1C", monkeypatch)

    client.set_nozzle_temperature(240, 1)

    assert sent == ["M104 T1 S240"]
