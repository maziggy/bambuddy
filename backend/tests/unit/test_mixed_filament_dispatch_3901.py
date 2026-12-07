"""A mixed print goes out with one mapping entry per project slot (#3901).

Bambu Studio's own dispatch of a P3C print with 5 physical slots and 26 mixes
(captured from the printer's request topic, 2026-12-07) sends a 31-entry
``ams_mapping``: the physical trays, then -1 for every mixed slot, and
``{ams_id: 255, slot_id: 255}`` for each of those in ``ams_mapping2``.
"""

import inspect
import json
import zipfile
from unittest.mock import MagicMock

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.print_scheduler import (
    PrintScheduler,
    _mixed_project_slot_count,
    _pad_ams_mapping_for_mixed_slots,
)
from backend.tests.unit.test_mixed_filaments_3901 import NO_MIXES, PROJECT, SLICE_INFO

# defusedxml refuses entity declarations with EntitiesForbidden, a ValueError.
WITH_ENTITY = '<?xml version="1.0"?><!DOCTYPE config [<!ENTITY x "y">]><config>&x;</config>'


def _write(path, slice_info: str, project: dict | None = PROJECT):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", slice_info)
        if project is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project))
    return path


@pytest.fixture
def mixed_3mf(tmp_path):
    return _write(tmp_path / "mixed.3mf", SLICE_INFO)


class TestSlotCountOfMixedFile:
    def test_mixed_file_gives_its_project_slot_count(self, mixed_3mf):
        assert _mixed_project_slot_count(mixed_3mf) == 9

    def test_file_without_mixes_gives_none(self, tmp_path):
        assert _mixed_project_slot_count(_write(tmp_path / "plain.3mf", NO_MIXES)) is None

    def test_no_file_gives_none(self):
        assert _mixed_project_slot_count(None) is None

    def test_unreadable_file_gives_none(self, tmp_path):
        junk = tmp_path / "junk.3mf"
        junk.write_bytes(b"not a zip")

        assert _mixed_project_slot_count(junk) is None
        assert _mixed_project_slot_count(tmp_path / "missing.3mf") is None

    def test_a_file_the_xml_parser_refuses_gives_none(self, tmp_path):
        assert _mixed_project_slot_count(_write(tmp_path / "entity.3mf", WITH_ENTITY)) is None


class TestPadAtDispatch:
    def test_mixed_file_is_padded(self):
        assert _pad_ams_mapping_for_mixed_slots([0, 1, 2, -1, 3], 9, 1) == [0, 1, 2, -1, 3, -1, -1, -1, -1]

    def test_plate_without_mixes_still_padded(self):
        # Studio sends one entry per project slot, not per slot the plate prints.
        assert _pad_ams_mapping_for_mixed_slots([0], 9, 1) == [0] + [-1] * 8

    def test_file_without_mixes_unchanged(self):
        mapping = [0, 1]

        assert _pad_ams_mapping_for_mixed_slots(mapping, None, 1) is mapping

    def test_captured_full_mapping_unchanged(self):
        assert _pad_ams_mapping_for_mixed_slots([5] * 9, 9, 1) == [5] * 9
        assert _pad_ams_mapping_for_mixed_slots([5] * 12, 9, 1) == [5] * 12

    def test_none_mapping_unchanged(self):
        assert _pad_ams_mapping_for_mixed_slots(None, 9, 1) is None


class TestDispatchReadsTheSourceFile:
    def test_slot_count_is_read_before_gcode_injection_replaces_the_file(self):
        # The injected copy is deleted right after the upload, long before the
        # print command is built, so the count has to come from the file as it
        # was before injection. Injection changes only G-code, not the mixes.
        source = inspect.getsource(PrintScheduler._start_print)

        read = source.index("_mixed_project_slot_count(file_path)")
        assert read < source.index("inject_gcode_into_3mf(")
        assert "_pad_ams_mapping_for_mixed_slots(ams_mapping, mixed_slot_count, item.id)" in source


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
