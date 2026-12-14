"""The MQTT client's command answers all go through one AckTracker.

K-profile writes (#2718), RFID re-reads (#3206) and the slot weight sent after
an ams_filament_setting (#3586) used to keep a registry each. These cover what
the shared tracker changes for them: an answer must name the command it
answers, and a disconnect ends a wait at once.
"""

import asyncio
import json
import time
from unittest.mock import MagicMock

import pytest

from backend.app.services.bambu_mqtt import CALI_ACK_UNCONFIRMED, SEQUENCE_ID_START, BambuMQTTClient


def _client() -> BambuMQTTClient:
    client = BambuMQTTClient(ip_address="10.0.0.1", serial_number="SN", access_code="c", model="X1C")
    client._client = MagicMock()
    client.state.connected = True
    return client


def _sent(client: BambuMQTTClient) -> dict:
    return json.loads(client._client.publish.call_args[0][1])["print"]


class TestKProfileWrites:
    @pytest.mark.asyncio
    async def test_disconnect_ends_the_wait_early(self):
        client = _client()
        seq = client.set_kprofile(filament_id="GFL99", name="test", k_value="0.022000")

        async def drop_soon():
            await asyncio.sleep(0.1)
            client._on_disconnect(None, None, None, 1)

        started = time.monotonic()
        (ok, detail), _ = await asyncio.gather(client.await_cali_ack(seq, timeout=5), drop_soon())

        assert time.monotonic() - started < 2
        # Silence is still not a refusal: the write may have reached the printer.
        assert ok and detail == CALI_ACK_UNCONFIRMED
        assert client._acks.pending_count == 0


class TestDisconnect:
    def test_a_spurious_disconnect_keeps_the_waits(self):
        # paho can report a clean disconnect while messages still arrive.
        client = _client()
        client._last_message_time = time.time()
        client._acks.arm("41", "ams_get_rfid")

        client._on_disconnect(None, None, None, 0)

        assert client._acks.is_pending("41") and client._acks.answer("41") is None

    @pytest.mark.asyncio
    async def test_a_stale_reconnect_keeps_the_waits(self):
        client = _client()
        client._stale_reconnecting = True
        client._acks.arm("41", "ams_get_rfid")

        client._on_disconnect(None, None, None, 0)

        assert (await client._acks.wait("41", timeout=0.1)).status.value == "timeout"

    @pytest.mark.asyncio
    async def test_an_rfid_wait_ended_by_a_disconnect_is_not_a_refusal(self):
        client = _client()
        client._client.publish.side_effect = lambda *_a, **_kw: client._on_disconnect(None, None, None, 1)

        assert await client._send_rfid_command({"command": "ams_get_rfid", "ams_id": 0, "slot_id": 1}) is None


class TestSequenceIds:
    def test_they_start_above_a_slicers_counter(self):
        client = _client()
        client.set_kprofile(filament_id="GFL99", name="test", k_value="0.022000")

        assert int(_sent(client)["sequence_id"]) == SEQUENCE_ID_START + 1


class TestRfidReRead:
    @pytest.mark.asyncio
    async def test_another_commands_answer_with_our_sequence_is_ignored(self):
        client = _client()
        client._rfid_ack_timeout = 0.3

        def publish(_topic, body, **_kw):
            command = json.loads(body)["print"]
            # A slicer on the same topic whose gcode_line reuses our number.
            client._process_message(
                {"print": {"command": "gcode_line", "sequence_id": command["sequence_id"], "result": "FAIL"}}
            )

        client._client.publish.side_effect = publish

        assert await client._send_rfid_command({"command": "ams_get_rfid", "ams_id": 0, "slot_id": 1}) is None
        assert client._acks.pending_count == 0


class TestWeightAfterSetting:
    def test_a_disconnect_keeps_the_weight_waiting(self):
        # The weight has no waiter to release; it keeps its own deadline.
        client = _client()
        client._acks.arm("41", "ams_filament_setting", on_answer=lambda _a: None, expires_in=10)

        client._on_disconnect(None, None, None, 1)

        assert client._acks.is_pending("41")
