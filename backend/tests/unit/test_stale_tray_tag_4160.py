"""#4160: a Bambu spool swapped straight for one without a tag left its tag behind.

The AMS 3P never reports the slot empty on such a swap, and the tray merge
keeps a tag until it does. The old tag then won over the spool the user
assigned, and put the old spool back.
"""

from unittest.mock import MagicMock

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.slot_filament_weight import forget_tray_tag

OLD_TAG = "0E01C00600000100"
OLD_UUID = "F69DFEB302B24DD38913EC60598296AA"
NO_TAG = "0000000000000000"
NO_UUID = "00000000000000000000000000000000"


@pytest.fixture
def client():
    c = BambuMQTTClient(ip_address="192.168.1.100", serial_number="TEST123", access_code="12345678")
    c._handle_ams_data(
        {
            "ams": [
                {
                    "id": 0,
                    "tray": [
                        {
                            "id": 3,
                            "state": 11,
                            "tray_type": "PLA",
                            "tray_info_idx": "GFA07",
                            "tray_color": "E4BD68FF",
                            "tag_uid": OLD_TAG,
                            "tray_uuid": OLD_UUID,
                        }
                    ],
                }
            ]
        }
    )
    return c


def _push(client, **tray):
    client._handle_ams_data({"ams": [{"id": 0, "tray": [{"id": 3, "state": 11, **tray}]}]})
    return client.state.raw_data["ams"][0]["tray"][0]


class TestTheMerge:
    def test_another_spool_without_a_tag_drops_the_old_tag(self, client):
        tray = _push(
            client, tray_type="PLA", tray_info_idx="GFL03", tray_color="FBCE2BFF", tag_uid=NO_TAG, tray_uuid=NO_UUID
        )
        assert tray["tag_uid"] == NO_TAG
        assert tray["tray_uuid"] == NO_UUID
        assert tray["tray_info_idx"] == "GFL03"

    @pytest.mark.parametrize(
        "change",
        [{"tray_info_idx": "GFL03"}, {"tray_color": "FBCE2BFF"}, {"tray_type": "PETG"}],
        ids=["filament", "colour", "material"],
    )
    def test_any_one_change_is_another_spool(self, client, change):
        tray = _push(client, tag_uid=NO_TAG, **change)
        assert tray["tag_uid"] == NO_TAG

    def test_the_same_spool_without_its_tag_in_an_update_keeps_it(self, client):
        tray = _push(
            client, tray_type="PLA", tray_info_idx="GFA07", tray_color="e4bd68ff", tag_uid=NO_TAG, tray_uuid=NO_UUID
        )
        assert tray["tag_uid"] == OLD_TAG
        assert tray["tray_uuid"] == OLD_UUID

    def test_an_update_naming_no_tag_keeps_it(self, client):
        tray = _push(client, tray_type="PLA", tray_info_idx="GFL03", tray_color="FBCE2BFF")
        assert tray["tag_uid"] == OLD_TAG

    def test_an_update_with_a_tag_takes_that_tag(self, client):
        tray = _push(client, tray_info_idx="GFA00", tag_uid="9E41177400000100", tray_uuid="6BE95C28" * 4)
        assert tray["tag_uid"] == "9E41177400000100"

    def test_a_cached_tray_in_lower_case_is_the_same_spool(self, client):
        _push(client, tray_color="e4bd68ff", tag_uid=OLD_TAG)
        tray = _push(client, tray_color="E4BD68FF", tag_uid=NO_TAG)
        assert tray["tag_uid"] == OLD_TAG

    def test_a_tray_without_a_tag_logs_no_drop(self, caplog):
        c = BambuMQTTClient(ip_address="192.168.1.100", serial_number="TEST123", access_code="12345678")
        c._handle_ams_data(
            {"ams": [{"id": 0, "tray": [{"id": 3, "state": 11, "tray_type": "PLA", "tray_color": "E4BD68FF"}]}]}
        )
        with caplog.at_level("INFO"):
            _push(c, tray_color="FBCE2BFF", tag_uid=NO_TAG)
        assert "dropping the previous spool's tag" not in caplog.text

    def test_another_tagged_spool_logs_no_drop(self, client, caplog):
        with caplog.at_level("INFO"):
            tray = _push(client, tray_info_idx="GFA00", tag_uid="9E41177400000100")
        assert tray["tag_uid"] == "9E41177400000100"
        assert "dropping the previous spool's tag" not in caplog.text

    def test_an_empty_change_is_no_sign(self, client):
        tray = _push(client, tray_info_idx="", tray_color="E4BD68FF", tag_uid=NO_TAG)
        assert tray["tag_uid"] == OLD_TAG

    def test_the_setting_bambuddy_sent_is_no_sign(self, client):
        client._client = MagicMock()
        client.state.connected = True
        # Sent without alpha; the printer reports it with one.
        assert client.ams_set_filament_setting(
            ams_id=0,
            tray_id=3,
            tray_info_idx="GFL03",
            tray_type="PLA",
            tray_sub_brands="",
            tray_color="fbce2b",
            nozzle_temp_min=190,
            nozzle_temp_max=230,
        )
        tray = _push(client, tray_info_idx="GFL03", tray_color="FBCE2BFF", tag_uid=NO_TAG, tray_uuid=NO_UUID)
        assert tray["tag_uid"] == OLD_TAG

    def test_the_setting_sent_with_alpha_is_no_sign(self, client):
        client._client = MagicMock()
        client.state.connected = True
        client.ams_set_filament_setting(
            ams_id=0,
            tray_id=3,
            tray_info_idx="GFL03",
            tray_type="PLA",
            tray_sub_brands="",
            tray_color="FBCE2BFF",
            nozzle_temp_min=190,
            nozzle_temp_max=230,
        )
        tray = _push(client, tray_info_idx="GFL03", tray_color="FBCE2BFF", tag_uid=NO_TAG)
        assert tray["tag_uid"] == OLD_TAG

    def test_the_first_piece_of_the_answer_is_no_sign(self, client):
        client._client = MagicMock()
        client.state.connected = True
        client.ams_set_filament_setting(
            ams_id=0,
            tray_id=3,
            tray_info_idx="GFL03",
            tray_type="PLA",
            tray_sub_brands="",
            tray_color="FBCE2BFF",
            nozzle_temp_min=190,
            nozzle_temp_max=230,
        )
        # The filament id arrives first, with the old colour still in place.
        tray = _push(client, tray_info_idx="GFL03", tag_uid=NO_TAG)
        assert tray["tag_uid"] == OLD_TAG

    def test_a_change_beside_the_one_sent_is_another_spool(self, client):
        client._client = MagicMock()
        client.state.connected = True
        client.ams_set_filament_setting(
            ams_id=0,
            tray_id=3,
            tray_info_idx="GFL03",
            tray_type="PLA",
            tray_sub_brands="",
            tray_color="FBCE2BFF",
            nozzle_temp_min=190,
            nozzle_temp_max=230,
        )
        tray = _push(client, tray_info_idx="GFL03", tray_color="00AE42FF", tag_uid=NO_TAG)
        assert tray["tag_uid"] == NO_TAG

    def test_a_material_sent_in_lower_case_is_no_sign(self, client):
        client._client = MagicMock()
        client.state.connected = True
        client.ams_set_filament_setting(
            ams_id=0,
            tray_id=3,
            tray_info_idx="GFG99",
            tray_type="petg",
            tray_sub_brands="",
            tray_color="FBCE2BFF",
            nozzle_temp_min=220,
            nozzle_temp_max=260,
        )
        tray = _push(client, tray_type="PETG", tag_uid=NO_TAG)
        assert tray["tag_uid"] == OLD_TAG

    def test_a_setting_sent_to_another_slot_is_not_this_ones(self, client):
        client._client = MagicMock()
        client.state.connected = True
        client.ams_set_filament_setting(
            ams_id=0,
            tray_id=2,
            tray_info_idx="GFL03",
            tray_type="PLA",
            tray_sub_brands="",
            tray_color="FBCE2BFF",
            nozzle_temp_min=190,
            nozzle_temp_max=230,
        )
        tray = _push(client, tray_info_idx="GFL03", tray_color="FBCE2BFF", tag_uid=NO_TAG)
        assert tray["tag_uid"] == NO_TAG


class TestForgetTrayTag:
    def test_drops_a_tag(self):
        tray = {"tag_uid": OLD_TAG, "tray_uuid": OLD_UUID}
        assert forget_tray_tag(tray) is True
        assert tray == {"tag_uid": NO_TAG, "tray_uuid": NO_UUID}

    def test_without_a_tag_changes_nothing(self):
        tray = {"tag_uid": NO_TAG}
        assert forget_tray_tag(tray) is False
        assert tray == {"tag_uid": NO_TAG}
        assert forget_tray_tag(None) is False
