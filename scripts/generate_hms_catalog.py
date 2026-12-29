"""Regenerate the HMS fault texts from a Bambu Studio checkout.

Usage:
    python scripts/generate_hms_catalog.py /path/to/BambuStudio
    python scripts/generate_hms_catalog.py /path/to/BambuStudio --translations

The first form writes the English catalog, backend/app/data/hms_catalog.json, and
then the translations, frontend/src/data/hms/<language>.json. With --translations
the English catalog stays as it is and only the translations are written; an
installed Bambu Studio folder is enough for that.

Bambu Studio bundles its HMS texts in resources/hms/hms_en_<model>.json, one
file per 3-character serial prefix. Each file has two lists:

  device_hms    faults from the report's `hms[]` array, keyed by the 16-hex code
                the printer shows (attr then code: module, module no., part,
                part no., alert level, error)
  device_error  `print_error` faults, keyed by the 8-hex value

Most texts are the same on every model, but not all: 0300_8001 means "paused by
the user" on some models and "paused by a pause command in the file" on others.
So the output holds one merged table plus, per model, only the entries that
differ from it. A code listed with empty text stays in as "" -- Bambu keeping a
code but publishing nothing for it is what Bambuddy uses to leave it out of the
fault count (#2728), so it must not be dropped or filled in.

backend/app/data/hms_catalog_extra.json holds `print_error` texts Bambu Studio does not
ship (they came from the ha-bambulab table Bambuddy used before). They are
merged in only where Studio has no entry, so Studio always wins.

The translations are for the page only; the API stays English. They are keyed by
the English sentence, not by the code: a code can mean different things per
model, and the sentence is what the backend already resolved for the right one.
Most sentences exist once per AMS unit, slot or nozzle, so those share one entry
with placeholders: "AMS {unit} slot {n1} feeder unit motor is stalled."
frontend/src/utils/hmsTexts.ts fills them in and must split a sentence the same
way as `_split` below.

frontend/src/data/hms/corrections/<language>.json, if there is one, wins over
Studio: it corrects texts Studio has wrong (a "right hotend" that became the
"correct" one) and adds texts it lacks. It uses the same keys, and the script
never writes to it. A key that no longer matches any English sentence is printed
as unused. A sentence without a translation stays out and is shown in English.

Run it by hand when Bambu Studio updates its HMS files, and review the diff:
added codes, changed texts and codes that lost their text are all visible there.
"""

import html
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT = REPO_ROOT / "backend" / "app" / "data" / "hms_catalog.json"
EXTRA = REPO_ROOT / "backend" / "app" / "data" / "hms_catalog_extra.json"

TRANSLATIONS = REPO_ROOT / "frontend" / "src" / "data" / "hms"

# Bambuddy's languages that Bambu Studio has HMS files for, and their name there.
LANGUAGES = {
    "de": "de",
    "es": "es",
    "fr": "fr",
    "it": "it",
    "ja": "ja",
    "ko": "ko",
    "nl": "nl",
    "pl": "pl",
    "pt-BR": "pt-BR",
    "ru": "ru",
    "sv": "sv",
    "tr": "tr",
    "zh-CN": "zh-cn",
    "zh-TW": "zh-tw",
}

SECTIONS = {"hms": ("device_hms", 16), "error": ("device_error", 8)}


def _studio_commit(studio: Path) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(studio), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _load_models(hms_dir: Path) -> tuple[dict[str, dict[str, dict[str, str]]], dict[str, int]]:
    """Return {section: {model: {code: text}}} and each model file's `ver`."""
    per_model: dict[str, dict[str, dict[str, str]]] = {section: {} for section in SECTIONS}
    versions: dict[str, int] = {}
    files = sorted(hms_dir.glob("hms_en_*.json"))
    if not files:
        sys.exit(f"no hms_en_*.json files in {hms_dir}")
    for path in files:
        model = path.stem.removeprefix("hms_en_")
        doc = json.loads(path.read_text(encoding="utf-8"))
        versions[model] = doc.get("ver", 0)
        for section, (source_key, length) in SECTIONS.items():
            entries = doc["data"][source_key]["en"]
            table: dict[str, str] = {}
            for entry in entries:
                code = entry["ecode"].strip().upper()
                if len(code) != length or any(c not in "0123456789ABCDEF" for c in code):
                    sys.exit(f"{path.name}: unexpected {source_key} code {entry['ecode']!r}")
                table[code] = entry.get("intro", "").strip()
            per_model[section][model] = table
    return per_model, versions


def _merge(tables: dict[str, dict[str, str]]) -> tuple[dict[str, str], dict[str, dict[str, str]], int]:
    """Pick one text per code, and keep per model only what differs from it.

    The merged text is the one most models use, ignoring models that list the
    code with no text; a tie goes to the model that sorts first, so the output
    is stable between runs. Returns (merged, overrides, codes with a conflict).
    """
    models = sorted(tables)
    codes = sorted({code for table in tables.values() for code in table})
    merged: dict[str, str] = {}
    overrides: dict[str, dict[str, str]] = {}
    conflicts = 0
    for code in codes:
        texts = [tables[m][code] for m in models if code in tables[m]]
        counts = Counter(t for t in texts if t)
        if counts:
            best = max(counts.values())
            merged[code] = next(t for t in texts if counts.get(t) == best)
        else:
            merged[code] = ""
        if len(counts) > 1:
            conflicts += 1
        for model in models:
            text = tables[model].get(code)
            if text is not None and text != merged[code]:
                overrides.setdefault(model, {})[code] = text
    return merged, overrides, conflicts


def _load_language(hms_dir: Path, language: str) -> dict[tuple[str, str, str], str]:
    """Return {(section, model, code): text} for one of Studio's languages."""
    texts: dict[tuple[str, str, str], str] = {}
    for path in sorted(hms_dir.glob(f"hms_{language}_*.json")):
        model = path.stem.removeprefix(f"hms_{language}_")
        doc = json.loads(path.read_text(encoding="utf-8"))
        for section, (source_key, _length) in SECTIONS.items():
            for entry in doc["data"][source_key].get(language, []):
                # A few texts have HTML entities, such as &quot;.
                text = html.unescape(entry.get("intro", "")).strip()
                if text:
                    texts[(section, model, entry["ecode"].strip().upper())] = text
    return texts


_UNIT = re.compile(r"(AMS(?:-HT)? )([A-H])(?![A-Za-z0-9])")
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)*(?!\.?[0-9]| ?°)")
# "AMS2": the unit as a number, as some Portuguese texts have it. Their "A" is an article.
_NUMBERED_UNIT = re.compile(r"AMS(?:-HT)? ?[0-9]")
# The unit in a translation, which may not have "AMS" before it. Not the F of a
# word such as "Fördereinheit".
_LETTER = r"(?<![A-Za-z0-9À-ɏ]){}(?![A-Za-z0-9À-ɏ])"


def _is_value(number: str) -> bool:
    """A slot, nozzle or tool number: not a decimal, a zero, or a larger number."""
    return re.fullmatch(r"[1-9][0-9]?", number) is not None


def _split(text: str) -> tuple[str, dict[str, str]]:
    """The sentence with its AMS unit and numbers as placeholders, and their values.

    A sentence that names two units keeps both; a number that comes twice gets
    the same placeholder. hmsTexts.ts does the same.
    """
    units = {m[2] for m in _UNIT.finditer(text)}
    values: dict[str, str] = {}
    if len(units) == 1:
        values["unit"] = units.pop()
        text = _UNIT.sub(r"\1{unit}", text)
    names: dict[str, str] = {}

    def number(m: re.Match[str]) -> str:
        if not _is_value(m[0]):
            return m[0]
        name = names.setdefault(m[0], f"n{len(names) + 1}")
        values[name] = m[0]
        return f"{{{name}}}"

    return _NUMBER.sub(number, text), values


def _with_placeholders(translated: str, values: dict[str, str]) -> str | None:
    """A translation with the placeholders of its English sentence, or None if a value is missing or new."""
    if "unit" in values:
        translated, count = re.subn(_LETTER.format(values["unit"]), "{unit}", translated)
        if not count or _NUMBERED_UNIT.search(translated):
            return None
    names = {value: name for name, value in values.items() if name != "unit"}
    if {number for number in _NUMBER.findall(translated) if _is_value(number)} != set(names):
        return None
    return _NUMBER.sub(lambda m: f"{{{names[m[0]]}}}" if _is_value(m[0]) else m[0], translated)


def _most_used(counts: Counter[str]) -> str:
    """The text used most; a tie goes to the one that sorts first, so the output is stable."""
    return min(counts, key=lambda text: (-counts[text], text))


def translate(sentences: dict[str, Counter[str]], corrections: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Return (the translations by key, the sentences without one).

    ``sentences`` holds every English sentence with the translations Studio has
    for it. Studio words the same sentence differently from code to code and from
    one AMS unit to the next; the wording used most is taken for all of them. Where
    none has a majority, one that also stands for another sentence goes last: in
    some models "paused by the user" is left over on the code that now means a pause
    command in the file.
    """
    shared: dict[str, Counter[str]] = {}
    for sentence, counts in sentences.items():
        key, values = _split(sentence)
        for translated, count in counts.items():
            if text := _with_placeholders(translated, values):
                shared.setdefault(key, Counter())[text] += count
    keys_of: dict[str, set[str]] = {}
    for key, wordings in shared.items():
        for text in wordings:
            keys_of.setdefault(text, set()).add(key)

    def wording(key: str) -> str:
        wordings = shared[key]
        text = _most_used(wordings)
        if wordings[text] * 2 > wordings.total():
            return text
        own = Counter({t: count for t, count in wordings.items() if len(keys_of[t]) == 1})
        return _most_used(own) if own else text

    texts: dict[str, str] = {}
    missing: list[str] = []
    for sentence, counts in sentences.items():
        key, _values = _split(sentence)
        if sentence in corrections:
            texts[sentence] = corrections[sentence]
        elif key in corrections:
            texts[key] = corrections[key]
        elif key in shared:
            texts[key] = wording(key)
        elif counts:
            texts[sentence] = _most_used(counts)
        else:
            missing.append(sentence)
    return dict(sorted(texts.items())), missing


def write_translations(hms_dir: Path) -> None:
    """Write frontend/src/data/hms/<language>.json for every language Studio has."""
    catalog = json.loads(OUTPUT.read_text(encoding="utf-8"))
    english = _load_language(hms_dir, "en")
    known = {
        text
        for section in SECTIONS
        for table in (catalog[section], *catalog[f"{section}_by_model"].values())
        for text in table.values()
        if text
    }
    for language, studio_name in LANGUAGES.items():
        translated = _load_language(hms_dir, studio_name)
        if not translated:
            sys.exit(f"no texts in hms_{studio_name}_*.json in {hms_dir}")
        # Studio's files can be newer than the committed catalog, so a translation
        # counts only where Studio's own English text is the very sentence.
        sentences: dict[str, Counter[str]] = {text: Counter() for text in sorted(known)}
        for place, text in english.items():
            if text in sentences and translated.get(place, text) != text:
                sentences[text][translated[place]] += 1
        corrections_file = TRANSLATIONS / "corrections" / f"{language}.json"
        corrections = json.loads(corrections_file.read_text(encoding="utf-8")) if corrections_file.exists() else {}
        texts, missing = translate(sentences, corrections)
        output = TRANSLATIONS / f"{language}.json"
        output.write_text(json.dumps(texts, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        print(
            f"{language}: {len(sentences) - len(missing)} of {len(sentences)} sentences in {len(texts)} entries, "
            f"{output.stat().st_size // 1024} KB"
        )
        for key in sorted(corrections.keys() - texts.keys()):
            print(f"  unused correction: {key}")


def main() -> None:
    args = sys.argv[1:]
    translations_only = args[1:] == ["--translations"]
    if len(args) != 1 and not translations_only:
        sys.exit(__doc__)
    studio = Path(args[0]).resolve()
    hms_dir = studio / "resources" / "hms"
    if not translations_only:
        write_catalog(studio, hms_dir)
    write_translations(hms_dir)


def write_catalog(studio: Path, hms_dir: Path) -> None:
    """Write backend/app/data/hms_catalog.json."""
    per_model, versions = _load_models(hms_dir)

    catalog: dict = {
        "_source": {
            "generator": "scripts/generate_hms_catalog.py",
            "bambu_studio_commit": _studio_commit(studio),
            "model_file_versions": versions,
            "extra": str(EXTRA.relative_to(REPO_ROOT)),
        }
    }
    for section in SECTIONS:
        merged, overrides, conflicts = _merge(per_model[section])
        print(
            f"{section}: {len(merged)} codes, {sum(1 for t in merged.values() if not t)} without text, "
            f"{conflicts} with different texts per model, "
            f"{sum(len(o) for o in overrides.values())} model overrides"
        )
        catalog[section] = merged
        catalog[f"{section}_by_model"] = {model: overrides[model] for model in sorted(overrides)}

    extra = json.loads(EXTRA.read_text(encoding="utf-8"))
    added = 0
    for code, text in extra["error"].items():
        if code not in catalog["error"]:
            catalog["error"][code] = text
            added += 1
    catalog["error"] = dict(sorted(catalog["error"].items()))
    print(f"extra: {added} of {len(extra['error'])} codes added (the rest are now in Bambu Studio)")

    OUTPUT.write_text(json.dumps(catalog, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(REPO_ROOT)} ({OUTPUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
