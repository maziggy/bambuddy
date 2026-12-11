"""Spools in the dryer whose filament was never fed: planned from their inventory assignment (#3892).

A spool dropped into an AMS slot without feeding its filament leaves the slot
blank to the printer, yet the dryer heats it. When the inventory (the built-in
one, or Spoolman's slot rows in Spoolman mode) has a spool assigned to that
slot, the drying plan counts it as a loaded tray of the same filament, marked
``assigned_not_loaded``. Its filament end is not in the inlet, so Studio's
pull-out rule does not apply to it.
"""

import logging
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services.drying_plan import (
    DEFAULT_MATERIAL_TABLE,
    assigned_spool_tray,
    assigned_trays,
    blank_slot_trays,
    bypass_trays,
    dryer_trays,
    is_physically_empty,
    plan_drying,
)

PETG = {"tray_type": "PETG", "tray_info_idx": "GFG00"}  # Bambu PETG Basic
PLA = {"tray_type": "PLA", "tray_info_idx": "GFA00"}  # Bambu PLA Basic
TPU95 = {"tray_type": "TPU", "tray_info_idx": "GFU01"}  # Bambu TPU 95A
EMPTY = {"tray_type": "", "tray_info_idx": ""}
# What the H3C reports for an AMS 3H slot whose spool feeds its hotend through the bypass inlet.
NO_SPOOL = {"tray_type": "", "tray_info_idx": "", "state": 9, "exists": False}


def spool(material: str, slicer_filament: str | None = None, **fields) -> Spool:
    return Spool(material=material, slicer_filament=slicer_filament, label_weight=1000, **fields)


def ams2pro(*trays: dict, module_type: str = "n3f", unit_id: int = 0) -> dict:
    return {"id": unit_id, "module_type": module_type, "tray": [{"id": str(i), **t} for i, t in enumerate(trays)]}


def ams_ht(tray: dict) -> dict:
    return {"id": 128, "module_type": "n3s", "tray": [{"id": "0", **tray}]}


def ams3h(slots: dict[int, dict], dryer_slots=(5, 7)) -> dict:
    trays = [{"id": str(slot), **slots.get(slot, EMPTY)} for slot in range(9)]
    return {"id": 32, "module_type": "n10a", "tray": trays, "dry_zone_slots": list(dryer_slots)}


class TestAssignedSpoolTray:
    def test_a_setting_id_names_the_studio_filament(self):
        tray = assigned_spool_tray(spool("PLA", "GFSA01_02", subtype="Matte"))
        assert (tray["tray_type"], tray["tray_info_idx"], tray["tray_sub_brands"]) == ("PLA", "GFA01", "PLA Matte")
        assert tray["assigned_not_loaded"] is True

    def test_the_presets_name_is_kept(self):
        tray = assigned_spool_tray(spool("PETG", "GFG02", slicer_filament_name="Bambu PETG HF"))
        assert (tray["tray_info_idx"], tray["tray_sub_brands"]) == ("GFG02", "Bambu PETG HF")

    def test_no_preset_leaves_the_material(self):
        tray = assigned_spool_tray(spool("PLA"))
        assert (tray["tray_type"], tray["tray_info_idx"], tray["tray_sub_brands"]) == ("PLA", "", "PLA")

    def test_a_spoolman_spool_as_mapped_reads_the_same(self):
        """``_map_spoolman_spool``'s dict: the Studio preset from the spool's bambu_slicer_filament extra."""
        mapped = {"material": "PLA", "subtype": "Matte", "slicer_filament": "GFSA01_02", "slicer_filament_name": None}
        tray = assigned_spool_tray(mapped)
        assert (tray["tray_type"], tray["tray_info_idx"], tray["tray_sub_brands"]) == ("PLA", "GFA01", "PLA Matte")
        assert tray["assigned_not_loaded"] is True


class TestIsPhysicallyEmpty:
    """As the card's getEmptySlotKind: the presence bit decides when it is known, else state 9 / 10."""

    def test_the_presence_bit_wins_over_the_state(self):
        """A spool the printer cannot identify: state 9 says empty, tray_exist_bits says a spool is there."""
        assert is_physically_empty({"tray_type": "", "state": 9, "exists": True}) is False
        assert is_physically_empty({"tray_type": "", "state": 11, "exists": False}) is True

    def test_without_the_presence_bit_the_state_decides(self):
        assert is_physically_empty({"tray_type": "", "state": 9}) is True
        assert is_physically_empty({"tray_type": "", "state": "10"}) is True
        assert is_physically_empty({"tray_type": "", "state": 11}) is False

    def test_a_tray_with_filament_is_never_empty(self):
        assert is_physically_empty({"tray_type": "PLA", "state": 9, "exists": False}) is False


class TestThePlanCountsTheSpool:
    def test_an_unloaded_pla_lowers_the_ams_2_pro_plan(self):
        unit = ams2pro(PETG, EMPTY, EMPTY, EMPTY)
        assigned = {3: assigned_spool_tray(spool("PLA", "GFA01", subtype="Matte"))}

        without = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False)
        plan = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False, assigned=assigned)

        assert (without.temp, without.limiting_slots) == (65, (0,))
        assert (plan.temp, plan.hours, plan.filament, plan.limiting_slots) == (45, 12, "PLA", (3,))
        row = plan.trays[3]
        assert (row.name, row.source, row.temp, row.assigned_not_loaded) == ("Bambu PLA Matte", "studio", 45, True)
        assert plan.trays[0].assigned_not_loaded is False

    def test_an_unloaded_tpu_in_an_ams_ht_dries_at_studios_temperature(self):
        """Loaded, TPU's 45 °C heat distortion temp needs its end pulled out above 45; unloaded there is no end."""
        assigned = {0: assigned_spool_tray(spool("TPU", "GFU02"))}

        plan = plan_drying(ams_ht(EMPTY), DEFAULT_MATERIAL_TABLE, printing=False, assigned=assigned)
        loaded = plan_drying(
            ams_ht({"tray_type": "TPU", "tray_info_idx": "GFU02"}), DEFAULT_MATERIAL_TABLE, printing=False
        )

        assert (plan.temp, plan.hours, plan.inlet_safe_temp, plan.pull_out_slots) == (75, 18, 75, ())
        assert plan.trays[0].name == "Bambu TPU for AMS"
        assert (loaded.temp, loaded.inlet_safe_temp, loaded.pull_out_slots) == (75, 45, (0,))

    def test_only_loaded_spools_are_pulled_out(self):
        """A loaded PETG sets 65 °C, above an unloaded TPU 95A's 45 °C heat distortion temp: nothing to pull."""
        unit = ams2pro(PETG, EMPTY, module_type="n3s")
        assigned = {1: assigned_spool_tray(spool("TPU", "GFU01"))}

        plan = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False, assigned=assigned)
        both_loaded = plan_drying(ams2pro(PETG, TPU95, module_type="n3s"), DEFAULT_MATERIAL_TABLE, printing=False)

        assert (plan.temp, plan.hours, plan.inlet_safe_temp, plan.pull_out_slots) == (65, 18, 65, ())
        assert (both_loaded.inlet_safe_temp, both_loaded.pull_out_slots) == (45, (1,))

    def test_while_printing_it_is_capped_as_a_loaded_spool(self):
        assigned = {0: assigned_spool_tray(spool("PETG", "GFG00"))}
        plan = plan_drying(ams2pro(EMPTY), DEFAULT_MATERIAL_TABLE, printing=True, assigned=assigned)
        loaded = plan_drying(ams2pro(PETG), DEFAULT_MATERIAL_TABLE, printing=True)
        assert (plan.printing, plan.temp, plan.hours) == (True, 55, 12)
        assert plan.temp == loaded.temp

    def test_an_opted_out_material_is_not_counted(self):
        table = {**DEFAULT_MATERIAL_TABLE, "PLA": {}}
        assigned = {0: assigned_spool_tray(spool("PLA", "GFA00"))}
        plan = plan_drying(ams2pro(EMPTY), table, printing=False, assigned=assigned)
        assert (plan.trays[0].opted_out, plan.trays[0].assigned_not_loaded, plan.temp) == (True, True, None)

    def test_a_custom_preset_falls_back_to_the_material_table(self):
        assigned = {0: assigned_spool_tray(spool("PETG", "PFUS1234abcd"))}
        plan = plan_drying(ams2pro(EMPTY), DEFAULT_MATERIAL_TABLE, printing=False, assigned=assigned)
        assert (plan.trays[0].source, plan.temp) == ("material", 65)

    def test_a_loaded_tray_wins_over_the_assignment(self):
        """The assignment is only read for a slot the printer reports blank."""
        assigned = {0: assigned_spool_tray(spool("PLA", "GFA00"))}
        plan = plan_drying(ams2pro(PETG), DEFAULT_MATERIAL_TABLE, printing=False, assigned=assigned)
        assert (plan.trays[0].material, plan.trays[0].assigned_not_loaded, plan.temp) == ("PETG", False, 65)

    def test_an_ams_3h_slot_outside_the_dryer_is_ignored(self):
        assigned = {
            0: assigned_spool_tray(spool("PLA", "GFA00")),
            5: assigned_spool_tray(spool("PETG", "GFG00")),
        }
        plan = plan_drying(ams3h({7: TPU95}), DEFAULT_MATERIAL_TABLE, printing=False, assigned=assigned)
        assert [(t.slot, t.material, t.assigned_not_loaded) for t in plan.trays] == [
            (5, "PETG", True),
            (7, "TPU", False),
        ]
        assert (plan.temp, plan.limiting_slots) == (65, (5,))
        assert [slot for slot, _ in dryer_trays(ams3h({}), assigned)] == [5, 7]


def vt(tray_id: int, **tray) -> dict:
    """An external input as ``vt_tray`` reports it; 247-255 on a rack printer, 255 - id is its hotend."""
    return {"id": str(tray_id), "tray_type": "", **tray}


# Soft TPU fed through the bypass inlet of hotend 6 (slot 6, tray id 5): input 250.
TPU_ON_250 = vt(250, tray_type="TPU", tray_info_idx="GFU00", tray_color="000000FF")


class TestBypassFedSlots:
    """A rack AMS dryer slot whose filament reaches the hotend through its bypass inlet (#3892).

    The printer reports the slot empty and the filament on the hotend's
    external input, which the card shows on the slot since #3927.
    """

    def test_the_external_inputs_filament_is_planned_on_the_slot(self):
        unit = ams3h({5: NO_SPOOL, 7: PLA})

        bypass = bypass_trays(unit, [vt(254), TPU_ON_250])
        plan = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False, assigned=bypass)

        assert list(bypass) == [5]
        row = plan.trays[0]
        assert (row.slot, row.material, row.name, row.source, row.bypass, row.assigned_not_loaded) == (
            5,
            "TPU",
            "Bambu TPU 95A HF",
            "studio",
            True,
            False,
        )
        assert plan.trays[1].bypass is False
        # PLA's 55 °C limits the cycle; TPU's 18 h sets its length.
        assert (plan.temp, plan.hours, plan.limiting_slots, plan.longest_slots) == (55, 18, (7,), (5,))

    def test_it_counts_as_loaded_for_the_inlet_rule(self):
        """Fed filament: Studio's 75 °C for TPU 95A HF is above its 70 °C heat distortion temp."""
        unit = ams3h({5: NO_SPOOL})
        bypass = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False, assigned=bypass_trays(unit, [TPU_ON_250]))
        assigned = plan_drying(
            unit, DEFAULT_MATERIAL_TABLE, printing=False, assigned={5: assigned_spool_tray(spool("TPU", "GFU00"))}
        )
        assert (bypass.temp, bypass.inlet_safe_temp, bypass.pull_out_slots) == (75, 70, (5,))
        assert (assigned.temp, assigned.inlet_safe_temp, assigned.pull_out_slots) == (75, 75, ())

    def test_a_loaded_slot_keeps_its_own_tray(self):
        assert bypass_trays(ams3h({5: PETG}), [TPU_ON_250]) == {}

    def test_a_blank_slot_with_a_spool_in_it_is_not_bypass_fed(self):
        """A spool the printer cannot identify (exists) stays "?" on the card, so it is not the input's."""
        assert bypass_trays(ams3h({5: {**NO_SPOOL, "state": 11, "exists": True}}), [TPU_ON_250]) == {}
        assert list(bypass_trays(ams3h({5: {"tray_type": "", "state": 9}}), [TPU_ON_250])) == [5]

    def test_a_slot_outside_the_dryer_is_ignored(self):
        """Input 255 feeds hotend 1 (slot 0), which the dryer does not reach."""
        unit = ams3h({0: NO_SPOOL, 5: NO_SPOOL, 7: NO_SPOOL})
        assert bypass_trays(unit, [vt(255, tray_type="TPU", tray_info_idx="GFU00"), vt(250), vt(248)]) == {}

    def test_a_non_rack_unit_is_ignored(self):
        """An AMS 2 Pro's slots do not feed per-hotend inputs; 254 / 255 are its printer's external spools."""
        unit = ams2pro({**NO_SPOOL}, {**NO_SPOOL})
        assert bypass_trays(unit, [vt(255, tray_type="TPU"), vt(254, tray_type="PLA")]) == {}
        assert bypass_trays(ams_ht(NO_SPOOL), [vt(255, tray_type="TPU")]) == {}

    @pytest.mark.asyncio
    async def test_it_beats_a_spool_assigned_to_the_slot(self, db_session, printer_factory):
        """The printer's report over what the user last told Bambuddy."""
        printer = await printer_factory(model="H3C")
        petg = spool("PETG", "GFG00")
        db_session.add(petg)
        await db_session.flush()
        db_session.add(SpoolAssignment(spool_id=petg.id, printer_id=printer.id, ams_id=32, tray_id=5))
        await db_session.commit()
        unit = ams3h({5: NO_SPOOL, 7: NO_SPOOL})

        found = await blank_slot_trays(db_session, printer.id, unit, [TPU_ON_250])
        without = await blank_slot_trays(db_session, printer.id, unit, [])

        assert (found[5]["tray_type"], found[5].get("bypass"), found[5].get("assigned_not_loaded")) == (
            "TPU",
            True,
            None,
        )
        assert (without[5]["tray_type"], without[5]["assigned_not_loaded"]) == ("PETG", True)
        plan = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False, assigned=found)
        assert [(row.slot, row.material, row.bypass) for row in plan.trays] == [(5, "TPU", True), (7, None, False)]


@pytest.fixture
async def assigned_printer(db_session, printer_factory):
    """A printer whose AMS 2 Pro slot 4 and AMS HT hold assigned spools."""
    printer = await printer_factory(model="H3C")
    pla = spool("PLA", "GFA01", subtype="Matte")
    tpu = spool("TPU", "GFU02")
    db_session.add_all([pla, tpu])
    await db_session.flush()
    db_session.add_all(
        [
            SpoolAssignment(spool_id=pla.id, printer_id=printer.id, ams_id=0, tray_id=3),
            SpoolAssignment(spool_id=tpu.id, printer_id=printer.id, ams_id=128, tray_id=0),
        ]
    )
    await db_session.commit()
    return printer


class TestAssignedTrays:
    @pytest.mark.asyncio
    async def test_the_built_in_inventory_answers_for_blank_slots(self, db_session, assigned_printer):
        found = await assigned_trays(db_session, assigned_printer.id, ams2pro(PETG, EMPTY, EMPTY, EMPTY))
        ht = await assigned_trays(db_session, assigned_printer.id, ams_ht(EMPTY))

        assert {slot: tray["tray_info_idx"] for slot, tray in found.items()} == {3: "GFA01"}
        assert {slot: tray["tray_info_idx"] for slot, tray in ht.items()} == {0: "GFU02"}

    @pytest.mark.asyncio
    async def test_spoolman_mode_ignores_the_built_in_rows(self, db_session, assigned_printer):
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        await db_session.commit()
        client = spoolman_client()
        with patch("backend.app.services.spoolman.get_spoolman_client", new=AsyncMock(return_value=client)):
            assert await assigned_trays(db_session, assigned_printer.id, ams_ht(EMPTY)) == {}
        client.get_spool.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_blank_slot_or_no_dryer_reads_nothing(self, db_session, assigned_printer):
        assert await assigned_trays(db_session, assigned_printer.id, ams2pro(PETG, PLA, PETG, PLA)) == {}
        assert await assigned_trays(db_session, assigned_printer.id, ams2pro(EMPTY, module_type="ams")) == {}

    @pytest.mark.asyncio
    async def test_an_archived_spool_is_not_in_the_dryer(self, db_session, assigned_printer):
        from datetime import datetime

        for archived in (await db_session.execute(Spool.__table__.select())).all():
            await db_session.execute(
                Spool.__table__.update().where(Spool.id == archived.id).values(archived_at=datetime(2026, 1, 1))
            )
        await db_session.commit()
        assert await assigned_trays(db_session, assigned_printer.id, ams_ht(EMPTY)) == {}


def spoolman_spool(spool_id: int, material: str, preset: str | None = None, name: str = "", **fields) -> dict:
    """A spool as Spoolman's API returns it; Bambuddy keeps the Studio preset in a JSON-encoded extra field."""
    extra = {"bambu_slicer_filament": f'"{preset}"'} if preset else {}
    return {"id": spool_id, "filament": {"material": material, "name": name}, "extra": extra, **fields}


def spoolman_client(*spools: dict, failing: tuple[int, ...] = ()) -> AsyncMock:
    by_id = {spool["id"]: spool for spool in spools}

    async def get_spool(spool_id: int) -> dict:
        if spool_id in failing:
            raise RuntimeError("Spoolman unreachable")
        return by_id[spool_id]

    client = AsyncMock()
    client.get_spool = AsyncMock(side_effect=get_spool)
    return client


@pytest.fixture
async def spoolman_printer(db_session, printer_factory):
    """Spoolman mode: Spoolman spools 55 and 56 sit in the AMS 2 Pro's slots 3 and 2, spool 57 in loaded slot 0."""
    printer = await printer_factory(model="X1C")
    db_session.add_all(
        [
            Settings(key="spoolman_enabled", value="true"),
            SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=3, spoolman_spool_id=55),
            SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=2, spoolman_spool_id=56),
            SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=57),
            SpoolmanSlotAssignment(printer_id=printer.id, ams_id=1, tray_id=1, spoolman_spool_id=58),
        ]
    )
    await db_session.commit()
    return printer


class TestSpoolmanAssignedTrays:
    """Spoolman keeps a blank slot's row while the presence bit says a spool is there
    (main._expire_spoolman_empty_slots), so the plan reads the spool from Spoolman."""

    @pytest.mark.asyncio
    async def test_a_blank_slots_spoolman_spool_is_planned(self, db_session, spoolman_printer):
        client = spoolman_client(
            spoolman_spool(55, "PLA", "GFSA01_02", name="Matte Scarlet Red"),
            spoolman_spool(56, "PETG"),
        )
        unit = ams2pro(PETG, PETG, {**EMPTY, "exists": True}, {**EMPTY, "exists": True})
        with patch("backend.app.services.spoolman.get_spoolman_client", new=AsyncMock(return_value=client)):
            found = await assigned_trays(db_session, spoolman_printer.id, unit)

        assert {slot: (t["tray_type"], t["tray_info_idx"], t["assigned_not_loaded"]) for slot, t in found.items()} == {
            2: ("PETG", "", True),
            3: ("PLA", "GFA01", True),
        }
        # Only the blank slots' spools are fetched: loaded slot 0 and the other unit are not.
        assert sorted(call.args[0] for call in client.get_spool.await_args_list) == [55, 56]
        plan = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False, assigned=found)
        assert (plan.temp, plan.limiting_slots, plan.trays[3].name) == (45, (3,), "Bambu PLA Matte")

    @pytest.mark.asyncio
    async def test_an_unreadable_or_archived_spool_is_left_out(self, db_session, spoolman_printer, caplog):
        client = spoolman_client(spoolman_spool(56, "PETG", archived=True), failing=(55,))
        unit = ams2pro(PETG, PLA, EMPTY, EMPTY)
        with (
            patch("backend.app.services.spoolman.get_spoolman_client", new=AsyncMock(return_value=client)),
            caplog.at_level(logging.WARNING, logger="backend.app.services.drying_plan"),
        ):
            assert await assigned_trays(db_session, spoolman_printer.id, unit) == {}
        assert "Spoolman spool 55" in caplog.text

    @pytest.mark.asyncio
    async def test_spoolman_not_connected_plans_from_the_printer_alone(self, db_session, spoolman_printer):
        with patch("backend.app.services.spoolman.get_spoolman_client", new=AsyncMock(return_value=None)):
            assert await assigned_trays(db_session, spoolman_printer.id, ams2pro(PETG, PLA, EMPTY, EMPTY)) == {}

    @pytest.mark.asyncio
    async def test_a_bypass_fed_slot_still_wins(self, db_session, printer_factory):
        printer = await printer_factory(model="H3C")
        db_session.add_all(
            [
                Settings(key="spoolman_enabled", value="true"),
                SpoolmanSlotAssignment(printer_id=printer.id, ams_id=32, tray_id=5, spoolman_spool_id=55),
            ]
        )
        await db_session.commit()
        client = spoolman_client(spoolman_spool(55, "PETG", "GFG00"))
        unit = ams3h({5: NO_SPOOL, 7: PLA})
        with patch("backend.app.services.spoolman.get_spoolman_client", new=AsyncMock(return_value=client)):
            found = await blank_slot_trays(db_session, printer.id, unit, [TPU_ON_250])
            without = await blank_slot_trays(db_session, printer.id, unit, [])
        assert (found[5]["tray_type"], found[5].get("bypass")) == ("TPU", True)
        assert (without[5]["tray_type"], without[5]["assigned_not_loaded"]) == ("PETG", True)
