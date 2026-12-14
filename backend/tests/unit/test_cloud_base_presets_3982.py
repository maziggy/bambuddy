"""The presets a custom cloud preset inherits from come from Bambu Studio (#3982).

Bambu Cloud's preset list no longer returns Bambu's own presets, so Profiles >
Bambu Cloud > New Preset had nothing to offer as the base. The generator reads
them from a Bambu Studio checkout, with the setting_id the cloud takes as
``base_id``: these cover how it reads them and what the committed table holds.
"""

import importlib.util
import json
import re
from pathlib import Path

import pytest

from backend.app.utils.cloud_base_presets import CLOUD_BASE_PRESETS

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "generate_filament_tables.py"
_spec = importlib.util.spec_from_file_location("generate_filament_tables_3982", SCRIPT)
assert _spec and _spec.loader
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _profiles(root: Path, presets: dict[str, dict[str, dict]]) -> Path:
    """A Bambu Studio profiles folder with ``presets`` per BBL.json list."""
    profiles = root / "resources" / "profiles"
    bbl = {"name": "Bambu Lab", "version": "02.09.00.89"}
    for key, by_name in presets.items():
        folder = key.removesuffix("_list")
        entries = []
        for name, doc in by_name.items():
            sub_path = f"{folder}/{name}.json"
            entries.append({"name": name, "sub_path": sub_path})
            _write(profiles / "BBL" / sub_path, {"name": name, **doc})
        bbl[key] = entries
    _write(profiles / "BBL.json", bbl)
    return profiles


def _presets(**overrides: dict[str, dict]) -> dict[str, dict[str, dict]]:
    presets = {
        "filament_list": {
            "fdm_filament_pla": {"instantiation": "false"},
            "Bambu PLA Basic @BBL X1C": {
                "inherits": "fdm_filament_pla",
                "setting_id": "GFSA00",
                "instantiation": "true",
            },
            "Bambu ABS @BBL A1": {"inherits": "fdm_filament_pla", "setting_id": "GFSB00_07", "instantiation": "true"},
        },
        "process_list": {
            "fdm_process_common": {"instantiation": "false"},
            "0.20mm Standard @BBL X1C": {"setting_id": "GP004", "instantiation": "true"},
        },
        "machine_list": {
            "fdm_machine_common": {"instantiation": "false"},
            "Bambu Lab X1 Carbon 0.4 nozzle": {"setting_id": "GM001", "instantiation": "true"},
        },
    }
    presets.update(overrides)
    return presets


class TestReadingAStudioCheckout:
    def test_pickable_presets_per_cloud_type_by_name(self, tmp_path):
        profiles = _profiles(tmp_path, _presets())

        assert gen.base_presets(profiles) == {
            "filament": [("GFSB00_07", "Bambu ABS @BBL A1"), ("GFSA00", "Bambu PLA Basic @BBL X1C")],
            "print": [("GP004", "0.20mm Standard @BBL X1C")],
            "printer": [("GM001", "Bambu Lab X1 Carbon 0.4 nozzle")],
        }

    def test_a_pickable_preset_without_setting_id_stops_the_run(self, tmp_path):
        broken = {"machine_list": {"Bambu Lab X1 Carbon 0.4 nozzle": {"instantiation": "true"}}}
        profiles = _profiles(tmp_path, _presets(**broken))

        with pytest.raises(SystemExit, match="no setting_id"):
            gen.base_presets(profiles)

    def test_one_setting_id_on_two_presets_stops_the_run(self, tmp_path):
        clash = {"process_list": {"0.20mm Standard @BBL X1C": {"setting_id": "GFSA00", "instantiation": "true"}}}
        profiles = _profiles(tmp_path, _presets(**clash))

        with pytest.raises(SystemExit, match="GFSA00"):
            gen.base_presets(profiles)

    def test_a_type_without_presets_stops_the_run(self, tmp_path):
        profiles = _profiles(tmp_path, _presets(process_list={"fdm_process_common": {"instantiation": "false"}}))

        with pytest.raises(SystemExit, match="no print presets"):
            gen.base_presets(profiles)


class TestTheCommittedTable:
    def test_every_cloud_preset_type_has_presets(self):
        assert set(CLOUD_BASE_PRESETS) == {"filament", "print", "printer"}
        assert all(CLOUD_BASE_PRESETS.values())

    def test_setting_ids_are_unique(self):
        ids = [setting_id for presets in CLOUD_BASE_PRESETS.values() for setting_id, _name in presets]
        assert len(ids) == len(set(ids))

    def test_bambu_pla_basic_is_offered_with_its_cloud_id(self):
        assert ("GFSA00", "Bambu PLA Basic @BBL X1C") in CLOUD_BASE_PRESETS["filament"]

    def test_the_header_names_the_studio_profile_version(self):
        head = (REPO_ROOT / "backend/app/utils/cloud_base_presets.py").read_text(encoding="utf-8")[:400]
        assert "scripts/generate_filament_tables.py" in head
        assert re.search(r"profile version \d{2}\.\d{2}\.\d{2}\.\d{2}", head), head
