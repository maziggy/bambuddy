"""A slot's colour on printers that read it from cols/ctype (#3767).

The H3C reports bit 23 of ``fun2`` (manual multi-colour editing) and keeps a
configured slot's old colour when ``ams_filament_setting`` carries only
``tray_color``. Bambu Studio sends ``cols`` and ``ctype`` to such a printer,
a single colour as ``[tray_color]`` with ``ctype: 2``.
"""

import json
from unittest.mock import MagicMock

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.utils.ams_slot_colors import (
    CTYPE_GRADIENT,
    CTYPE_MULTI,
    CTYPE_SINGLE,
    live_tag_colors,
    slot_colors,
    tag_tray_colors,
)

# The reporter's H3C, firmware 01.01.03.00: bit 23 set.
H3C_FUN2 = "18F833B7F"
# The same value with bit 23 cleared.
NO_BIT_23_FUN2 = format(0x18F833B7F & ~(1 << 23), "X")


def _client() -> BambuMQTTClient:
    client = BambuMQTTClient(ip_address="10.0.0.1", serial_number="H3C3767", access_code="c", model="H3C")
    client._client = MagicMock()
    client.state.connected = True
    return client


def _report(client: BambuMQTTClient, **fields) -> None:
    client._process_message({"print": {"command": "push_status", **fields}})


def _send(client: BambuMQTTClient, **kw) -> dict:
    args = {
        "ams_id": 0,
        "tray_id": 1,
        "tray_info_idx": "P6763166",
        "tray_type": "PLA",
        "tray_sub_brands": "PLA Basic",
        "tray_color": "f88ba2ff",
        "nozzle_temp_min": 190,
        "nozzle_temp_max": 230,
    }
    args.update(kw)
    assert client.ams_set_filament_setting(**args)
    return json.loads(client._client.publish.call_args[0][1])["print"]


class TestFun2:
    def test_the_h3c_value_turns_it_on(self):
        client = _client()
        _report(client, fun2=H3C_FUN2)
        assert client.state.manual_multi_color is True

    def test_bit_23_clear_turns_it_off(self):
        client = _client()
        _report(client, fun2=H3C_FUN2)
        _report(client, fun2=NO_BIT_23_FUN2)
        assert client.state.manual_multi_color is False

    def test_a_report_without_fun2_keeps_it(self):
        """fun2 is only in full reports; the 1 Hz pushes leave it out."""
        client = _client()
        _report(client, fun2=H3C_FUN2)
        _report(client, nozzle_temper=200)
        assert client.state.manual_multi_color is True

    def test_an_unreadable_value_keeps_it(self):
        client = _client()
        _report(client, fun2=H3C_FUN2)
        _report(client, fun2="not hex")
        assert client.state.manual_multi_color is True

    def test_off_until_reported(self):
        assert _client().state.manual_multi_color is False


class TestCommand:
    def test_the_h3c_gets_cols_and_ctype_2_for_one_colour(self):
        client = _client()
        _report(client, fun2=H3C_FUN2)

        sent = _send(client)

        assert sent["tray_color"] == "F88BA2FF"
        assert sent["cols"] == ["F88BA2FF"]
        assert sent["ctype"] == 2

    def test_several_colours_go_with_their_type(self):
        client = _client()
        _report(client, fun2=H3C_FUN2)

        sent = _send(client, tray_colors=["ff0000ff", "00FF00FF", "0000FFFF"], tray_ctype=CTYPE_MULTI)

        assert sent["cols"] == ["FF0000FF", "00FF00FF", "0000FFFF"]
        assert sent["ctype"] == 1

    def test_a_gradient_keeps_ctype_0(self):
        client = _client()
        _report(client, fun2=H3C_FUN2)

        sent = _send(client, tray_colors=["FF0000FF", "0000FFFF"], tray_ctype=CTYPE_GRADIENT)

        assert sent["ctype"] == 0

    def test_one_colour_is_single_whatever_type_was_passed(self):
        client = _client()
        _report(client, fun2=H3C_FUN2)

        sent = _send(client, tray_colors=["FF0000FF"], tray_ctype=CTYPE_MULTI)

        assert sent["ctype"] == 2

    @pytest.mark.parametrize("fun2", [None, NO_BIT_23_FUN2])
    def test_other_printers_get_the_command_as_before(self, fun2):
        client = _client()
        if fun2:
            _report(client, fun2=fun2)

        sent = _send(client, tray_colors=["FF0000FF", "0000FFFF"], tray_ctype=CTYPE_MULTI)

        assert "cols" not in sent
        assert "ctype" not in sent
        assert sent["tray_color"] == "F88BA2FF"


class TestSlotColors:
    def test_a_solid_spool_is_its_rgba(self):
        assert slot_colors("f88ba2ff") == (["F88BA2FF"], CTYPE_SINGLE)

    def test_six_digits_get_opaque_alpha(self):
        assert slot_colors("#F88BA2") == (["F88BA2FF"], CTYPE_SINGLE)

    def test_no_colour_is_white(self):
        assert slot_colors(None) == (["FFFFFFFF"], CTYPE_SINGLE)

    def test_one_stop_keeps_rgba(self):
        """The colour tray_color carries and the auto-unlink compares with."""
        assert slot_colors("000000FF", "ff0000") == (["000000FF"], CTYPE_SINGLE)

    def test_stops_are_a_gradient_by_default(self):
        assert slot_colors("000000FF", "ff0000,00ff00", subtype="Gradient") == (
            ["FF0000FF", "00FF00FF"],
            CTYPE_GRADIENT,
        )

    @pytest.mark.parametrize(
        ("subtype", "effect"),
        [("Multicolor", None), ("Silk Multi-Color", None), (None, "dual-color"), (None, "tri-color")],
    )
    def test_side_by_side_colours_are_multi(self, subtype, effect):
        cols, ctype = slot_colors("000000FF", "FF0000,00FF00", subtype=subtype, effect_type=effect)
        assert ctype == CTYPE_MULTI
        assert cols == ["FF0000FF", "00FF00FF"]

    def test_spoolman_direction_decides(self):
        assert slot_colors("0", "FF0000,00FF00", multi_color_direction="coaxial")[1] == CTYPE_MULTI
        assert (
            slot_colors("0", "FF0000,00FF00", subtype="Multicolor", multi_color_direction="longitudinal")[1]
            == CTYPE_GRADIENT
        )

    def test_unreadable_stops_are_dropped(self):
        assert slot_colors("F88BA2FF", "zz,12") == (["F88BA2FF"], CTYPE_SINGLE)


UUID = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"


class TestTagColours:
    def _tray(self, **kw):
        return {"id": 1, "tray_uuid": UUID, "cols": ["ff0000ff", "0000FFFF"], "ctype": 1, **kw}

    def test_the_spools_own_tag_keeps_its_colours(self):
        assert tag_tray_colors(self._tray(), UUID.lower(), None) == (["FF0000FF", "0000FFFF"], CTYPE_MULTI)

    def test_by_tag_uid_too(self):
        tray = self._tray(tray_uuid="0" * 32, tag_uid="0123456789ABCDEF")
        assert tag_tray_colors(tray, None, "0123456789abcdef") is not None

    def test_another_tag_is_not_kept(self):
        assert tag_tray_colors(self._tray(), "F" * 32, None) is None

    def test_an_untagged_slot_is_not_kept(self):
        """A zero uuid on both sides is no tag, not a match."""
        assert tag_tray_colors(self._tray(tray_uuid="0" * 32), "0" * 32, None) is None

    def test_no_cols_reported_is_not_kept(self):
        assert tag_tray_colors(self._tray(cols=None), UUID, None) is None
        assert tag_tray_colors(self._tray(cols=["zz"]), UUID, None) is None

    def test_one_colour_or_an_odd_type_is_single(self):
        assert tag_tray_colors(self._tray(cols=["FF0000FF"]), UUID, None) == (["FF0000FF"], CTYPE_SINGLE)
        assert tag_tray_colors(self._tray(ctype=7), UUID, None)[1] == CTYPE_SINGLE

    def test_found_in_the_printer_report(self):
        state = MagicMock(raw_data={"ams": {"ams": [{"id": "0", "tray": [self._tray()]}]}})
        assert live_tag_colors(state, 0, 1, UUID, None) == (["FF0000FF", "0000FFFF"], CTYPE_MULTI)
        assert live_tag_colors(state, 0, 2, UUID, None) is None
        assert live_tag_colors(state, 255, 1, UUID, None) is None
        assert live_tag_colors(None, 0, 1, UUID, None) is None
