"""Regenerate the filament tables from a Bambu Studio checkout (#3850).

Usage:
    python scripts/generate_filament_tables.py /path/to/BambuStudio [ORCA_IDS_JSON]

Bambu Studio ships Bambu's filament presets in resources/profiles: BBL.json
lists them, and each file in BBL/filament/ holds one. A preset that can be
picked ("instantiation": "true") carries its setting_id; its filament_id, the
id Bambu Studio sends to the printer, comes through the "inherits" chain from
an "@base" preset. Bambu Cloud's public preset list, which this script read
before, no longer returns them.

Six tables come out of it:

  SETTING_ID_FILAMENT_IDS (backend/app/utils/filament_id_tables.py and
  frontend/src/utils/filamentIdTables.ts). For most presets, dropping the "S"
  after "GF" turns the setting_id into the filament_id. The presets where it
  does not (beyond SUNLU, which ``derived_filament_id`` handles by rule) are
  listed by full setting_id -- the suffix can decide it ("GFSA05_10" is Bambu
  PLA Matte, every other "GFSA05_nn" Bambu PLA Silk).

  A bare setting_id is listed only when the rule gives an id no preset has.
  Bambuddy itself builds bare ids from filament ids ("GFA05" -> "GFSA05"), so
  where the rule leads to a real filament ("GFSA05" -> Bambu PLA Silk), it
  wins over Bambu's legacy preset of that bare id ("GFSA05" is also Bambu PLA
  Matte @BBL X1): listing it would turn every such Silk spool into Matte.

  BUILTIN_FILAMENT_NAMES (backend/app/utils/filament_names.py): each
  filament_id's preset name without the printer part ("Bambu PLA Basic @BBL
  X1C" -> "Bambu PLA Basic"). Every preset of one id has the same name; the
  script stops if that changes.

  STUDIO_COLOR_CATALOG (backend/app/core/catalog_studio_colors.py): the Bambu
  Lab colours in BBL/filament/filaments_color_codes.json that the hand-kept
  DEFAULT_COLOR_CATALOG does not have, matched on product line and name. Where
  the hand-kept list has the colour, its name and hex stay: a few of its hexes
  and names differ from Studio's on purpose. Also left out: a colour whose
  hex the hand-kept list already names in that product line ("Blue Gray" is
  its "Blue Grey"), and a fully transparent one (the catalogue keeps RGB only,
  and the RFID path names a roll with alpha 00 "Clear" before it looks). The
  product line is Studio's "fila_type" with the space before a bracket taken
  out, as in the preset names ("TPU 75A (2.85mm)" -> "TPU 75A(2.85mm)").
  Gradient and multi-colour rolls keep their stops.

  ORCA_FILAMENT_IDS (backend/app/utils/filament_id_tables.py) still comes from
  OrcaSlicer's resources/printers/bambu_filament_ids.json, the table Orca uses
  to translate its own filament ids ("OFMUWNkp") to Bambu's at the printer.
  Downloaded unless a local copy is given.

  FILAMENT_DRYING and FULLY_DRYABLE_IN (backend/app/utils/filament_drying.py,
  #3892): each filament_id's AMS drying settings, as Bambu Studio's drying
  window recommends them (DevUtilBackend.cpp, DevDryer.cpp), per AMS type:
  the temperature and hours when the printer is idle and while it prints, the
  softening and heat distortion temperatures, and the AMS types that dry the
  filament completely. The values come from these preset keys, through the
  "inherits" chain:

    filament_dev_ams_drying_temperature, filament_dev_ams_drying_time: eight
      entries, [AMS 2 Pro idle, AMS HT idle, AMS 2 Pro printing, AMS HT
      printing, AMS 3H idle, AMS 3H printing, AMS 3P idle, AMS 3P printing].
    filament_dev_drying_softening_temperature,
    filament_dev_ams_drying_heat_distortion_temperature: four entries, [AMS 2
      Pro, AMS HT, AMS 3H, AMS 3P] (or one for all four, as Studio reads it).
    filament_dev_ams_drying_ams_limitations: the AMS types, "0" to "3" in that
      order, that dry the filament completely. "-1" lists none.

  Which preset answers for a filament_id: the one that defines filament_id
  (its "@base"), read with the presets it inherits from. About 150 of the
  printer presets below it ("Bambu PLA Basic @BBL X2D 0.8 nozzle", the 0.6
  and 0.8 nozzle and P1P ones) set the temperature and time again, with only
  the first four entries: copies from before Bambu added the AMS 3H and 3P,
  which repeat the @base's first four values. They are ignored. Drying does
  not depend on the nozzle, and Studio itself never reads them: it takes the
  first system preset of the filament_id by name, which for every filament is
  one that carries the @base's eight entries. A printer preset whose values
  are not the start of its @base's stops the script, as does an @base with
  fewer than eight entries (the AMS 3H and 3P values would be unknown), a
  value that is not a whole number, and an AMS type the script does not know.
  A filament without a drying temperature and time is left out, as Studio
  leaves it out of its drying window.

  ABRASIVE_FILAMENT_IDS (backend/app/utils/filament_abrasive.py, #3911): the
  filament_ids whose "required_nozzle_HRC", through the "inherits" chain, is
  above a stainless steel nozzle's hardness in resources/info/nozzle_info.json
  (20): Studio warns about printing them with anything softer than hardened
  steel. Every preset of one id has to agree; the script stops if not.

  CLOUD_BASE_PRESETS (backend/app/utils/cloud_base_presets.py, #3982): the
  setting_id and name of every pickable filament, process and printer preset
  in BBL.json. Profiles > Bambu Cloud > New Preset offers them as the preset
  to inherit from, which Bambu Cloud's public list no longer does. A preset
  saved to the cloud names its parent by that setting_id ("base_id") and by
  name ("inherits"), as Bambu Studio saves one.

Run it by hand when Bambu Studio adds filaments or colours, and review the diff.
"""

import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from backend.app.utils.filament_ids import derived_filament_id  # noqa: E402

ORCA_URL = "https://raw.githubusercontent.com/OrcaSlicer/OrcaSlicer/main/resources/printers/bambu_filament_ids.json"
ID_TABLES_OUT = REPO_ROOT / "backend" / "app" / "utils" / "filament_id_tables.py"
FRONTEND_OUT = REPO_ROOT / "frontend" / "src" / "utils" / "filamentIdTables.ts"
NAMES_OUT = REPO_ROOT / "backend" / "app" / "utils" / "filament_names.py"
COLORS_OUT = REPO_ROOT / "backend" / "app" / "core" / "catalog_studio_colors.py"
DRYING_OUT = REPO_ROOT / "backend" / "app" / "utils" / "filament_drying.py"
ABRASIVE_OUT = REPO_ROOT / "backend" / "app" / "utils" / "filament_abrasive.py"
BASE_PRESETS_OUT = REPO_ROOT / "backend" / "app" / "utils" / "cloud_base_presets.py"

# BBL.json's list of each Bambu Cloud preset type ("print" is a process preset).
BASE_PRESET_LISTS = {"filament": "filament_list", "print": "process_list", "printer": "machine_list"}

HEADER = "Generated by scripts/generate_filament_tables.py -- do not edit by hand."

# filaments_color_codes.json's "fila_color_type" for a roll with several stops:
# 渐变色 a gradient, 多拼色 a roll spliced from two or three colours. A single
# colour (单色) has no effect.
GRADIENT = "渐变色"
SPLICED = "多拼色"
SPLICED_EFFECTS = {2: "dual-color", 3: "tri-color"}


def _git(studio: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(studio), *args], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def studio_source(studio: Path) -> dict[str, str]:
    """The profile version (BBL.json) and the checkout's git ref, for the headers.

    The ref is read only when ``studio`` is the top of its own git checkout: a
    copy of Bambu Studio inside another repository would otherwise get that
    repository's ref.
    """
    version = json.loads((studio / "resources" / "profiles" / "BBL.json").read_text(encoding="utf-8"))["version"]
    top = _git(studio, "rev-parse", "--show-toplevel")
    ref = _git(studio, "describe", "--tags", "--always") if top and Path(top).resolve() == studio.resolve() else None
    return {"version": version, "ref": ref or "(not a git checkout)"}


def load_filament_docs(profiles: Path) -> dict[str, dict]:
    """Every filament preset BBL.json lists, by name."""
    bbl = json.loads((profiles / "BBL.json").read_text(encoding="utf-8"))
    return {
        entry["name"]: json.loads((profiles / "BBL" / entry["sub_path"]).read_text(encoding="utf-8"))
        for entry in bbl["filament_list"]
    }


def defining_preset(docs: dict[str, dict], name: str, key: str) -> str | None:
    """The preset in ``name``'s "inherits" chain (``name`` first) that sets ``key``."""
    seen: set[str] = set()
    current: str | None = name
    while current and current not in seen:
        seen.add(current)
        doc = docs.get(current)
        if doc is None:
            sys.exit(f"{name}: inherits {current!r}, which BBL.json does not list")
        if key in doc:
            return current
        current = doc.get("inherits")
    return None


def inherited(docs: dict[str, dict], name: str, key: str):
    """``key`` of preset ``name``, through its "inherits" chain."""
    source = defining_preset(docs, name, key)
    return docs[source][key] if source else None


def read_presets(profiles: Path, docs: dict[str, dict] | None = None) -> list[tuple[str, str, str]]:
    """(name, setting_id, filament_id) of every preset BBL.json lists as pickable (``docs``: already loaded)."""
    if docs is None:
        docs = load_filament_docs(profiles)
    presets = []
    for name, doc in docs.items():
        if doc.get("instantiation") != "true":
            continue
        setting_id = doc.get("setting_id")
        filament_id = inherited(docs, name, "filament_id")
        if not setting_id or not filament_id:
            sys.exit(f"{name}: no setting_id or filament_id")
        presets.append((name, setting_id, filament_id))
    if not presets:
        sys.exit(f"no filament presets in {profiles / 'BBL.json'}")
    return presets


def setting_id_exceptions(presets: list[tuple[str, str, str]]) -> dict[str, str]:
    """setting_id -> filament_id where ``derived_filament_id`` gives another id."""
    real_ids = {filament_id for _, _, filament_id in presets}
    table: dict[str, str] = {}
    for name, setting_id, filament_id in presets:
        derived = derived_filament_id(setting_id.split("_")[0])
        if derived == filament_id or ("_" not in setting_id and derived in real_ids):
            continue
        if table.get(setting_id, filament_id) != filament_id:
            sys.exit(f"{name}: setting_id {setting_id} has two filament ids")
        table[setting_id] = filament_id
    return dict(sorted(table.items()))


def filament_names(presets: list[tuple[str, str, str]]) -> dict[str, str]:
    """filament_id -> preset name without the printer part."""
    names: dict[str, str] = {}
    for name, _, filament_id in presets:
        base = name.split("@")[0].strip()
        if names.get(filament_id, base) != base:
            sys.exit(f"{filament_id} has two names: {names[filament_id]!r} and {base!r}")
        names[filament_id] = base
    return dict(sorted(names.items()))


# Bambu Studio's AMS types for drying (DevAmsType in DevUtilBackend.cpp), by
# the module_type Bambuddy knows each one by: AMS 2 Pro, AMS HT, AMS 3H (H3C),
# AMS 3P (P3C).
DRYING_AMS_TYPES = ("n3f", "n3s", "n10a", "n11a")
# Where each type's idle and printing values sit in the eight-entry
# filament_dev_ams_drying_temperature / _time arrays.
DRYING_IDLE_PRINT_INDEX = {"n3f": (0, 2), "n3s": (1, 3), "n10a": (4, 5), "n11a": (6, 7)}
# filament_dev_ams_drying_ams_limitations' entries; "-1" names no type.
DRYING_LIMITATION_TYPES = {"0": "n3f", "1": "n3s", "2": "n10a", "3": "n11a"}
DRYING_NO_TYPE = "-1"
DRYING_TEMP_KEY = "filament_dev_ams_drying_temperature"
DRYING_TIME_KEY = "filament_dev_ams_drying_time"
DRYING_SOFTENING_KEY = "filament_dev_drying_softening_temperature"
DRYING_HDT_KEY = "filament_dev_ams_drying_heat_distortion_temperature"
DRYING_LIMITATIONS_KEY = "filament_dev_ams_drying_ams_limitations"
DRYING_KEYS = (DRYING_TEMP_KEY, DRYING_TIME_KEY, DRYING_SOFTENING_KEY, DRYING_HDT_KEY, DRYING_LIMITATIONS_KEY)
# The keys printer presets repeat with fewer entries (see the docstring).
DRYING_PREFIX_KEYS = (DRYING_TEMP_KEY, DRYING_TIME_KEY)

# What the generated module says about FULLY_DRYABLE_IN, and why it is a warning only.
DRYING_LIMITATIONS_NOTE = """FULLY_DRYABLE_IN is Studio's filament_dev_ams_drying_ams_limitations: the AMS
types that dry the filament completely. Studio reads it as such (DevDryer.cpp
sets ``fully_dryable`` from it), and only warns when the AMS is not one of them:
"This filament may not be completely dried." It still recommends the type's
temperature and lets the cycle start. The data agrees: every filament that
the AMS HT dries above 65 °C (ABS, ASA, PC, PA, PVA, TPU, PET-CF) leaves out
the AMS 2 Pro, whose value for it is that unit's 65 °C ceiling; PA, PVA and
their supports also leave out the AMS 3P, which gets 75 °C or less for them;
PPA and PPS list none ("-1"). A filament that is not fully dryable in an AMS
is therefore still dried there, at its own temperature, which also keeps a
spool next to it from heating it above that temperature."""


def _whole(value: object, filament_id: str, key: str) -> int:
    """A profile number ("45", "45.0", "8.0") as an int; the script stops on a fraction."""
    try:
        number = float(str(value))
    except ValueError:
        sys.exit(f"{filament_id}: {key} has {value!r}, not a number")
    if not number.is_integer():
        sys.exit(f"{filament_id}: {key} has {value!r}, not a whole number")
    return int(number)


def _per_type(values: list, filament_id: str, key: str) -> list[int]:
    """A softening / heat distortion array as four values, one per type (Studio's FillPerTypeMap)."""
    if len(values) == 1:
        values = values * len(DRYING_AMS_TYPES)
    if len(values) != len(DRYING_AMS_TYPES):
        sys.exit(f"{filament_id}: {key} has {len(values)} entries, expected 1 or {len(DRYING_AMS_TYPES)}")
    return [_whole(value, filament_id, key) for value in values]


def drying_entry(filament_id: str, values: dict) -> tuple[dict[str, tuple[int, ...]], tuple[str, ...]] | None:
    """One filament's drying values per AMS type and the types that dry it fully; None without any.

    ``values`` maps each of DRYING_KEYS to what the filament's @base chain sets.
    """
    temps, times = values[DRYING_TEMP_KEY], values[DRYING_TIME_KEY]
    # Studio's HasUsableAmsDryingValues: no drying window without both, or with a 0.
    if not temps or not times or float(temps[0]) <= 0 or float(times[0]) <= 0:
        return None
    for key, array in ((DRYING_TEMP_KEY, temps), (DRYING_TIME_KEY, times)):
        if len(array) != 2 * len(DRYING_AMS_TYPES):
            sys.exit(f"{filament_id}: {key} has {len(array)} entries, expected {2 * len(DRYING_AMS_TYPES)}")
    for key in (DRYING_SOFTENING_KEY, DRYING_HDT_KEY):
        if not values[key]:
            sys.exit(f"{filament_id}: no {key}, which the temperature while printing needs")
    softening = _per_type(values[DRYING_SOFTENING_KEY], filament_id, DRYING_SOFTENING_KEY)
    distortion = _per_type(values[DRYING_HDT_KEY], filament_id, DRYING_HDT_KEY)
    per_type: dict[str, tuple[int, ...]] = {}
    for position, ams_type in enumerate(DRYING_AMS_TYPES):
        idle, printing = DRYING_IDLE_PRINT_INDEX[ams_type]
        per_type[ams_type] = (
            _whole(temps[idle], filament_id, DRYING_TEMP_KEY),
            _whole(times[idle], filament_id, DRYING_TIME_KEY),
            _whole(temps[printing], filament_id, DRYING_TEMP_KEY),
            _whole(times[printing], filament_id, DRYING_TIME_KEY),
            softening[position],
            distortion[position],
        )
    fully: set[str] = set()
    for raw in values[DRYING_LIMITATIONS_KEY] or []:
        if raw == DRYING_NO_TYPE:
            continue
        if raw not in DRYING_LIMITATION_TYPES:
            sys.exit(f"{filament_id}: {DRYING_LIMITATIONS_KEY} names AMS type {raw!r}, which the script does not know")
        fully.add(DRYING_LIMITATION_TYPES[raw])
    return per_type, tuple(t for t in DRYING_AMS_TYPES if t in fully)


def drying_table(
    docs: dict[str, dict], presets: list[tuple[str, str, str]]
) -> tuple[dict[str, tuple[dict[str, tuple[int, ...]], tuple[str, ...]]], list[str]]:
    """filament_id -> (values per AMS type, fully dryable AMS types), and the ids left out and why.

    Each id is read from the preset that defines its filament_id; the rule and
    why are in the docstring at the top.
    """
    names_by_id: dict[str, list[str]] = {}
    for name, _, filament_id in presets:
        names_by_id.setdefault(filament_id, []).append(name)
    table: dict[str, tuple[dict[str, tuple[int, ...]], tuple[str, ...]]] = {}
    skipped: list[str] = []
    for filament_id, names in sorted(names_by_id.items()):
        bases = {defining_preset(docs, name, "filament_id") for name in names}
        if len(bases) != 1:
            sys.exit(f"{filament_id} is defined by several presets: {sorted(b or '' for b in bases)}")
        base = bases.pop()
        assert base is not None  # read_presets stopped on a preset without one
        values = {key: inherited(docs, base, key) for key in DRYING_KEYS}
        for name in sorted(names):
            for key in DRYING_KEYS:
                own = inherited(docs, name, key)
                if own == values[key]:
                    continue
                # A shorter copy of the @base's values is the stale override the
                # docstring describes; anything else is a real per-printer value
                # this table has no place for.
                if key in DRYING_PREFIX_KEYS and own and values[key] and values[key][: len(own)] == own:
                    continue
                sys.exit(f"{name}: {key} is {own}, which {base} ({filament_id}) does not start with: {values[key]}")
        entry = drying_entry(filament_id, values)
        if entry is None:
            skipped.append(f"{filament_id} ({base}): no drying temperature and time")
            continue
        table[filament_id] = entry
    return table, skipped


HRC_KEY = "required_nozzle_HRC"


def stainless_steel_hrc(studio: Path) -> int:
    """A stainless steel nozzle's hardness, as Studio compares a filament's required_nozzle_HRC to it."""
    info = json.loads((studio / "resources" / "info" / "nozzle_info.json").read_text(encoding="utf-8"))
    return int(info["nozzle_hrc"]["stainless_steel"])


def abrasive_ids(docs: dict[str, dict], presets: list[tuple[str, str, str]], above: int) -> list[str]:
    """The filament_ids whose required nozzle hardness is above ``above``, sorted."""
    hardness: dict[str, int] = {}
    for name, _, filament_id in presets:
        value = inherited(docs, name, HRC_KEY)
        first = value[0] if isinstance(value, list) and value else value
        hrc = _whole(first, filament_id, HRC_KEY) if first not in (None, "") else 0
        if hardness.setdefault(filament_id, hrc) != hrc:
            sys.exit(f"{name}: {HRC_KEY} {hrc}, another preset of {filament_id} has {hardness[filament_id]}")
    return sorted(filament_id for filament_id, hrc in hardness.items() if hrc > above)


def base_presets(profiles: Path) -> dict[str, list[tuple[str, str]]]:
    """(setting_id, name) of every pickable preset BBL.json lists, per cloud preset type, by name."""
    bbl = json.loads((profiles / "BBL.json").read_text(encoding="utf-8"))
    seen: dict[str, str] = {}
    table: dict[str, list[tuple[str, str]]] = {}
    for preset_type, key in BASE_PRESET_LISTS.items():
        presets = []
        for entry in bbl[key]:
            doc = json.loads((profiles / "BBL" / entry["sub_path"]).read_text(encoding="utf-8"))
            if doc.get("instantiation") != "true":
                continue
            setting_id = doc.get("setting_id")
            if not setting_id:
                sys.exit(f"{entry['name']}: no setting_id")
            if setting_id in seen:
                sys.exit(f"{entry['name']}: setting_id {setting_id} is also {seen[setting_id]}")
            seen[setting_id] = entry["name"]
            presets.append((setting_id, entry["name"]))
        if not presets:
            sys.exit(f"no {preset_type} presets in {profiles / 'BBL.json'}")
        table[preset_type] = sorted(presets, key=lambda preset: preset[1])
    return table


def product_line(fila_type: str) -> str:
    """Studio's product line in the spelling of the preset names (no space before a bracket)."""
    return re.sub(r"\s+\(", "(", " ".join(fila_type.split()))


def studio_colors(
    profiles: Path, hand_kept: list[tuple[str, str, str, str]]
) -> tuple[list[tuple[str, str, str, str, str | None, str | None]], list[str]]:
    """The Bambu Lab colours Studio has and ``hand_kept`` lacks, and what was left out and why.

    Each colour is (manufacturer, color_name, hex_color, material, extra_colors,
    effect_type), the shape of a catalogue row.
    """
    from backend.app.core.catalog_defaults import color_key

    data = json.loads((profiles / "BBL" / "filament" / "filaments_color_codes.json").read_text(encoding="utf-8"))
    entries = sorted(data["data"], key=lambda e: (e["fila_id"], e["fila_color_code"]))
    have_names = {color_key(man, mat, name) for man, name, _hex, mat in hand_kept}
    have_hexes = {color_key(man, mat, hex_color.upper()): name for man, name, hex_color, mat in hand_kept}
    colors: list[tuple[str, str, str, str, str | None, str | None]] = []
    seen: set[tuple[str, str, str]] = set()
    skipped: list[str] = []
    for entry in entries:
        name = " ".join(entry["fila_color_name"]["en"].split())
        material = product_line(entry["fila_type"])
        stops = [stop.lstrip("#").upper() for stop in entry["fila_color"]]
        key = color_key("Bambu Lab", material, name)
        hex_color = f"#{stops[0][:6]}"
        if key in have_names or key in seen:
            continue
        if any(stop[6:8] == "00" for stop in stops):
            skipped.append(f"{material} {name}: transparent")
            continue
        named = have_hexes.get(color_key("Bambu Lab", material, hex_color))
        if len(stops) == 1 and named:
            skipped.append(f"{material} {name}: {hex_color} is {named!r} already")
            continue
        extra_colors = effect = None
        if len(stops) > 1:
            extra_colors = ",".join(stop[:6].lower() for stop in stops)
            if entry["fila_color_type"] == GRADIENT:
                effect = "gradient"
            elif entry["fila_color_type"] == SPLICED:
                effect = SPLICED_EFFECTS.get(len(stops), "multicolor")
        seen.add(key)
        colors.append(("Bambu Lab", name, hex_color, material, extra_colors, effect))
    return colors, skipped


def _load_orca(arg: str | None) -> dict:
    if arg:
        return json.loads(Path(arg).read_text(encoding="utf-8"))
    request = urllib.request.Request(ORCA_URL, headers={"User-Agent": "bambuddy-filament-tables"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _py_str(value: str | None) -> str:
    return "None" if value is None else json.dumps(value, ensure_ascii=False)


def main() -> None:
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    studio = Path(sys.argv[1]).resolve()
    profiles = studio / "resources" / "profiles"
    source = studio_source(studio)
    origin = f"Bambu Studio {source['ref']}, profile version {source['version']}"

    docs = load_filament_docs(profiles)
    presets = read_presets(profiles, docs)
    setting_ids = setting_id_exceptions(presets)
    names = filament_names(presets)
    drying, drying_skipped = drying_table(docs, presets)
    stainless_hrc = stainless_steel_hrc(studio)
    abrasive = abrasive_ids(docs, presets, stainless_hrc)
    bases = base_presets(profiles)

    orca = _load_orca(sys.argv[2] if len(sys.argv) == 3 else None)
    orca_ids = {
        orca_id: entry["bambu_id"]
        for orca_id, entry in (orca.get("filaments") or {}).items()
        if isinstance(entry, dict) and entry.get("bambu_id")
    }
    if not orca_ids:
        sys.exit("Orca's table has no filaments")

    # The hand-kept list is read here, after the tables above, so a broken
    # generated colour module stops the run only when colours are written.
    from backend.app.core.catalog_defaults import DEFAULT_COLOR_CATALOG

    colors, skipped = studio_colors(profiles, DEFAULT_COLOR_CATALOG)

    lines = [f'"""{HEADER}', "", f"{origin}: {len(presets)} filament presets.", '"""', ""]
    lines.append("# Bambu setting_id -> filament_id, where the naming rule gives another id.")
    lines.append("SETTING_ID_FILAMENT_IDS: dict[str, str] = {")
    lines += [f'    "{k}": "{v}",' for k, v in setting_ids.items()]
    lines.append("}")
    lines.append("")
    commit = orca.get("bambustudio_commit", "unknown")
    lines.append(f"# OrcaSlicer filament_id -> Bambu filament_id (Orca's table, Bambu Studio {commit}).")
    lines.append("ORCA_FILAMENT_IDS: dict[str, str] = {")
    lines += [f'    "{k}": "{v}",' for k, v in sorted(orca_ids.items())]
    lines.append("}")
    ID_TABLES_OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ts = [
        f"// {HEADER}",
        f"// {origin}.",
        "// Bambu setting_id -> filament_id, where the naming rule gives another id.",
        "",
    ]
    ts.append("export const SETTING_ID_FILAMENT_IDS: Readonly<Record<string, string>> = {")
    ts += [f"  {k}: '{v}'," for k, v in setting_ids.items()]
    ts.append("};")
    FRONTEND_OUT.write_text("\n".join(ts) + "\n", encoding="utf-8")

    lines = [f'"""{HEADER}', "", f"{origin}.", '"""', ""]
    lines.append("# Bambu filament_id -> preset name without the printer part.")
    lines.append("BUILTIN_FILAMENT_NAMES: dict[str, str] = {")
    lines += [f"    {_py_str(k)}: {_py_str(v)}," for k, v in names.items()]
    lines.append("}")
    NAMES_OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    lines = [
        f'"""{HEADER}',
        "",
        f"{origin}.",
        "",
        "Bambu Lab colours that DEFAULT_COLOR_CATALOG in catalog_defaults.py does not have.",
        '"""',
        "",
    ]
    lines.append("# (manufacturer, color_name, hex_color, material, extra_colors, effect_type)")
    lines.append("STUDIO_COLOR_CATALOG: list[tuple[str, str, str, str, str | None, str | None]] = [")
    lines += [f"    ({', '.join(_py_str(v) for v in color)})," for color in colors]
    lines.append("]")
    COLORS_OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    lines = [f'"""{HEADER}', "", f"{origin}: {len(drying)} filaments.", ""]
    lines += [
        "Bambu Studio's AMS drying settings per filament_id, as its drying window",
        "recommends them (#3892). The AMS types are Bambuddy's module_type names:",
        "n3f AMS 2 Pro, n3s AMS HT, n10a AMS 3H (H3C), n11a AMS 3P (P3C). Studio",
        "dries at the idle temperature, or while printing at the lowest of the",
        "printing, softening and heat distortion temperatures (DevDryer.cpp).",
        "",
        *DRYING_LIMITATIONS_NOTE.splitlines(),
        "",
        "Read from the preset that defines each filament_id; scripts/generate_filament_tables.py",
        "says why the printer presets that repeat the values are not read.",
        '"""',
        "",
    ]
    lines.append(
        "# (idle temp °C, idle hours, temp °C while printing, hours while printing, softening temp °C, "
        "heat distortion temp °C)"
    )
    lines.append("FILAMENT_DRYING: dict[str, dict[str, tuple[int, int, int, int, int, int]]] = {")
    for filament_id, (per_type, _) in drying.items():
        lines.append(f"    {_py_str(filament_id)}: {{")
        lines += [f"        {_py_str(t)}: ({', '.join(str(v) for v in per_type[t])})," for t in DRYING_AMS_TYPES]
        lines.append("    },")
    lines.append("}")
    lines.append("")
    lines.append("# filament_id -> the AMS types that dry it completely (see the docstring).")
    lines.append("FULLY_DRYABLE_IN: dict[str, tuple[str, ...]] = {")
    for filament_id, (_, fully) in drying.items():
        inner = ", ".join(_py_str(t) for t in fully) + ("," if len(fully) == 1 else "")
        lines.append(f"    {_py_str(filament_id)}: ({inner}),")
    lines.append("}")
    DRYING_OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    lines = [f'"""{HEADER}', "", f"{origin}: {len(abrasive)} filaments.", ""]
    lines += [
        "The filament_ids Bambu Studio wants a hardened nozzle for: their",
        f"required_nozzle_HRC is above a stainless steel nozzle's {stainless_hrc} (#3911).",
        '"""',
        "",
        "ABRASIVE_FILAMENT_IDS: frozenset[str] = frozenset(",
        "    {",
    ]
    lines += [f"        {_py_str(filament_id)}," for filament_id in abrasive]
    lines += ["    }", ")"]
    ABRASIVE_OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    counts = ", ".join(f"{len(v)} {k}" for k, v in bases.items())
    lines = [f'"""{HEADER}', "", f"{origin}: {counts}.", ""]
    lines += [
        "The presets a custom Bambu Cloud preset can inherit from, per cloud",
        "preset type: (setting_id, name), by name (#3982).",
        '"""',
        "",
        "CLOUD_BASE_PRESETS: dict[str, tuple[tuple[str, str], ...]] = {",
    ]
    for preset_type, entries in bases.items():
        lines.append(f"    {_py_str(preset_type)}: (")
        lines += [f"        ({_py_str(setting_id)}, {_py_str(name)})," for setting_id, name in entries]
        lines.append("    ),")
    lines.append("}")
    BASE_PRESETS_OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(origin)
    print(f"{len(presets)} presets: {len(setting_ids)} setting_id exceptions, {len(names)} filament names")
    print(f"{len(drying)} filaments with drying settings")
    print(f"{len(abrasive)} abrasive filaments (required_nozzle_HRC above {stainless_hrc})")
    print(f"base presets: {counts}")
    for line in drying_skipped:
        print(f"  left out: {line}")
    print(f"{len(orca_ids)} Orca ids (Bambu Studio {commit})")
    print(f"{len(colors)} colours not in DEFAULT_COLOR_CATALOG; left out:")
    for line in skipped:
        print(f"  {line}")


if __name__ == "__main__":
    main()
