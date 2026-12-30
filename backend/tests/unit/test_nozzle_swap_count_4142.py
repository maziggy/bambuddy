"""Per-nozzle swap count (#4142).

A P3C reports how often each nozzle was swapped as ``c_t`` on its
``device.nozzle.info`` entry. It is carried as ``swap_count`` through the MQTT
state, the WebSocket status push and the REST status, and stays None where the
printer does not report it, such as an H2C.
"""

from unittest.mock import MagicMock, patch

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient, PrinterState, nozzle_swap_count
from backend.app.services.printer_manager import printer_state_to_dict


def _nozzle(nozzle_id: int, **extra) -> dict:
    return {"id": nozzle_id, "type": "HS01", "diameter": 0.4, "tm": 350, "wear": 0, "stat": 184, **extra}


def _ingested(*nozzles: dict) -> PrinterState:
    client = BambuMQTTClient(ip_address="10.0.0.1", serial_number="P3C", access_code="c", model="P3C")
    client._process_message({"print": {"device": {"nozzle": {"info": list(nozzles)}}}})
    return client.state


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0, 0), (11, 11), (188, 188), (None, None), (-1, None), ("12", None), (1.5, None), (True, None)],
)
def test_only_a_non_negative_integer_is_a_count(raw, expected):
    assert nozzle_swap_count(raw) == expected


def test_each_nozzle_keeps_its_own_count():
    rack = _ingested(_nozzle(0, c_t=188), _nozzle(1, c_t=11), _nozzle(2)).nozzle_rack
    assert {n["id"]: n["swap_count"] for n in rack} == {0: 188, 1: 11, 2: None}


def test_the_websocket_push_carries_it():
    state = _ingested(_nozzle(1, c_t=11))
    (slot,) = printer_state_to_dict(state)["nozzle_rack"]
    assert slot["swap_count"] == 11


@pytest.mark.asyncio
async def test_the_status_route_carries_it(async_client, printer_factory):
    printer = await printer_factory()
    state = _ingested(_nozzle(0, c_t=188), _nozzle(1, c_t=11), _nozzle(2))
    state.connected = True
    state.state = "IDLE"

    with patch("backend.app.api.routes.printers.printer_manager") as mock_pm:
        mock_pm.get_status = MagicMock(return_value=state)
        mock_pm.is_awaiting_plate_clear = MagicMock(return_value=False)
        response = await async_client.get(f"/api/v1/printers/{printer.id}/status")

    assert response.status_code == 200
    assert {n["id"]: n["swap_count"] for n in response.json()["nozzle_rack"]} == {0: 188, 1: 11, 2: None}
