"""The filament tables come from Bambu Studio's profile files (#3850).

Bambu Cloud's public preset list, which scripts/generate_filament_tables.py
read before, returns nothing now. The script reads a Bambu Studio checkout
instead: these cover how it reads one, and what the committed output holds.
"""

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from backend.app.core.catalog_defaults import DEFAULT_COLOR_CATALOG, color_key
from backend.app.core.catalog_studio_colors import STUDIO_COLOR_CATALOG
from backend.app.schemas.spool import normalize_effect_type, normalize_extra_colors
from backend.app.utils.filament_names import BUILTIN_FILAMENT_NAMES

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "generate_filament_tables.py"
_spec = importlib.util.spec_from_file_location("generate_filament_tables", SCRIPT)
assert _spec and _spec.loader
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

# The ids the hand-kept table in routes/cloud.py had before it was generated.
HAND_KEPT_IDS = [
    "GFA00",
    "GFA01",
    "GFA02",
    "GFA05",
    "GFA06",
    "GFA07",
    "GFA08",
    "GFA09",
    "GFA10",
    "GFA11",
    "GFA12",
    "GFA13",
    "GFA15",
    "GFA16",
    "GFA17",
    "GFA18",
    "GFA19",
    "GFA50",
    "GFB00",
    "GFB01",
    "GFB02",
    "GFB50",
    "GFB51",
    "GFB60",
    "GFB61",
    "GFB98",
    "GFB99",
    "GFC00",
    "GFC01",
    "GFC99",
    "GFG00",
    "GFG01",
    "GFG02",
    "GFG03",
    "GFG50",
    "GFG60",
    "GFG96",
    "GFG97",
    "GFG98",
    "GFG99",
    "GFL00",
    "GFL01",
    "GFL03",
    "GFL04",
    "GFL05",
    "GFL06",
    "GFL50",
    "GFL51",
    "GFL52",
    "GFL53",
    "GFL54",
    "GFL55",
    "GFL95",
    "GFL96",
    "GFL98",
    "GFL99",
    "GFN03",
    "GFN04",
    "GFN05",
    "GFN06",
    "GFN08",
    "GFN96",
    "GFN97",
    "GFN98",
    "GFN99",
    "GFP95",
    "GFP96",
    "GFP97",
    "GFP98",
    "GFP99",
    "GFR98",
    "GFR99",
    "GFS00",
    "GFS01",
    "GFS02",
    "GFS03",
    "GFS04",
    "GFS05",
    "GFS06",
    "GFS97",
    "GFS98",
    "GFS99",
    "GFSNL02",
    "GFSNL03",
    "GFSNL04",
    "GFSNL05",
    "GFSNL06",
    "GFSNL07",
    "GFSNL08",
    "GFT01",
    "GFT02",
    "GFT97",
    "GFT98",
    "GFU00",
    "GFU01",
    "GFU02",
    "GFU03",
    "GFU04",
    "GFU98",
    "GFU99",
]


def _write(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _color(fila_id, code, fila_type, name, colors, kind="单色"):
    return {
        "fila_id": fila_id,
        "fila_color_code": code,
        "fila_type": fila_type,
        "fila_color_name": {"en": name, "de": "x"},
        "fila_color": colors,
        "fila_color_type": kind,
    }


@pytest.fixture
def profiles(tmp_path) -> Path:
    """A Bambu Studio profiles folder with just enough in it."""
    root = tmp_path / "resources" / "profiles"
    presets = {
        "fdm_filament_pla": {"type": "filament", "instantiation": "false"},
        "Bambu PLA Basic @base": {"inherits": "fdm_filament_pla", "filament_id": "GFA00", "instantiation": "false"},
        "Bambu PLA Basic @BBL X1C": {
            "inherits": "Bambu PLA Basic @base",
            "setting_id": "GFSA00",
            "instantiation": "true",
        },
        "Bambu PLA Matte @base": {"inherits": "fdm_filament_pla", "filament_id": "GFA01", "instantiation": "false"},
        # A P1P preset of Matte with the setting_id of another filament.
        "Bambu PLA Matte @BBL P1P": {
            "inherits": "Bambu PLA Matte @base",
            "setting_id": "GFSA05_10",
            "instantiation": "true",
        },
        "Bambu PLA Silk @base": {"inherits": "fdm_filament_pla", "filament_id": "GFA05", "instantiation": "false"},
        "Bambu PLA Silk @BBL X1C": {
            "inherits": "Bambu PLA Silk @base",
            "setting_id": "GFSA05_02",
            "instantiation": "true",
        },
        "Bambu TPU 75A(2.85mm) @base": {
            "inherits": "fdm_filament_pla",
            "filament_id": "GFU06",
            "instantiation": "false",
        },
        "Bambu TPU 75A(2.85mm) @BBL H3C": {
            "inherits": "Bambu TPU 75A(2.85mm) @base",
            "setting_id": "GFSU06_00",
            "instantiation": "true",
        },
    }
    filament_list = []
    for name, doc in presets.items():
        sub_path = f"filament/{name}.json"
        filament_list.append({"name": name, "sub_path": sub_path})
        _write(root / "BBL" / sub_path, {"name": name, **doc})
    _write(root / "BBL.json", {"name": "Bambu Lab", "version": "02.09.00.89", "filament_list": filament_list})
    colors = [
        _color("GFA00", "10100", "PLA Basic", "Jade White", ["#FAFAFAFF"]),  # hand-kept, hex differs
        _color("GFA00", "10602", "PLA Basic", "Blue Gray", ["#5B6579FF"]),  # the hand-kept "Blue Grey"
        _color("GFA00", "10900", "PLA Basic", "Arctic Whisper", ["#9CDBD9FF", "#FFFFFFFF"], "渐变色"),
        _color("GFA05", "13901", "PLA Silk", "Gilded Rose", ["#FF9425FF", "#C16784FF"], "多拼色"),
        _color("GFC00", "60103", "PC", "Transparent", ["#00000000"]),
        _color("GFU06", "56300", "TPU 75A (2.85mm)", "Mandarin Orange", ["#ffa06aFF"]),
    ]
    _write(root / "BBL" / "filament" / "filaments_color_codes.json", {"data": colors, "total": len(colors)})
    return root


class TestReadingAStudioCheckout:
    def test_each_preset_gets_its_filament_id_through_inherits(self, profiles):
        presets = gen.read_presets(profiles)
        assert sorted(presets) == [
            ("Bambu PLA Basic @BBL X1C", "GFSA00", "GFA00"),
            ("Bambu PLA Matte @BBL P1P", "GFSA05_10", "GFA01"),
            ("Bambu PLA Silk @BBL X1C", "GFSA05_02", "GFA05"),
            ("Bambu TPU 75A(2.85mm) @BBL H3C", "GFSU06_00", "GFU06"),
        ]

    def test_only_presets_the_rule_gets_wrong_are_listed(self, profiles):
        assert gen.setting_id_exceptions(gen.read_presets(profiles)) == {"GFSA05_10": "GFA01"}

    def test_names_drop_the_printer_part(self, profiles):
        assert gen.filament_names(gen.read_presets(profiles)) == {
            "GFA00": "Bambu PLA Basic",
            "GFA01": "Bambu PLA Matte",
            "GFA05": "Bambu PLA Silk",
            "GFU06": "Bambu TPU 75A(2.85mm)",
        }

    def test_one_id_with_two_names_stops_the_run(self):
        with pytest.raises(SystemExit):
            gen.filament_names([("Bambu A @BBL X1C", "GFSA00", "GFA00"), ("Bambu B @BBL A1", "GFSA00_04", "GFA00")])


class TestTheHeaderRef:
    def test_a_studio_copy_inside_another_repo_does_not_take_its_ref(self, profiles, tmp_path):
        outer = tmp_path / "outer"
        studio = outer / "studio"
        shutil.copytree(profiles, studio / "resources" / "profiles")
        git = ["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "outer"], check=True)
        subprocess.run([*git, "tag", "outer-tag"], check=True)

        assert gen.studio_source(studio) == {"version": "02.09.00.89", "ref": "(not a git checkout)"}


class TestColours:
    def test_only_colours_the_hand_kept_list_lacks_come_out(self, profiles):
        colors, skipped = gen.studio_colors(profiles, DEFAULT_COLOR_CATALOG)
        assert colors == [
            ("Bambu Lab", "Arctic Whisper", "#9CDBD9", "PLA Basic", "9cdbd9,ffffff", "gradient"),
            ("Bambu Lab", "Gilded Rose", "#FF9425", "PLA Silk", "ff9425,c16784", "dual-color"),
            ("Bambu Lab", "Mandarin Orange", "#FFA06A", "TPU 75A(2.85mm)", None, None),
        ]
        assert skipped == ["PLA Basic Blue Gray: #5B6579 is 'Blue Grey' already", "PC Transparent: transparent"]

    def test_the_product_line_is_spelled_like_the_preset(self):
        assert gen.product_line("TPU 75A (2.85mm)") == "TPU 75A(2.85mm)"
        assert gen.product_line("PLA  Basic") == "PLA Basic"


class TestTheCommittedTables:
    def test_every_name_the_hand_kept_table_had_is_there(self):
        assert set(HAND_KEPT_IDS) <= set(BUILTIN_FILAMENT_NAMES)
        assert BUILTIN_FILAMENT_NAMES["GFA00"] == "Bambu PLA Basic"
        assert BUILTIN_FILAMENT_NAMES["GFSNL08"] == "SUNLU PETG"

    def test_the_tpu_75a_preset_and_its_colours_agree(self):
        assert BUILTIN_FILAMENT_NAMES["GFU06"] == "Bambu TPU 75A(2.85mm)"
        materials = {c[3] for c in STUDIO_COLOR_CATALOG if c[3].startswith("TPU 75A")}
        assert materials == {"TPU 75A(2.85mm)"}

    @pytest.mark.parametrize(
        "path",
        [
            "backend/app/utils/filament_id_tables.py",
            "backend/app/utils/filament_names.py",
            "backend/app/core/catalog_studio_colors.py",
            "frontend/src/utils/filamentIdTables.ts",
        ],
    )
    def test_the_header_names_the_studio_profile_version(self, path):
        head = (REPO_ROOT / path).read_text(encoding="utf-8")[:400]
        assert "scripts/generate_filament_tables.py" in head
        assert re.search(r"profile version \d{2}\.\d{2}\.\d{2}\.\d{2}", head), head

    def test_no_studio_colour_repeats_a_hand_kept_one(self):
        hand = {color_key(m, mat, n) for m, n, _h, mat in DEFAULT_COLOR_CATALOG}
        hexes = {color_key(m, mat, h) for m, _n, h, mat in DEFAULT_COLOR_CATALOG}
        for manufacturer, name, hex_color, material, extra, _effect in STUDIO_COLOR_CATALOG:
            assert color_key(manufacturer, material, name) not in hand, name
            if not extra:
                assert color_key(manufacturer, material, hex_color) not in hexes, name

    def test_studio_colours_are_valid_rows(self):
        for _m, name, hex_color, _mat, extra, effect in STUDIO_COLOR_CATALOG:
            assert re.fullmatch(r"#[0-9A-F]{6}", hex_color), name
            assert normalize_extra_colors(extra) == extra, name
            assert normalize_effect_type(effect) == effect, name
            assert (extra is None) == (effect is None), name
