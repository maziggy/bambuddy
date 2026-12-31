"""The translations scripts/generate_hms_catalog.py writes for the page (#4176)."""

import importlib.util
import json
from collections import Counter
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "generate_hms_catalog.py"


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("generate_hms_catalog", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("text", "key", "values"),
    [
        ("The task was canceled.", "The task was canceled.", {}),
        ("AMS A slot 2 is stuck.", "AMS {unit} slot {n1} is stuck.", {"unit": "A", "n1": "2"}),
        ("AMS-HT B is hot.", "AMS-HT {unit} is hot.", {"unit": "B"}),
        ("Slot 3 to 1, not 3.", "Slot {n1} to {n2}, not {n1}.", {"n1": "3", "n2": "1"}),
        ("AMS A feeds AMS B.", "AMS A feeds AMS B.", {}),
        ("Above 60 °C, 45.5 or 120, AMS Assist.", "Above 60 °C, 45.5 or 120, AMS Assist.", {}),
    ],
)
def test_a_sentence_is_split_into_its_key_and_values(script, text, key, values):
    assert script._split(text) == (key, values)


def test_the_wording_used_most_serves_every_unit_and_slot(script):
    texts, missing = script.translate(
        {
            "AMS A slot 1 is stuck.": Counter({"AMS A, Fach 1 klemmt.": 2}),
            "AMS B slot 2 is stuck.": Counter({"AMS B, Fach 2 klemmt.": 1, "AMS B Steckplatz 2 fest.": 2}),
            "AMS C slot 3 is stuck.": Counter(),
            # The slot is missing from the translation, so it can't serve the others.
            "AMS D slot 4 is stuck.": Counter({"AMS D klemmt.": 9}),
            "Unknown to Studio.": Counter(),
        },
        {},
    )
    assert texts == {"AMS {unit} slot {n1} is stuck.": "AMS {unit}, Fach {n1} klemmt."}
    assert missing == ["Unknown to Studio."]


def test_a_translation_that_cannot_be_shared_keeps_its_full_sentence(script):
    """Studio says "AMS 01" for AMS A here, which can't stand for another unit."""
    texts, missing = script.translate({"AMS A is on fire.": Counter({"AMS 01 brennt.": 3})}, {})
    assert texts == {"AMS A is on fire.": "AMS 01 brennt."}
    assert missing == []


def test_an_article_is_not_taken_for_the_unit(script):
    """Portuguese texts for unit A start with the article "A" and number the AMS."""
    texts, _missing = script.translate(
        {
            "The tag on AMS A Slot 1 is damaged.": Counter({"A etiqueta no AMS1 Slot1 está danificada.": 5}),
            "The tag on AMS B Slot 3 is damaged.": Counter({"A etiqueta do Slot3 do AMS B está danificada.": 1}),
        },
        {},
    )
    assert texts == {
        "The tag on AMS {unit} Slot {n1} is damaged.": "A etiqueta do Slot{n1} do AMS {unit} está danificada."
    }


def test_without_a_majority_a_text_of_another_sentence_goes_last(script):
    user, file, file_too = "Vom Benutzer pausiert.", "Pausenbefehl in der Datei.", "Pause aus der Druckdatei."
    texts, _missing = script.translate(
        {
            "Paused by the file.": Counter({file: 3, user: 3, file_too: 1}),
            "Paused by the user.": Counter({user: 6, file: 3}),
            # A majority stays, and so does the only wording there is.
            "Paused by you.": Counter({user: 2, "Von Ihnen pausiert.": 1}),
            "User paused.": Counter({user: 1}),
        },
        {},
    )
    assert texts == {
        "Paused by the file.": file_too,
        "Paused by the user.": user,
        "Paused by you.": user,
        "User paused.": user,
    }


def test_corrections_win_over_studio(script):
    texts, missing = script.translate(
        {
            "Check the right hotend.": Counter({"Prüfen Sie das korrekte Hotend.": 5}),
            "AMS A slot 1 is stuck.": Counter({"Falsch A 1.": 5}),
            "AMS B slot 1 is stuck.": Counter({"Falsch B 1.": 5}),
            "Only by hand.": Counter(),
        },
        {
            "Check the right hotend.": "Prüfen Sie das rechte Hotend.",
            "AMS {unit} slot {n1} is stuck.": "AMS {unit}, Fach {n1} klemmt.",
            "AMS B slot 1 is stuck.": "Nur B.",
            "Only by hand.": "Von Hand.",
        },
    )
    assert texts == {
        "AMS B slot 1 is stuck.": "Nur B.",
        "AMS {unit} slot {n1} is stuck.": "AMS {unit}, Fach {n1} klemmt.",
        "Check the right hotend.": "Prüfen Sie das rechte Hotend.",
        "Only by hand.": "Von Hand.",
    }
    assert missing == []


def _studio(script, tmp_path, monkeypatch, texts: dict[str, dict[str, str]]) -> Path:
    """Studio files with these fault texts, by language and code, the English ones also as the catalog.

    Returns the directory the translations go to.
    """
    catalog = tmp_path / "hms_catalog.json"
    catalog.write_text(
        json.dumps({"hms": texts["en"], "hms_by_model": {}, "error": {}, "error_by_model": {}}), encoding="utf-8"
    )
    hms = tmp_path / "studio" / "resources" / "hms"
    hms.mkdir(parents=True)
    for language, by_code in texts.items():
        entries = [{"ecode": code, "intro": text} for code, text in by_code.items()]
        doc = {"data": {"device_hms": {language: entries}, "device_error": {language: []}}}
        (hms / f"hms_{language}_094.json").write_text(json.dumps(doc), encoding="utf-8")
    out = tmp_path / "translations"
    out.mkdir()
    monkeypatch.setattr(script, "OUTPUT", catalog)
    monkeypatch.setattr(script, "TRANSLATIONS", out)
    monkeypatch.setattr(script, "LANGUAGES", {"de": "de"})
    monkeypatch.setattr("sys.argv", ["generate_hms_catalog.py", str(tmp_path / "studio"), "--translations"])
    return out


def test_a_text_studio_left_in_english_is_not_a_translation(script, tmp_path, monkeypatch):
    english = {"0700200000020001": "AMS A is empty.", "0700200000020003": "Left in English."}
    german = {**english, "0700200000020001": "AMS A ist leer."}
    out = _studio(script, tmp_path, monkeypatch, {"en": english, "de": german})

    script.main()

    assert json.loads((out / "de.json").read_text(encoding="utf-8")) == {"AMS {unit} is empty.": "AMS {unit} ist leer."}


def test_a_language_without_studio_files_stops_the_script(script, tmp_path, monkeypatch):
    out = _studio(script, tmp_path, monkeypatch, {"en": {"0700200000020001": "AMS A is empty."}})

    with pytest.raises(SystemExit, match="no texts in hms_de_"):
        script.main()
    assert list(out.iterdir()) == []


def test_translations_leave_the_english_catalog_alone(script, tmp_path, monkeypatch, capsys):
    """An entry counts only where Studio's own English is the sentence of the committed catalog."""
    catalog = tmp_path / "hms_catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "hms": {"0700200000020001": "AMS A is empty.", "0700200000020002": "Reworded since."},
                "hms_by_model": {},
                "error": {"0300400C": ""},
                "error_by_model": {"094": {"0300400C": "The task was canceled."}},
            }
        ),
        encoding="utf-8",
    )
    before = catalog.read_bytes()
    hms = tmp_path / "studio" / "resources" / "hms"
    hms.mkdir(parents=True)
    for language, texts in {
        "en": ("AMS A is empty.", "A newer wording.", "The task was canceled."),
        "de": ("AMS A ist &quot;leer&quot;.", "Eine neuere Fassung.", "Der Auftrag wurde abgebrochen."),
    }.items():
        entries = [
            {"ecode": code, "intro": text}
            for code, text in zip(("0700200000020001", "0700200000020002", "0300400C"), texts, strict=True)
        ]
        doc = {"data": {"device_hms": {language: entries[:2]}, "device_error": {language: entries[2:]}}}
        (hms / f"hms_{language}_094.json").write_text(json.dumps(doc), encoding="utf-8")
    out = tmp_path / "translations"
    (out / "corrections").mkdir(parents=True)
    (out / "corrections" / "de.json").write_text('{"Gone since.": "Weg."}', encoding="utf-8")
    monkeypatch.setattr(script, "OUTPUT", catalog)
    monkeypatch.setattr(script, "TRANSLATIONS", out)
    monkeypatch.setattr(script, "LANGUAGES", {"de": "de"})
    monkeypatch.setattr("sys.argv", ["generate_hms_catalog.py", str(tmp_path / "studio"), "--translations"])

    script.main()

    assert catalog.read_bytes() == before
    assert json.loads((out / "de.json").read_text(encoding="utf-8")) == {
        "AMS {unit} is empty.": 'AMS {unit} ist "leer".',
        "The task was canceled.": "Der Auftrag wurde abgebrochen.",
    }
    assert "unused correction: Gone since." in capsys.readouterr().out
