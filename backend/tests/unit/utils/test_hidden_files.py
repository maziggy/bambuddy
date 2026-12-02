"""Tests for the names an external folder scan hides (#3142)."""

from __future__ import annotations

import json
import re
import sys

import pytest

from backend.app.schemas.settings import AppSettings, AppSettingsUpdate
from backend.app.utils.hidden_files import (
    _FOLDED_FROM_NON_ASCII,
    HIDDEN_PRESETS,
    MAX_HIDDEN_PATTERN_LENGTH,
    MAX_HIDDEN_PATTERNS,
    ORDINARY_SAMPLE_NAMES,
    HiddenNames,
    normalize_hidden_patterns,
    normalize_hidden_presets,
    read_hidden_patterns,
    read_hidden_presets,
)


class TestHiddenNames:
    def test_dotfiles_are_hidden_without_any_list(self):
        hidden = HiddenNames()
        assert hidden.matches(".DS_Store")
        assert hidden.matches(".anything")
        assert not hidden.matches("@eaDir")

    def test_preset_names(self):
        hidden = HiddenNames(presets=["synology"])
        assert hidden.matches("@eaDir")
        assert hidden.matches("#recycle")
        assert not hidden.matches("$RECYCLE.BIN")
        assert not hidden.matches("Banana")

    def test_matching_ignores_case(self):
        hidden = HiddenNames(presets=["windows"], patterns=["*.BAK"])
        assert hidden.matches("$Recycle.Bin")
        assert hidden.matches("thumbs.DB")
        assert hidden.matches("model.3mf.bak")

    def test_glob_matches_the_whole_name(self):
        hidden = HiddenNames(patterns=["old_*", "draft"])
        assert hidden.matches("old_versions")
        assert not hidden.matches("bold_part.stl")
        assert not hidden.matches("drafts")
        assert not hidden.matches("my draft")

    def test_glob_special_characters(self):
        hidden = HiddenNames(patterns=["v[0-9]", "a?c", "broken["])
        assert hidden.matches("v1")
        assert hidden.matches("abc")
        assert hidden.matches("broken[")
        assert not hidden.matches("vx")

    def test_matches_any_component(self):
        hidden = HiddenNames(presets=["synology"])
        assert hidden.matches_any(("toys", "@eaDir", "banana.3mf"))
        assert not hidden.matches_any(("toys", "Banana", "banana.3mf"))
        assert not hidden.matches_any(())

    def test_presets_do_not_hide_ordinary_names(self):
        hidden = HiddenNames(presets=HIDDEN_PRESETS)
        for name in ("models", "Recycle", "tmp", "snapshot", "thumbs", "benchy.3mf", "desktop"):
            assert not hidden.matches(name), name

    def test_no_preset_lists_a_dotfile(self):
        # Dotfiles are hidden whatever the presets say.
        for preset in HIDDEN_PRESETS.values():
            for pattern in preset.patterns:
                assert not pattern.startswith("."), (preset.id, pattern)

    def test_unset_settings_enable_every_preset(self):
        hidden = HiddenNames.from_settings(None, None)
        for preset in HIDDEN_PRESETS.values():
            for pattern in preset.patterns:
                assert hidden.matches(pattern.replace("*", "x")), pattern

    def test_empty_array_disables_every_preset(self):
        hidden = HiddenNames.from_settings("[]", None)
        assert not hidden.matches("@eaDir")
        assert not hidden.matches("__MACOSX")
        assert hidden.matches(".zfs")  # still a dotfile


class TestNameLikePatterns:
    """The SQL narrowing must never drop a name the matcher hides."""

    @staticmethod
    def _like(pattern: str, value: str) -> bool:
        # SQL LIKE with escape '\\', on lower-cased text.
        regex = ""
        i = 0
        while i < len(pattern):
            char = pattern[i]
            if char == "\\":
                i += 1
                regex += re.escape(pattern[i])
            elif char == "%":
                regex += ".*"
            elif char == "_":
                regex += "."
            else:
                regex += re.escape(char)
            i += 1
        return re.fullmatch(regex, value, re.DOTALL) is not None

    @staticmethod
    def _ascii_lower(value: str) -> str:
        # SQLite's lower(): ASCII letters only.
        return "".join(char.lower() if char.isascii() else char for char in value)

    @pytest.mark.parametrize("lower", [str.lower, _ascii_lower.__func__], ids=["unicode-lower", "ascii-lower"])
    def test_superset_of_every_hidden_name(self, lower):
        globs = [
            "v[0-9]",
            "a?c",
            "broken[",
            "100%_done",
            "back\\slash",
            "Ünï*",
            "[!x]y",
            "*.BAK",
            "İptal*",
            "\u212aelvin*",
            "keep*",
            "i*.stl",
        ]
        hidden = HiddenNames(presets=HIDDEN_PRESETS, patterns=globs)
        names = [
            ".dot",
            "@eaDir",
            "#RECYCLE",
            "$Recycle.Bin",
            "Thumbs.db",
            "__MACOSX",
            "v7",
            "abc",
            "broken[",
            "100%_done",
            "back\\slash",
            "ÜNÏcode",
            "zy",
            "model.3mf.bak",
            "model.3mf",
            "Folder",
            "v",
            "100x_done",
            "İptal.stl",
            "\u212aelvin.stl",
            "kelvin.stl",
            "\u212aeep.stl",
            "\u0130nfo.stl",
            "desktop.\u0130n\u0130",
            "des\u212atop.ini",
        ]
        patterns = hidden.name_like_patterns()
        for name in names:
            narrowed = any(self._like(p, lower(name)) for p in patterns)
            if hidden.matches(name):
                assert narrowed, name
        # Literals stay literal: ordinary names are not candidates.
        for name in ("model.3mf", "Folder"):
            assert not any(self._like(p, lower(name)) for p in patterns), name
        assert not any(self._like(p, "100x_done") for p in HiddenNames(patterns=["100%_done"]).name_like_patterns())

    def test_escapes_like_wildcards(self):
        assert HiddenNames(patterns=["100%_done"]).name_like_patterns() == [".%", "100\\%\\_done"]
        assert HiddenNames(patterns=["Ünï*", "*.*"]).name_like_patterns() == [".%", "%n%", "%.%"]

    def test_letters_python_folds_from_non_ascii_are_not_literal(self):
        # A non-ASCII letter of the glob is "%", also when Python lowers it to
        # ASCII; "i" and "k" match one character, as İ or the Kelvin sign.
        assert HiddenNames(patterns=["İptal*"]).name_like_patterns() == [".%", "%ptal%"]
        assert HiddenNames(patterns=["\u212aelvin*"]).name_like_patterns() == [".%", "%elv_n%"]
        assert HiddenNames(patterns=["Kiosk*"]).name_like_patterns() == [".%", "__os_%"]

    def test_folded_letters_cover_all_of_unicode(self):
        folded = {
            char
            for code in range(128, sys.maxunicode + 1)
            for char in chr(code).lower()
            if char.isascii() and char.isalpha()
        }
        assert folded == _FOLDED_FROM_NON_ASCII


class TestStoredValues:
    def test_presets_round_trip_and_dedupe(self):
        assert normalize_hidden_presets('["Synology", "macos", "synology"]') == '["synology", "macos"]'
        assert normalize_hidden_presets("[]") == "[]"
        assert normalize_hidden_presets("") == ""

    @pytest.mark.parametrize("value", ['["amiga"]', "synology", '{"a": 1}', "[1]"])
    def test_bad_presets_rejected(self, value):
        with pytest.raises(ValueError):
            normalize_hidden_presets(value)

    def test_patterns_stripped_and_deduped(self):
        assert json.loads(normalize_hidden_patterns('["  *.bak ", "", "   ", "*.bak", "old"]')) == ["*.bak", "old"]
        assert normalize_hidden_patterns("[]") == ""
        assert normalize_hidden_patterns("") == ""

    @pytest.mark.parametrize(
        ("patterns", "message"),
        [
            (["archive/old"], "cannot contain"),
            (["/drafts"], "cannot contain"),
            (["old\x00.stl"], "control characters"),
            (["old\t.stl"], "control characters"),
            (["old\x1f.stl"], "control characters"),
            (["old\x7f.stl"], "control characters"),
            (["*"], "ordinary files"),
            (["x" * (MAX_HIDDEN_PATTERN_LENGTH + 1)], "longer than"),
            ([f"p{i}" for i in range(MAX_HIDDEN_PATTERNS + 1)], "At most"),
        ],
    )
    def test_bad_patterns_rejected(self, patterns, message):
        with pytest.raises(ValueError, match=message):
            normalize_hidden_patterns(json.dumps(patterns))

    # The same table as frontend/src/__tests__/utils/hiddenFiles.test.ts: a
    # pattern is refused when it hides two or more of ORDINARY_SAMPLE_NAMES.
    @pytest.mark.parametrize(
        ("pattern", "refused"),
        [
            ("*", True),
            ("**", True),
            ("?*", True),
            ("*.*", True),
            ("[!.]*", True),
            ("*[a-z]", True),
            ("*L*", True),
            ("*.bak", False),
            ("*.3mf", False),
            ("F*", False),
            ("?", False),
            ("??", False),
            ("a*", False),
            ("*?.3mf", False),
            ("[mp]*", True),
            ("[!mp]*", False),
            ("[z-a]*", False),
            ("[!z-a]*", True),
            ("[", False),
            ("[!]", False),
        ],
    )
    def test_patterns_that_hide_ordinary_files_refused(self, pattern, refused):
        if refused:
            with pytest.raises(ValueError, match="ordinary files such as model.3mf"):
                normalize_hidden_patterns(json.dumps([pattern]))
        else:
            assert json.loads(normalize_hidden_patterns(json.dumps([pattern]))) == [pattern]

    def test_samples_are_ordinary_names(self):
        assert ORDINARY_SAMPLE_NAMES == ("model.3mf", "part.stl", "Folder")
        hidden = HiddenNames(presets=HIDDEN_PRESETS)
        assert not any(hidden.matches(name) for name in ORDINARY_SAMPLE_NAMES)

    def test_limit_counts_distinct_patterns(self):
        patterns = [f"p{i}" for i in range(MAX_HIDDEN_PATTERNS)] * 2
        assert len(json.loads(normalize_hidden_patterns(json.dumps(patterns)))) == MAX_HIDDEN_PATTERNS

    @pytest.mark.parametrize("raw", [None, "", "None", "not json", "{}"])
    def test_unreadable_values_read_as_the_defaults(self, raw):
        assert read_hidden_presets(raw) == list(HIDDEN_PRESETS)
        assert read_hidden_patterns(raw) == []

    def test_stored_values_a_save_would_refuse_are_dropped_on_read(self):
        assert read_hidden_presets('["gone", "macos"]') == ["macos"]
        # Retired presets (#3142 review): TrueNAS and Unraid listed dotfiles only.
        assert read_hidden_presets('["truenas", "unraid"]') == []
        assert read_hidden_presets('["truenas", "synology"]') == ["synology"]
        assert read_hidden_patterns('["a/b", "*.bak", " ", "*"]') == ["*.bak"]
        assert read_hidden_patterns('["old\\u0000.stl", "a\\tb", "*.bak"]') == ["*.bak"]
        # Saved before the sample-name rule: no longer read.
        assert read_hidden_patterns('["*.*", "[!.]*", "F*"]') == ["F*"]

    @pytest.mark.parametrize("presets", ["", "None", "broken", '["gone", "macos"]'])
    @pytest.mark.parametrize("patterns", ["", "None", "broken", '["a/b", "*.bak"]'])
    def test_what_is_read_back_can_be_saved_again(self, presets, patterns):
        # The settings page sends every field on each save.
        read = AppSettings(library_hidden_presets=presets, library_hidden_patterns=patterns)
        saved = AppSettingsUpdate(
            library_hidden_presets=read.library_hidden_presets, library_hidden_patterns=read.library_hidden_patterns
        )
        assert saved.library_hidden_presets == read.library_hidden_presets
        assert saved.library_hidden_patterns == read.library_hidden_patterns
