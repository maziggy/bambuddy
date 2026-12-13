"""The MQTT relay and the MQTT smart plug service wait for the broker's
connect answer, not a fixed second.

Both connect one after the other during startup. A fixed ``sleep(1.0)`` after
``loop_start()`` cost two seconds even with a broker answering in
milliseconds (measured on the demo, where every container starts with the
relay on). The wait now ends at the connect callback and still gives up after
about a second when no answer comes.
"""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import mqtt_relay as relay_module, mqtt_smart_plug as plug_module
from backend.app.services.mqtt_relay import MQTTRelayService
from backend.app.services.mqtt_smart_plug import MQTTSmartPlugService


def _relay_connect(service):
    return service._connect("broker.local", 1883, "", "", False)


def _plug_connect(service):
    service._broker, service._port = "broker.local", 1883
    service._username = service._password = ""
    service._use_tls = False
    return service._connect()


SERVICES = [
    pytest.param(MQTTRelayService, relay_module, _relay_connect, id="relay"),
    pytest.param(MQTTSmartPlugService, plug_module, _plug_connect, id="smart_plug"),
]


@pytest.mark.parametrize(("cls", "module", "connect"), SERVICES)
async def test_returns_as_soon_as_the_broker_answers(cls, module, connect):
    service = cls()
    client = MagicMock()
    # The connect callback fires right after the network loop starts, as with
    # a local broker.
    client.loop_start.side_effect = lambda: setattr(service, "connected", True)

    with patch.object(module.mqtt, "Client", return_value=client):
        started = time.monotonic()
        assert await connect(service) is True
        elapsed = time.monotonic() - started

    assert service.connected is True
    assert elapsed < 0.5


@pytest.mark.parametrize(("cls", "module", "connect"), SERVICES)
async def test_gives_up_after_about_a_second_without_an_answer(cls, module, connect):
    service = cls()
    sleep = AsyncMock()

    with (
        patch.object(module.mqtt, "Client", return_value=MagicMock()),
        patch.object(module.asyncio, "sleep", new=sleep),
    ):
        # Still True: the connection may come up later, as before.
        assert await connect(service) is True

    assert service.connected is False
    total = sum(call.args[0] for call in sleep.await_args_list)
    assert 0.9 <= total <= 1.1
