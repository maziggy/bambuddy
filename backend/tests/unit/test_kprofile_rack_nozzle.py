"""K profiles on a printer with a hotend rack (H3C, P3C).

The printer files each calibration entry under the one hotend it was measured
on: ``nozzle_pos`` (16 + the rack position) and ``nozzle_sn`` (that hotend's
serial). Bambu Studio reads both from ``extrusion_cali_get`` (DevCalib.cpp) and
sends both back on set and delete (DeviceManager.cpp). Bambuddy dropped them,
so two hotends of one size were told apart only by the name the user typed, and
an edit re-added the profile without its nozzle.

A rack slot also feeds one hotend of its own (slot k -> hotend k), so the
nozzle a slot is configured for is that hotend, not the one on the toolhead.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.app.services.bambu_mqtt import (
    SEQUENCE_ID_START,
    BambuMQTTClient,
    kprofile_nozzle_fields,
    kprofile_nozzle_pos,
)
from backend.app.services.slot_nozzle import rack_hotend_for_slot, resolve_slot_nozzle

# As an H3C answers extrusion_cali_get for 0.4: two hotends, same filament.
RACK_TABLE = [
    {
        "cali_idx": 0,
        "filament_id": "Pb452a8e",
        "name": "Polymaker PETG 0.4 N1",
        "k_value": "0.016000",
        "n_coef": "0.000000",
        "nozzle_id": "HS00-0.4",
        "nozzle_pos": 16,
        "nozzle_sn": "SN-HOTEND-000001",
        "setting_id": "PFUS1",
    },
    {
        "cali_idx": 1,
        "filament_id": "Pb452a8e",
        "name": "Polymaker PETG 0.4 N3",
        "k_value": "0.015000",
        "n_coef": "0.000000",
        "nozzle_id": "HS00-0.4",
        "nozzle_pos": 18,
        "nozzle_sn": "SN-HOTEND-000003",
        "setting_id": "PFUS3",
    },
]


class TestReadingTheTable:
    def test_each_entry_keeps_its_nozzle(self):
        profiles = BambuMQTTClient._parse_kprofile_entries(RACK_TABLE, "0.4", log_errors=True)

        assert [(p.name, p.nozzle_pos, p.nozzle_sn) for p in profiles] == [
            ("Polymaker PETG 0.4 N1", 16, "SN-HOTEND-000001"),
            ("Polymaker PETG 0.4 N3", 18, "SN-HOTEND-000003"),
        ]

    def test_a_printer_that_sends_neither_reads_as_none(self):
        entry = {"cali_idx": 3, "filament_id": "GFA00", "name": "Bambu PLA", "k_value": "0.020000"}

        (profile,) = BambuMQTTClient._parse_kprofile_entries([entry], "0.4", log_errors=True)

        assert profile.nozzle_pos is None
        assert profile.nozzle_sn is None

    @pytest.mark.parametrize("value", [-1, "-1", None, "", "x", True, 1.5])
    def test_no_position_is_none(self, value):
        # Studio's own "no nozzle" is -1; anything that is not a position is the same.
        assert kprofile_nozzle_pos(value) is None

    @pytest.mark.parametrize(("value", "expected"), [(0, 0), (1, 1), (16, 16), ("19", 19)])
    def test_a_position_is_kept(self, value, expected):
        assert kprofile_nozzle_pos(value) == expected

    def test_an_empty_serial_is_none(self):
        entry = {**RACK_TABLE[0], "nozzle_sn": ""}

        (profile,) = BambuMQTTClient._parse_kprofile_entries([entry], "0.4", log_errors=True)

        assert (profile.nozzle_pos, profile.nozzle_sn) == (16, None)


class TestTheCommandFields:
    def test_both_keys_go_out_together(self):
        assert kprofile_nozzle_fields(19, "SN4") == {"nozzle_pos": 19, "nozzle_sn": "SN4"}

    def test_a_position_without_a_serial_sends_an_empty_one(self):
        # Studio sends the pair whenever the position is set.
        assert kprofile_nozzle_fields(19, None) == {"nozzle_pos": 19, "nozzle_sn": ""}

    @pytest.mark.parametrize("pos", [None, -1])
    def test_no_position_sends_neither(self, pos):
        assert kprofile_nozzle_fields(pos, "SN4") == {}


class TestWritingToThePrinter:
    @pytest.fixture
    def client(self):
        client = BambuMQTTClient(ip_address="192.168.1.100", serial_number="H3CTEST", access_code="12345678")
        client.state.connected = True
        client._client = MagicMock()
        return client

    @staticmethod
    def _sent(client):
        return json.loads(client._client.publish.call_args[0][1])["print"]

    def test_set_names_the_nozzle(self, client):
        client.set_kprofile(
            filament_id="Pb452a8e",
            name="Polymaker PETG 0.6 HF N4",
            k_value="0.012000",
            nozzle_diameter="0.6",
            nozzle_id="HH00-0.6",
            nozzle_pos=19,
            nozzle_sn="SN-HOTEND-000004",
        )

        entry = self._sent(client)["filaments"][0]
        assert (entry["nozzle_pos"], entry["nozzle_sn"]) == (19, "SN-HOTEND-000004")

    def test_set_without_a_nozzle_sends_what_it_did_before(self, client):
        client.set_kprofile(filament_id="GFL99", name="test", k_value="0.022000")

        entry = self._sent(client)["filaments"][0]
        assert "nozzle_pos" not in entry
        assert "nozzle_sn" not in entry

    def test_batch_names_each_entrys_own_nozzle(self, client):
        client.set_kprofiles_batch(
            [
                {"filament_id": "Pb452a8e", "name": "N1", "k_value": "0.016000", "nozzle_pos": 16, "nozzle_sn": "A"},
                {"filament_id": "Pb452a8e", "name": "N3", "k_value": "0.015000", "nozzle_pos": 18, "nozzle_sn": "C"},
                {"filament_id": "GFL99", "name": "plain", "k_value": "0.020000", "nozzle_pos": None},
            ]
        )

        first, second, plain = self._sent(client)["filaments"]
        assert (first["nozzle_pos"], first["nozzle_sn"]) == (16, "A")
        assert (second["nozzle_pos"], second["nozzle_sn"]) == (18, "C")
        assert "nozzle_pos" not in plain

    def test_delete_names_the_nozzle(self, client):
        client.delete_kprofile(
            cali_idx=1, filament_id="Pb452a8e", nozzle_id="HS00-0.4", nozzle_pos=18, nozzle_sn="SN-HOTEND-000003"
        )

        command = self._sent(client)
        assert (command["nozzle_pos"], command["nozzle_sn"]) == (18, "SN-HOTEND-000003")

    def test_a_dual_nozzle_delete_names_it_too(self, client):
        client.model = "H2C"

        client.delete_kprofile(cali_idx=1, filament_id="GFA00", nozzle_id="HH00-0.4", nozzle_pos=17, nozzle_sn="B")

        command = self._sent(client)
        assert "setting_id" not in command  # still the dual-nozzle form
        assert (command["nozzle_pos"], command["nozzle_sn"]) == (17, "B")

    def test_delete_without_a_nozzle_sends_what_it_did_before(self, client):
        client.delete_kprofile(cali_idx=1, filament_id="GFA00", nozzle_id="HS00-0.4")

        assert "nozzle_pos" not in self._sent(client)


class TestAPrinterWithoutARackIsSentWhatItWasBefore:
    """The whole command, key for key, as measured on the code before #3828.

    A printer that sends no ``nozzle_pos`` (X1, P1, A1, H2D, an H2C) must get
    exactly these; the values were dumped from the commit this branch started
    from and compared with what the same calls publish now.
    """

    @pytest.fixture(params=["X1C", "P1S", "A1", "H2D", "H2C"])
    def client(self, request):
        client = BambuMQTTClient(
            ip_address="192.0.2.1", serial_number="TESTSERIAL", access_code="12345678", model=request.param
        )
        client.state.connected = True
        client._client = MagicMock()
        return client

    @staticmethod
    def _sent(client):
        return json.loads(client._client.publish.call_args[0][1])["print"]

    @staticmethod
    def _entry(**over):
        entry = {
            "ams_id": 0,
            "cali_idx": -1,
            "extruder_id": 0,
            "filament_id": "GFL99",
            "k_value": "0.022000",
            "n_coef": "0.000000",
            "name": "t",
            "nozzle_diameter": "0.4",
            "nozzle_id": "HS00-0.4",
            "setting_id": "S",
            "tray_id": 0,
        }
        entry.update(over)
        return entry

    def test_set(self, client):
        client.set_kprofile(filament_id="GFL99", name="t", k_value="0.022000", setting_id="S")

        assert self._sent(client) == {
            "command": "extrusion_cali_set",
            "filaments": [self._entry()],
            "nozzle_diameter": "0.4",
            "sequence_id": str(SEQUENCE_ID_START + 1),
        }

    def test_an_edit_in_place(self, client):
        client.set_kprofile(
            filament_id="GFL99", name="t", k_value="0.022000", extruder_id=1, setting_id="S", slot_id=2, cali_idx=2
        )

        assert self._sent(client)["filaments"] == [self._entry(cali_idx=2, extruder_id=1)]

    def test_a_batch(self, client):
        profile = {
            "filament_id": "GFL99",
            "name": "t",
            "k_value": "0.022000",
            "nozzle_id": "HS00-0.4",
            "extruder_id": 0,
            "setting_id": "S",
            "slot_id": 0,
        }
        # With and without the keys a rack profile carries: neither reaches the printer.
        client.set_kprofiles_batch([profile, {**profile, "nozzle_pos": None, "nozzle_sn": None}])

        assert self._sent(client) == {
            "command": "extrusion_cali_set",
            "filaments": [self._entry(), self._entry()],
            "nozzle_diameter": "0.4",
            "sequence_id": str(SEQUENCE_ID_START + 1),
        }

    def test_a_delete(self, client):
        client.delete_kprofile(1, "GFL99", "HS00-0.4", extruder_id=1, setting_id="S")

        expected = {
            "cali_idx": 1,
            "command": "extrusion_cali_del",
            "extruder_id": 1,
            "filament_id": "GFL99",
            "nozzle_diameter": "0.4",
            "nozzle_id": "HS00-0.4",
            "sequence_id": str(SEQUENCE_ID_START + 1),
        }
        # A dual-nozzle printer's delete carries no setting_id, before and now.
        if client.model not in ("H2D", "H2C"):
            expected["setting_id"] = "S"
        assert self._sent(client) == expected

    def test_selecting_a_profile_on_a_slot(self, client):
        client.extrusion_cali_sel(0, 1, 3, "GFL99", nozzle_diameter="0.4")

        assert self._sent(client) == {
            "ams_id": 0,
            "cali_idx": 3,
            "command": "extrusion_cali_sel",
            "filament_id": "GFL99",
            "nozzle_diameter": "0.4",
            "sequence_id": "0",
            "slot_id": 1,
            "tray_id": 1,
        }


def _hotend(nozzle_id, diameter, flow, addr_id=None):
    return {"id": nozzle_id, "diameter": diameter, "type": flow, "addr_id": addr_id, "serial_number": f"SN{nozzle_id}"}


def _h3c(nozzle_rack, units=({"id": 32, "info": "2006"},), vt_tray=()):
    """An H3C's state: an AMS 3H as unit 32 and the hotends it lists."""
    return SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01"), SimpleNamespace(nozzle_diameter="")],
        nozzle_rack=nozzle_rack,
        ams_extruder_map={},
        ams_switch_inlet=None,
        raw_data={"ams": list(units), "vt_tray": list(vt_tray)},
    )


# Hotend 1 (0.4 standard) is on the toolhead: id 0, its position in addr_id.
H3C_RACK = [
    _hotend(0, "0.4", "HS01", addr_id=0),
    _hotend(17, "0.4", "HS01"),
    _hotend(18, "0.4", "HS01"),
    _hotend(19, "0.6", "HH01"),
    _hotend(23, "0.4", "HS01"),
]


class TestARackSlotsOwnHotend:
    def test_a_slot_of_another_size_is_not_the_mounted_nozzle(self):
        # Slot 4 feeds the 0.6 high-flow hotend while a 0.4 is mounted.
        resolved = resolve_slot_nozzle(_h3c(H3C_RACK), 32, 3, "H3C")

        assert (resolved.diameter, resolved.flow) == ("0.6", "HH")

    def test_the_mounted_hotend_is_found_by_its_rack_position(self):
        state = _h3c(H3C_RACK)

        assert rack_hotend_for_slot(state, 32, 0)["id"] == 0
        assert resolve_slot_nozzle(state, 32, 0, "H3C").diameter == "0.4"

    def test_an_external_input_feeds_hotend_255_minus_its_id(self):
        # Ext-8 is input 248, stored as (255, 3); hotend 8 is rack position 7.
        state = _h3c(H3C_RACK, vt_tray=[{"id": "248"}])

        assert rack_hotend_for_slot(state, 255, 3)["id"] == 23

    def test_a_hotend_the_printer_has_not_listed_falls_back(self):
        # Slot 6's hotend is not in the list: the toolhead nozzle, as before.
        state = _h3c(H3C_RACK)

        assert rack_hotend_for_slot(state, 32, 5) is None
        resolved = resolve_slot_nozzle(state, 32, 5, "H3C")
        assert resolved.diameter == "0.4"
        # The mounted nozzle's flow is not this hotend's: unknown, which matches any.
        assert resolved.flow is None
        assert resolved.flow_matches("HH00-0.4")

    def test_a_listed_hotend_without_a_diameter_falls_back(self):
        state = _h3c([_hotend(0, "0.4", "HS01", addr_id=0), _hotend(19, "", "")])

        assert resolve_slot_nozzle(state, 32, 3, "H3C").diameter == "0.4"

    def test_an_h2c_slot_is_not_tied_to_a_rack_nozzle(self):
        # The H2C lists rack nozzles 16-21 too, but its AMS feeds an extruder.
        state = SimpleNamespace(
            nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HH01")] * 2,
            nozzle_rack=[_hotend(16, "0.6", "HH01"), _hotend(19, "0.8", "HS01")],
            ams_extruder_map={"0": 0},
            ams_switch_inlet=None,
            raw_data={"ams": [{"id": 0, "info": "1003"}], "vt_tray": [{"id": "254"}, {"id": "255"}]},
        )

        assert rack_hotend_for_slot(state, 0, 3) is None
        assert rack_hotend_for_slot(state, 255, 0) is None
        assert resolve_slot_nozzle(state, 0, 3, "H2C").diameter == "0.4"

    def test_a_single_nozzle_printer_is_unchanged(self):
        state = SimpleNamespace(
            nozzles=[SimpleNamespace(nozzle_diameter="0.6", nozzle_type="")],
            ams_extruder_map=None,
            ams_switch_inlet=None,
        )

        assert rack_hotend_for_slot(state, 0, 1) is None
        assert resolve_slot_nozzle(state, 0, 1, "X1C").diameter == "0.6"


class TestBackingUpTheTable:
    @staticmethod
    async def _backed_up(db_session, printer_factory, table):
        from unittest.mock import AsyncMock, patch

        from backend.app.services.github_backup import GitHubBackupService

        await printer_factory(serial_number="H3CTEST0000001")
        client = MagicMock()
        client.state.connected = True
        client.get_kprofiles = AsyncMock(side_effect=lambda nozzle_diameter: table if nozzle_diameter == "0.4" else [])
        files: dict = {}
        with patch("backend.app.services.github_backup.printer_manager") as manager:
            manager.get_client.return_value = client
            await GitHubBackupService()._collect_kprofiles(db_session, files)
        return files["kprofiles/H3CTEST0000001/0.4.json"]["profiles"]

    @pytest.mark.asyncio
    async def test_a_rack_profile_is_saved_with_its_nozzle(self, db_session, printer_factory):
        table = BambuMQTTClient._parse_kprofile_entries(RACK_TABLE, "0.4", log_errors=True)

        saved = await self._backed_up(db_session, printer_factory, table)

        assert [(p["nozzle_pos"], p["nozzle_sn"]) for p in saved] == [
            (16, "SN-HOTEND-000001"),
            (18, "SN-HOTEND-000003"),
        ]

    @pytest.mark.asyncio
    async def test_other_printers_backups_do_not_change(self, db_session, printer_factory):
        entry = {"cali_idx": 3, "filament_id": "GFA00", "name": "Bambu PLA", "k_value": "0.020000"}
        table = BambuMQTTClient._parse_kprofile_entries([entry], "0.4", log_errors=True)

        (saved,) = await self._backed_up(db_session, printer_factory, table)

        assert "nozzle_pos" not in saved
        assert "nozzle_sn" not in saved


class TestAStoredProfileBelongsToOneRackNozzle:
    """A spool's stored K profile names the rack hotend it is for (#3828)."""

    def test_a_rack_slot_names_its_hotend(self):
        assert resolve_slot_nozzle(_h3c(H3C_RACK), 32, 3, "H3C").nozzle_pos == 19

    def test_a_slot_whose_hotend_is_not_listed_still_names_it(self):
        assert resolve_slot_nozzle(_h3c(H3C_RACK), 32, 5, "H3C").nozzle_pos == 21

    def test_a_printer_without_a_rack_names_none(self):
        state = SimpleNamespace(
            nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01")],
            nozzle_rack=[],
            ams_extruder_map={},
            ams_switch_inlet=None,
            raw_data={"ams": [{"id": 0, "info": "1001"}], "vt_tray": []},
        )

        assert resolve_slot_nozzle(state, 0, 1, "P2S").nozzle_pos is None

    def test_another_hotends_profile_of_the_same_size_and_flow_is_not_this_slots(self):
        slot_three = resolve_slot_nozzle(_h3c(H3C_RACK), 32, 2, "H3C")
        nozzle_one = SimpleNamespace(nozzle_type="HS", nozzle_pos=16)
        nozzle_three = SimpleNamespace(nozzle_type="HS", nozzle_pos=18)

        assert slot_three.applies(nozzle_one) is False
        assert slot_three.applies(nozzle_three) is True

    def test_a_row_stored_before_the_nozzle_was_recorded_still_applies(self):
        slot_three = resolve_slot_nozzle(_h3c(H3C_RACK), 32, 2, "H3C")

        assert slot_three.applies(SimpleNamespace(nozzle_type=None, nozzle_pos=None)) is True

    def test_a_printer_without_a_rack_takes_a_row_whatever_it_names(self):
        from backend.app.services.slot_nozzle import SlotNozzle

        assert SlotNozzle(extruder=0, diameter="0.4", flow="HS").applies(
            SimpleNamespace(nozzle_type="HS", nozzle_pos=16)
        )


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _Session:
    """One list of rows per queried model."""

    def __init__(self, rows: dict):
        self._rows = rows

    async def execute(self, stmt):
        return _Rows(self._rows.get(stmt.column_descriptions[0]["entity"].__name__, []))


class TestTheStoredProfileLookupIsPerRackNozzle:
    async def _find(self, nozzle_pos):
        from unittest.mock import AsyncMock, patch

        from backend.app.services.slot_kprofile import find_slot_kprofile_for_extruder

        def row(pos, cali_idx):
            return SimpleNamespace(
                nozzle_type="HS", nozzle_pos=pos, cali_idx=cali_idx, k_value=0.02, name=f"N{pos}", extruder=0
            )

        session = _Session(
            {
                "SpoolAssignment": [SimpleNamespace(spool_id=7)],
                "SpoolKProfile": [row(16, 3), row(18, 1)],
                "Spool": [SimpleNamespace(id=7, slicer_filament="Pb452a8e", slicer_filament_name="")],
            }
        )
        with patch(
            "backend.app.services.slot_kprofile.spoolman_owns_assignments", new_callable=AsyncMock, return_value=False
        ):
            return await find_slot_kprofile_for_extruder(
                session,
                printer_id=1,
                ams_id=32,
                tray_id=2,
                extruder=0,
                nozzle_diameter="0.4",
                flow="HS",
                nozzle_pos=nozzle_pos,
            )

    @pytest.mark.asyncio
    async def test_the_row_of_the_slots_own_hotend_is_found(self):
        assert (await self._find(18)).cali_idx == 1

    @pytest.mark.asyncio
    async def test_a_hotend_with_no_row_gets_none_not_a_neighbours(self):
        assert await self._find(20) is None

    @pytest.mark.asyncio
    async def test_without_a_rack_the_first_row_still_answers(self):
        assert (await self._find(None)).cali_idx == 3


class TestSlicingIsLeftAsItWas:
    """The TPU nozzles are flows for K profiles only. E3D High Flow is sliced for
    since #4152: both slicer CLIs take it as a flow of their own."""

    @pytest.mark.parametrize("reported", ["HT01", "HU01", "HE01"])
    def test_a_tpu_nozzle_names_no_flow_to_slice_for(self, reported):
        from backend.app.services.nozzle_volume_type import flow_of

        assert flow_of(reported) is None

    def test_the_slice_request_takes_no_tpu_flow(self):
        from backend.app.schemas.slicer import SliceRequest

        annotation = str(SliceRequest.model_fields["nozzle_volume_type"].annotation)
        assert "Standard" in annotation and "High Flow" in annotation and "E3D High Flow" in annotation
        assert "TPU" not in annotation

    def test_a_tpu_nozzle_in_an_h2c_rack_is_matched_as_before(self):
        from backend.app.services.bambu_mqtt import _rack_slot_is_eligible

        tpu = {"id": 16, "diameter": "0.4", "type": "HU01"}

        assert _rack_slot_is_eligible(tpu, "0.4", "Standard") is True
        assert _rack_slot_is_eligible(tpu, "0.4", "High Flow") is False

    def test_an_e3d_nozzle_in_an_h2c_rack_is_a_flow_of_its_own(self):
        """#4152: E3D High Flow read as Standard put an E3D group on a Standard nozzle."""
        from backend.app.services.bambu_mqtt import _rack_slot_is_eligible

        e3d = {"id": 16, "diameter": "0.4", "type": "HB01"}
        standard = {"id": 17, "diameter": "0.4", "type": "HS01"}

        assert _rack_slot_is_eligible(e3d, "0.4", "E3D High Flow") is True
        assert _rack_slot_is_eligible(standard, "0.4", "E3D High Flow") is False
        assert _rack_slot_is_eligible(e3d, "0.4", "Standard") is False
        assert _rack_slot_is_eligible(e3d, "0.4", "High Flow") is False
        assert _rack_slot_is_eligible({"id": 18, "diameter": "0.4", "type": ""}, "0.4", "E3D High Flow") is True
        # A flow name or code it doesn't know is matched as before.
        assert _rack_slot_is_eligible(e3d, "0.4", "Hybrid") is True
