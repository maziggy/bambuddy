"""Bambu Studio's AMS drying settings per filament, generated from its profiles (#3892).

scripts/generate_filament_tables.py reads them through each filament's
"inherits" chain from the preset that defines its filament_id. About 150 printer
presets repeat the temperature and time with only the first four of the eight
entries, copies from before the AMS 3H and 3P; these cover that rule, the
ambiguities that stop the script, and what the committed table holds.
"""

import importlib.util
from pathlib import Path

import pytest

from backend.app.utils.filament_drying import FILAMENT_DRYING, FULLY_DRYABLE_IN
from backend.app.utils.filament_names import BUILTIN_FILAMENT_NAMES

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "generate_filament_tables.py"
_spec = importlib.util.spec_from_file_location("generate_filament_tables_3892", SCRIPT)
assert _spec and _spec.loader
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

PLA_TEMPS = ["45", "45", "45", "45", "55", "55", "55", "55"]
PLA_TIMES = ["12", "12", "12", "12", "12", "12", "12", "12"]


def _docs(**overrides) -> dict[str, dict]:
    """A PLA family: fdm_filament_pla carries the drying keys, PLA Basic's @base the id, two printer presets."""
    docs = {
        "fdm_filament_pla": {
            "filament_dev_ams_drying_temperature": PLA_TEMPS,
            "filament_dev_ams_drying_time": PLA_TIMES,
            "filament_dev_drying_softening_temperature": ["50", "50", "65", "65"],
            "filament_dev_ams_drying_heat_distortion_temperature": ["45", "45", "60", "60"],
            "filament_dev_ams_drying_ams_limitations": ["1", "0", "2", "3"],
        },
        "Bambu PLA Basic @base": {"inherits": "fdm_filament_pla", "filament_id": "GFA00"},
        "Bambu PLA Basic @BBL X1C": {"inherits": "Bambu PLA Basic @base", "instantiation": "true"},
        # A large-nozzle preset with the stale four-entry copy.
        "Bambu PLA Basic @BBL X2D 0.8 nozzle": {
            "inherits": "Bambu PLA Basic @base",
            "instantiation": "true",
            "filament_dev_ams_drying_temperature": ["45", "45", "45", "45"],
            "filament_dev_ams_drying_time": ["12", "12", "12", "12"],
        },
    }
    for name, fields in overrides.items():
        docs.setdefault(name, {}).update(fields)
    return docs


PRESETS = [
    ("Bambu PLA Basic @BBL X1C", "GFSA00", "GFA00"),
    ("Bambu PLA Basic @BBL X2D 0.8 nozzle", "GFSA00_08", "GFA00"),
]


class TestTheConflictRule:
    def test_the_base_chain_answers_and_the_four_entry_copy_is_ignored(self):
        table, skipped = gen.drying_table(_docs(), PRESETS)

        per_type, fully = table["GFA00"]
        assert skipped == []
        # (idle temp, idle hours, printing temp, printing hours, softening, heat distortion)
        assert per_type == {
            "n3f": (45, 12, 45, 12, 50, 45),
            "n3s": (45, 12, 45, 12, 50, 45),
            "n10a": (55, 12, 55, 12, 65, 60),
            "n11a": (55, 12, 55, 12, 65, 60),
        }
        assert fully == ("n3f", "n3s", "n10a", "n11a")

    def test_a_printer_preset_that_really_differs_stops_the_run(self):
        """A per-printer drying value the table has no place for is not guessed at."""
        docs = _docs(**{"Bambu PLA Basic @BBL X2D 0.8 nozzle": {"filament_dev_ams_drying_temperature": ["50"] * 4}})
        with pytest.raises(SystemExit, match="does not start with"):
            gen.drying_table(docs, PRESETS)

    def test_a_printer_preset_with_its_own_softening_temperature_stops_the_run(self):
        """Only temperature and time have the stale-copy excuse; the other keys must match exactly."""
        docs = _docs(**{"Bambu PLA Basic @BBL X1C": {"filament_dev_drying_softening_temperature": ["50", "50", "65"]}})
        with pytest.raises(SystemExit, match="softening"):
            gen.drying_table(docs, PRESETS)

    def test_a_base_with_only_four_entries_stops_the_run(self):
        """The AMS 3H and 3P values would be unknown (Studio would read the AMS 2 Pro's)."""
        docs = _docs(fdm_filament_pla={"filament_dev_ams_drying_temperature": PLA_TEMPS[:4]})
        with pytest.raises(SystemExit, match="expected 8"):
            gen.drying_table(docs, PRESETS)

    def test_one_softening_value_answers_for_every_type(self):
        """As Studio's FillPerTypeMap reads an old single-value preset."""
        docs = _docs(fdm_filament_pla={"filament_dev_drying_softening_temperature": ["50"]})
        per_type, _ = gen.drying_table(docs, PRESETS)[0]["GFA00"]
        assert {values[4] for values in per_type.values()} == {50}

    def test_a_filament_without_drying_values_is_left_out(self):
        docs = _docs()
        for key in ("filament_dev_ams_drying_temperature", "filament_dev_ams_drying_time"):
            del docs["fdm_filament_pla"][key]
        del docs["Bambu PLA Basic @BBL X2D 0.8 nozzle"]
        table, skipped = gen.drying_table(docs, PRESETS[:1])
        assert table == {}
        assert skipped == ["GFA00 (Bambu PLA Basic @base): no drying temperature and time"]

    def test_a_fraction_stops_the_run_and_a_whole_float_is_read(self):
        times = ["12", "8.0", "12", "8.0", "8.0", "8.0", "12", "12"]
        docs = _docs(**{"fdm_filament_pla": {"filament_dev_ams_drying_time": times}})
        del docs["Bambu PLA Basic @BBL X2D 0.8 nozzle"]
        per_type, _ = gen.drying_table(docs, PRESETS[:1])[0]["GFA00"]
        assert per_type["n3s"][1] == 8

        docs["fdm_filament_pla"]["filament_dev_ams_drying_time"] = ["12.5"] * 8
        with pytest.raises(SystemExit, match="whole number"):
            gen.drying_table(docs, PRESETS[:1])


class TestLimitations:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (["1", "2"], ("n3s", "n10a")),  # PA: the two dryers that reach 85 °C
            (["-1"], ()),  # PPA, PPS: none
            ([], ()),
        ],
    )
    def test_the_types_that_dry_it_completely(self, raw, expected):
        docs = _docs(fdm_filament_pla={"filament_dev_ams_drying_ams_limitations": raw})
        del docs["Bambu PLA Basic @BBL X2D 0.8 nozzle"]
        assert gen.drying_table(docs, PRESETS[:1])[0]["GFA00"][1] == expected

    def test_an_unknown_ams_type_stops_the_run(self):
        docs = _docs(fdm_filament_pla={"filament_dev_ams_drying_ams_limitations": ["1", "4"]})
        with pytest.raises(SystemExit, match="does not know"):
            gen.drying_table(docs, PRESETS)


class TestTheCommittedTable:
    @pytest.mark.parametrize(
        ("filament_id", "temp", "hours"),
        [
            # Studio's AMS 3H idle values the issue quotes, as Studio shows them.
            ("GFA00", 55, 12),  # PLA Basic
            ("GFS05", 60, 12),  # Support for PLA/PETG
            ("GFG00", 65, 12),  # PETG Basic
            ("GFU06", 75, 18),  # TPU 75A
            ("GFN04", 85, 12),  # PAHT-CF
        ],
    )
    def test_the_ams_3h_values_match_studio(self, filament_id, temp, hours):
        assert FILAMENT_DRYING[filament_id]["n10a"][:2] == (temp, hours)

    def test_every_filament_has_drying_settings(self):
        assert set(FILAMENT_DRYING) == set(BUILTIN_FILAMENT_NAMES) == set(FULLY_DRYABLE_IN)

    def test_the_ams_2_pro_cannot_fully_dry_what_needs_more_than_65(self):
        """The reading of filament_dev_ams_drying_ams_limitations the module docstring gives."""
        for filament_id, per_type in FILAMENT_DRYING.items():
            assert ("n3f" in FULLY_DRYABLE_IN[filament_id]) == (per_type["n3s"][0] <= 65), filament_id

    def test_the_header_names_the_studio_profile_version(self):
        text = (REPO_ROOT / "backend" / "app" / "utils" / "filament_drying.py").read_text(encoding="utf-8")
        assert "profile version" in text.splitlines()[2]
