"""The shared drying plan: what an AMS dryer should dry its spools at (#3892).

One function answers for auto-drying and the drying popover, so they cannot
disagree. Each tray takes Bambu Studio's setting for its filament_id, else its
tag's, else the material table's row; the dryer dries at the lowest temperature
for the longest time, and names the spool that set the temperature. An AMS 3H
dries only its drying zone's two slots.
"""

import pytest

from backend.app.services import drying_plan
from backend.app.services.drying_plan import (
    DEFAULT_MATERIAL_TABLE,
    dryer_humidity_percent,
    dryer_trays,
    dryer_type,
    plan_drying,
    resolve_material_key,
)

PLA = {"tray_type": "PLA", "tray_info_idx": "GFA00"}  # Bambu PLA Basic
PETG = {"tray_type": "PETG", "tray_info_idx": "GFG00"}  # Bambu PETG Basic
SUPPORT = {"tray_type": "PLA-S", "tray_info_idx": "GFS05"}  # Support for PLA/PETG
TPU = {"tray_type": "TPU", "tray_info_idx": "GFU06"}  # TPU 75A
TPU95 = {"tray_type": "TPU", "tray_info_idx": "GFU01"}  # Bambu TPU 95A
PA = {"tray_type": "PA-CF", "tray_info_idx": "GFN03"}  # Bambu PA-CF
EMPTY = {"tray_type": ""}


def ams3h(slots: dict[int, dict], dryer_slots=(5, 7), **extra) -> dict:
    """The H3C's AMS 3H (unit 32) as raw_data carries it: nine trays, the dryer's slots lifted on."""
    trays = [{"id": str(slot), **slots.get(slot, EMPTY)} for slot in range(9)]
    unit = {"id": 32, "module_type": "n10a", "tray": trays, **extra}
    if dryer_slots is not None:
        unit["dry_zone_slots"] = list(dryer_slots)
    return unit


def ams2pro(*trays: dict, module_type: str = "n3f") -> dict:
    return {"id": 0, "module_type": module_type, "tray": [{"id": str(i), **t} for i, t in enumerate(trays)]}


class TestMixedSpools:
    def test_pla_and_petg_in_the_ams_3h_dryer_dry_at_plas_55(self):
        """The issue's case: the popover suggested PETG's 65 °C, above PLA's 60 °C heat distortion temp."""
        plan = plan_drying(ams3h({5: PETG, 7: PLA}), DEFAULT_MATERIAL_TABLE, printing=False)

        assert (plan.temp, plan.hours, plan.filament) == (55, 12, "PLA")
        # PLA's 60 °C heat distortion temp is above 55, so it does not bind.
        assert (plan.inlet_safe_temp, plan.pull_out_slots) == (55, ())
        assert plan.limiting_slots == (7,)
        assert plan.longest_slots == (5, 7)
        assert [(t.slot, t.name, t.source, t.temp) for t in plan.trays] == [
            (5, "Bambu PETG Basic", "studio", 65),
            (7, "Bambu PLA Basic", "studio", 55),
        ]

    def test_support_for_pla_gets_studios_60_not_plas_row(self):
        """Its tray_type is PLA-S, which the material table read as PLA's 45 °C."""
        plan = plan_drying(ams3h({5: SUPPORT, 7: SUPPORT}), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.temp, plan.hours) == (60, 12)

    def test_the_longest_time_wins_and_both_spools_are_named(self):
        plan = plan_drying(ams3h({5: TPU, 7: PLA}), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.temp, plan.hours) == (55, 18)
        assert plan.limiting_slots == (7,)
        assert plan.longest_slots == (5,)


class TestTheAms3hDriesOnlyItsDryerSlots:
    def test_trays_outside_the_dryer_are_ignored(self):
        """Seven of the nine slots are not heated; a cooler or slower spool there changes nothing."""
        unit = ams3h({0: PLA, 1: TPU, 5: PETG, 7: SUPPORT})

        plan = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=False)

        assert [t.slot for t in plan.trays] == [5, 7]
        assert (plan.temp, plan.hours) == (60, 12)
        assert plan.dryer_slots == (5, 7)

    def test_without_a_reported_drying_zone_no_slot_counts(self):
        """Not all nine: until the printer says which two it dries, none is known to be."""
        plan = plan_drying(ams3h({0: PLA, 5: PETG}, dryer_slots=None), DEFAULT_MATERIAL_TABLE, printing=False)
        assert plan.trays == ()
        assert plan.temp is None
        assert plan.dryer_slots == ()

    def test_slots_follow_the_tray_ids_not_the_list_order(self):
        unit = ams3h({5: PETG, 7: PLA})
        unit["tray"].reverse()
        assert [slot for slot, _ in dryer_trays(unit)] == [5, 7]

    def test_an_ams_2_pro_dries_every_tray(self):
        plan = plan_drying(ams2pro(PETG, PLA, EMPTY, TPU), DEFAULT_MATERIAL_TABLE, printing=False)
        assert [t.slot for t in plan.trays] == [0, 1, 2, 3]
        assert plan.dryer_slots is None
        assert (plan.temp, plan.hours) == (45, 12)


class TestFullyDryable:
    def test_pa_in_an_ams_2_pro_is_reported_and_still_counted(self):
        """Studio only warns ("may not be completely dried"); its 65 °C still caps the dryer."""
        plan = plan_drying(ams2pro(PA), DEFAULT_MATERIAL_TABLE, printing=False)
        (row,) = plan.trays
        assert row.fully_dryable is False
        assert (plan.temp, plan.hours) == (65, 12)

    def test_pa_in_the_ams_3h_dries_fully_at_85(self):
        plan = plan_drying(ams3h({5: PA}), DEFAULT_MATERIAL_TABLE, printing=False)
        assert plan.trays[0].fully_dryable is True
        assert plan.temp == 85

    def test_pa_next_to_pla_in_an_ams_2_pro_takes_plas_temperature(self):
        plan = plan_drying(ams2pro(PA, PLA), DEFAULT_MATERIAL_TABLE, printing=False)
        assert plan.temp == 45
        assert plan.limiting_slots == (1,)


class TestWhilePrinting:
    @pytest.mark.parametrize(
        ("unit", "temp", "hours"),
        [
            # min(printing 55, softening 60, heat distortion 75) on the AMS 2 Pro
            (ams2pro(PETG), 55, 12),
            # min(50, 55, 50): Support for PLA/PETG on the AMS 2 Pro
            (ams2pro(SUPPORT), 50, 12),
            # min(65, 70, 70), and TPU's 18 h for printing
            (ams3h({5: TPU}), 65, 18),
            # PETG on the AMS 3H: min(65, 75, 70)
            (ams3h({5: PETG}), 65, 12),
        ],
    )
    def test_studio_rows_take_the_lowest_of_printing_softening_and_heat_distortion(self, unit, temp, hours):
        plan = plan_drying(unit, DEFAULT_MATERIAL_TABLE, printing=True)
        assert (plan.temp, plan.hours) == (temp, hours)

    @pytest.mark.parametrize(
        ("softening", "distortion", "temp"),
        [
            # Studio's data never prints a filament above these, so a made-up row has to.
            (60, 65, 60),  # the softening temperature binds
            (68, 62, 62),  # the heat distortion temperature binds
        ],
    )
    def test_a_printing_temp_above_the_filaments_limits_is_lowered(self, monkeypatch, softening, distortion, temp):
        """maziggy's review: the cap must hold even though no current Studio row needs it."""
        monkeypatch.setitem(drying_plan.FILAMENT_DRYING, "GFZ98", {"n10a": (70, 12, 70, 12, softening, distortion)})
        tray = {"tray_type": "PLA", "tray_info_idx": "GFZ98"}

        plan = plan_drying(ams3h({5: tray}), DEFAULT_MATERIAL_TABLE, printing=True)

        assert (plan.trays[0].source, plan.temp, plan.hours) == ("studio", temp, 12)
        # Idle, the row's own temperature stands.
        assert plan_drying(ams3h({5: tray}), DEFAULT_MATERIAL_TABLE, printing=False).temp == 70

    def test_fallback_rows_keep_the_old_cap(self):
        """No softening temperature to cap at: 5 °C under the idle temperature, never below 40 °C."""
        petg = plan_drying(ams2pro({"tray_type": "PETG"}), DEFAULT_MATERIAL_TABLE, printing=True)
        pla = plan_drying(ams2pro({"tray_type": "PLA"}), DEFAULT_MATERIAL_TABLE, printing=True)
        assert (petg.temp, petg.hours) == (60, 12)
        assert pla.temp == 40


class TestTagFallback:
    def test_a_filament_studio_does_not_know_takes_its_tags_values(self):
        tray = {"tray_type": "PEEK", "tray_info_idx": "GFZ99", "drying_temp": "55", "drying_time": "8"}
        plan = plan_drying(ams3h({5: tray}), DEFAULT_MATERIAL_TABLE, printing=False)
        assert plan.trays[0].source == "tag"
        assert (plan.temp, plan.hours) == (55, 8)

    def test_a_tag_is_held_to_the_material_tables_temperature_for_its_ams(self):
        """A PLA tag says 55 °C whatever dries it; the AMS 2 Pro's PLA row says 45 °C."""
        tray = {"tray_type": "PLA", "tray_info_idx": "GFZ99", "drying_temp": "55", "drying_time": "8"}
        plan = plan_drying(ams2pro(tray), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.trays[0].source, plan.temp, plan.hours) == ("tag", 45, 8)
        # A row without this column does not hold it to an invented number.
        table = {"PLA": {"n3s": 45, "n3s_hours": 12}}
        assert plan_drying(ams2pro(tray), table, printing=False).temp == 55

    def test_a_tag_is_held_to_the_dryers_ceiling_and_capped_while_printing(self):
        tray = {"tray_type": "ABS", "drying_temp": "80", "drying_time": "8"}
        assert plan_drying(ams2pro(tray), DEFAULT_MATERIAL_TABLE, printing=False).temp == 65
        assert plan_drying(ams2pro(tray), DEFAULT_MATERIAL_TABLE, printing=True).temp == 60

    @pytest.mark.parametrize(("unit", "ceiling"), [(ams2pro, 65), (lambda tray: ams3h({5: tray}), 85)])
    def test_a_tag_on_a_material_without_a_row_is_held_to_the_dryers_ceiling(self, unit, ceiling):
        """maziggy's review: nothing else holds a tag down when its material has no table row."""
        tray = {"tray_type": "PEEK", "drying_temp": "120", "drying_time": "8"}

        plan = plan_drying(unit(tray), DEFAULT_MATERIAL_TABLE, printing=False)

        assert (plan.trays[0].source, plan.temp, plan.hours) == ("tag", ceiling, 8)
        assert ceiling == drying_plan.DRYER_MAX_TEMP[plan.dryer]

    @pytest.mark.parametrize(("temp", "hours"), [("0", "0"), ("", ""), ("55", "0"), (None, None)])
    def test_an_empty_tag_falls_through_to_the_material_table(self, temp, hours):
        tray = {"tray_type": "PLA", "drying_temp": temp, "drying_time": hours}
        plan = plan_drying(ams2pro(tray), DEFAULT_MATERIAL_TABLE, printing=False)
        assert plan.trays[0].source == "material"


class TestMaterialFallback:
    def test_a_composite_reaches_its_base_row_through_the_aliases(self):
        """PA6-CF -> PA (#3067), by the AMS HT column on the AMS 3H, as the popover always has."""
        tray = {"tray_type": "PA6-CF"}
        on_3h = plan_drying(ams3h({5: tray}), DEFAULT_MATERIAL_TABLE, printing=False)
        on_2pro = plan_drying(ams2pro(tray), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (on_3h.temp, on_3h.hours, on_3h.filament) == (85, 12, "PA")
        assert on_3h.trays[0].source == "material"
        assert on_3h.trays[0].fully_dryable is None
        assert on_2pro.temp == 65

    def test_the_users_own_row_is_used(self):
        table = {**DEFAULT_MATERIAL_TABLE, "PLA": {"n3f": 50, "n3s": 52, "n3f_hours": 6, "n3s_hours": 7}}
        plan = plan_drying(ams3h({5: {"tray_type": "PLA"}}), table, printing=False)
        assert (plan.temp, plan.hours) == (52, 7)

    def test_an_empty_row_still_means_skip(self):
        plan = plan_drying(ams2pro({"tray_type": "PLA"}), {"PLA": {}}, printing=False)
        assert plan.trays[0].source is None
        assert plan.temp is None

    def test_a_material_nobody_has_a_row_for_adds_nothing(self):
        plan = plan_drying(ams2pro({"tray_type": "PEEK"}, PLA), DEFAULT_MATERIAL_TABLE, printing=False)
        assert plan.trays[0].source is None
        assert plan.trays[0].material == "PEEK"
        assert plan.temp == 45

    def test_studio_wins_over_the_users_table(self):
        """The generated table is the default; the material table answers only without a profile."""
        table = {**DEFAULT_MATERIAL_TABLE, "PLA": {"n3f": 40, "n3s": 40, "n3f_hours": 4, "n3s_hours": 4}}
        plan = plan_drying(ams3h({5: PLA}), table, printing=False)
        assert (plan.temp, plan.hours) == (55, 12)


class TestFilamentEndsInTheInlet:
    """Above a loaded spool's heat distortion temp Studio starts only once its filament end is pulled out
    of the inlet (AMSDryControl.cpp). ``temp`` stays Studio's recommendation; ``inlet_safe_temp`` needs
    nothing pulled out, and ``pull_out_slots`` are the slots Studio marks."""

    def test_tpu_alone_in_an_ams_ht(self):
        plan = plan_drying(ams2pro(TPU95, module_type="n3s"), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.temp, plan.hours, plan.inlet_safe_temp, plan.pull_out_slots) == (75, 18, 45, (0,))
        assert plan.limiting_slots == (0,)
        assert plan.trays[0].heat_distortion_temp == 45

    def test_petg_and_support_for_pla_in_an_ams_2_pro(self):
        """Support for PLA/PETG sets 60 °C (PETG wants 65); its heat distortion temp is 50 °C."""
        plan = plan_drying(ams2pro(PETG, SUPPORT), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.temp, plan.filament, plan.limiting_slots) == (60, "PLA", (1,))
        assert (plan.inlet_safe_temp, plan.pull_out_slots) == (50, (1,))

    def test_only_the_spools_below_the_temperature_are_marked(self):
        """PETG sets 65 °C; TPU 95A's heat distortion temp (45 °C) is below it, PETG's (75 °C) is not."""
        plan = plan_drying(ams2pro(PETG, TPU95, module_type="n3s"), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.temp, plan.hours, plan.limiting_slots) == (65, 18, (0,))
        assert (plan.inlet_safe_temp, plan.pull_out_slots) == (45, (1,))

    def test_pla_and_petg_in_the_ams_3h_need_nothing_pulled_out(self):
        plan = plan_drying(ams3h({5: PETG, 7: PLA}), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.temp, plan.inlet_safe_temp, plan.pull_out_slots) == (55, 55, ())

    def test_while_printing_nothing_is_above_a_heat_distortion_temp(self):
        plan = plan_drying(ams2pro(PETG, SUPPORT), DEFAULT_MATERIAL_TABLE, printing=True)
        assert (plan.temp, plan.inlet_safe_temp, plan.pull_out_slots) == (50, 50, ())

    def test_fallback_rows_have_no_heat_distortion_temp(self):
        plan = plan_drying(ams2pro({"tray_type": "PETG"}), DEFAULT_MATERIAL_TABLE, printing=False)
        assert (plan.temp, plan.inlet_safe_temp, plan.pull_out_slots) == (65, 65, ())


class TestEmptyRowOptsOut:
    """An empty material row has always meant "do not auto-dry this material"; Studio's data does not undo it."""

    def test_a_studio_profiled_spool_of_an_opted_out_material_is_not_dried(self):
        table = {**DEFAULT_MATERIAL_TABLE, "PLA": {}}
        plan = plan_drying(ams3h({5: PLA}), table, printing=False)
        assert plan.trays[0].opted_out is True
        assert plan.trays[0].source is None
        assert plan.temp is None

    def test_the_rest_of_the_dryer_still_counts(self):
        table = {**DEFAULT_MATERIAL_TABLE, "PLA": {}}
        plan = plan_drying(ams3h({5: PETG, 7: PLA}), table, printing=False)
        assert (plan.temp, plan.limiting_slots) == (65, (5,))

    def test_an_edited_row_does_not_override_studio(self):
        """Only the opt-out reaches a profiled spool; a changed number is the fallback's."""
        table = {**DEFAULT_MATERIAL_TABLE, "PETG": {"n3f": 50, "n3s": 50, "n3f_hours": 4, "n3s_hours": 4}}
        assert plan_drying(ams3h({5: PETG}), table, printing=False).temp == 65


class TestDryers:
    @pytest.mark.parametrize(
        ("unit", "expected"),
        [
            ({"id": 0, "module_type": "n3f"}, "n3f"),
            ({"id": 128, "module_type": "n3s"}, "n3s"),
            ({"id": 32, "module_type": "n10a"}, "n10a"),
            # The AMS 3H before get_version names its module: known by its unit id.
            ({"id": 32}, "n10a"),
            ({"id": 0, "module_type": "ams"}, None),
            ({"id": 0}, None),
        ],
    )
    def test_dryer_type(self, unit, expected):
        assert dryer_type(unit) == expected

    def test_a_unit_that_cannot_dry_has_no_plan(self):
        assert (
            plan_drying({"id": 0, "module_type": "ams", "tray": [PLA]}, DEFAULT_MATERIAL_TABLE, printing=False) is None
        )

    def test_the_ams_3h_humidity_is_its_drying_zones(self):
        unit = ams3h({}, humidity_raw="30", dry_zone_humidity_raw="70")
        assert dryer_humidity_percent(unit) == 70
        assert dryer_humidity_percent({"module_type": "n3f", "humidity_raw": "30"}) == 30

    def test_resolve_material_key(self):
        assert resolve_material_key("PA6-CF", DEFAULT_MATERIAL_TABLE) == "PA"
        assert resolve_material_key("PLA Basic", DEFAULT_MATERIAL_TABLE) == "PLA"
        assert resolve_material_key("   ", DEFAULT_MATERIAL_TABLE) is None
