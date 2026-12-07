"""A mixed print goes out with one mapping entry per project slot (#3901).

Bambu Studio's own dispatch of a P3C print with 5 physical slots and 26 mixes
(captured from the printer's request topic, 2026-12-07) sends a 31-entry
``ams_mapping``: the physical trays, then -1 for every mixed slot, and
``{ams_id: 255, slot_id: 255}`` for each of those in ``ams_mapping2``.
"""

import json
from unittest.mock import MagicMock

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.print_scheduler import _pad_ams_mapping_for_mixed_slots
from backend.tests.unit.test_mixed_filaments_3901 import NO_MIXES, PROJECT, SLICE_INFO


def _write(path, slice_info: str, project: dict | None = PROJECT):
    import zipfile

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", slice_info)
        if project is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project))
    return path


@pytest.fixture
def mixed_3mf(tmp_path):
    return _write(tmp_path / "mixed.3mf", SLICE_INFO)


class TestPadAtDispatch:
    def test_mixed_file_is_padded(self, mixed_3mf):
        assert _pad_ams_mapping_for_mixed_slots([0, 1, 2, -1, 3], mixed_3mf, 1) == [0, 1, 2, -1, 3, -1, -1, -1, -1]

    def test_plate_without_mixes_still_padded(self, mixed_3mf):
        # Studio sends one entry per project slot, not per slot the plate prints.
        assert _pad_ams_mapping_for_mixed_slots([0], mixed_3mf, 1) == [0] + [-1] * 8

    def test_file_without_mixes_unchanged(self, tmp_path):
        path = _write(tmp_path / "plain.3mf", NO_MIXES)
        mapping = [0, 1]

        assert _pad_ams_mapping_for_mixed_slots(mapping, path, 1) is mapping

    def test_captured_full_mapping_unchanged(self, mixed_3mf):
        assert _pad_ams_mapping_for_mixed_slots([5] * 9, mixed_3mf, 1) == [5] * 9
        assert _pad_ams_mapping_for_mixed_slots([5] * 12, mixed_3mf, 1) == [5] * 12

    def test_none_mapping_unchanged(self, mixed_3mf):
        assert _pad_ams_mapping_for_mixed_slots(None, mixed_3mf, 1) is None

    def test_no_file_unchanged(self):
        assert _pad_ams_mapping_for_mixed_slots([0], None, 1) == [0]

    def test_unreadable_file_unchanged(self, tmp_path):
        junk = tmp_path / "junk.3mf"
        junk.write_bytes(b"not a zip")

        assert _pad_ams_mapping_for_mixed_slots([0], junk, 1) == [0]
        assert _pad_ams_mapping_for_mixed_slots([0], tmp_path / "missing.3mf", 1) == [0]


class TestBuilderSendsPaddedSlots:
    @pytest.fixture
    def mqtt_client(self):
        client = BambuMQTTClient(ip_address="192.168.1.100", serial_number="01P00A452600691", access_code="x")
        client.model = "P1S"
        client._client = MagicMock()
        client.state.connected = True
        return client

    def test_builder_sends_255_for_padded_slots(self, mqtt_client):
        mqtt_client.start_print("y.3mf", ams_mapping=[0, 1] + [-1] * 3, use_ams=True)
        cmd = json.loads(mqtt_client._client.publish.call_args.args[1])["print"]

        assert cmd["ams_mapping"] == [0, 1, -1, -1, -1]
        assert cmd["ams_mapping2"][2:] == [{"ams_id": 255, "slot_id": 255}] * 3
        assert "nozzle_mapping" not in cmd
        assert cmd["use_ams"] is True
