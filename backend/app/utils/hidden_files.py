"""Which names an external folder scan treats as hidden.

A NAS share linked as an external folder carries the NAS's own housekeeping
next to the user's files: Synology's ``@eaDir`` and ``#recycle``, QNAP's
``@Recycle``, Windows' ``$RECYCLE.BIN`` and so on. Unless the folder shows
hidden files, the scanner skips dotfiles and these names alike.

Two app settings hold the list, each a JSON array in a string:

* ``library_hidden_presets``: ids of the enabled platform presets below.
  Empty means all of them, so a preset added later is on by default.
* ``library_hidden_patterns``: the user's own globs. Empty means none.

A pattern is a case-insensitive ``fnmatch`` against a single file or directory
name at any depth. The list applies to every external folder, so a pattern
cannot name a path.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

HIDDEN_PRESETS_KEY = "library_hidden_presets"
HIDDEN_PATTERNS_KEY = "library_hidden_patterns"

MAX_HIDDEN_PATTERNS = 100
MAX_HIDDEN_PATTERN_LENGTH = 255

# Only wildcards with at least one ``*`` (``*``, ``?*``, ``**``): matches every
# name, so one typo would hide every file of every external folder.
_MATCH_ALL = re.compile(r"[*?]*\*[*?]*")


@dataclass(frozen=True)
class HiddenPreset:
    id: str
    label: str
    patterns: tuple[str, ...]


# Names each platform creates on its own inside a share. Only names that are
# unambiguously system-owned: the presets are on by default and must not hide a
# user's own folder.
HIDDEN_PRESETS: dict[str, HiddenPreset] = {
    preset.id: preset
    for preset in (
        HiddenPreset(
            id="synology",
            label="Synology DSM",
            # @eaDir: per-directory metadata (thumbnails, SMB extended
            # attributes); #recycle: share recycle bin; #snapshot: Btrfs
            # snapshot browsing folder; @tmp: temporary files.
            patterns=("@eaDir", "#recycle", "#snapshot", "@tmp"),
        ),
        HiddenPreset(
            id="qnap",
            label="QNAP QTS",
            # @Recycle / @Recently-Snapshot: network recycle bin and snapshot
            # folder; .@__thumb / @__thumb: thumbnail caches.
            patterns=("@Recycle", "@Recently-Snapshot", ".@__thumb", "@__thumb"),
        ),
        HiddenPreset(
            id="truenas",
            label="TrueNAS",
            # .zfs: ZFS snapshot directory (when made visible); .recycle:
            # Samba vfs_recycle bin.
            patterns=(".zfs", ".recycle"),
        ),
        HiddenPreset(
            id="unraid",
            label="Unraid",
            # Recycle Bin plugin folder.
            patterns=(".Recycle.Bin",),
        ),
        HiddenPreset(
            id="windows",
            label="Windows",
            patterns=("$RECYCLE.BIN", "System Volume Information", "Thumbs.db", "desktop.ini"),
        ),
        HiddenPreset(
            id="macos",
            label="macOS",
            # ._*: AppleDouble resource forks written to non-HFS volumes;
            # __MACOSX: the same, left behind by extracted Finder zips.
            patterns=(
                ".DS_Store",
                "._*",
                ".Spotlight-V100",
                ".Trashes",
                ".fseventsd",
                ".TemporaryItems",
                "__MACOSX",
            ),
        ),
    )
}


def _load_string_list(raw: str, field: str) -> list[str]:
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise ValueError(f"{field} must be valid JSON or empty") from None
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError(f"{field} must be a JSON array of strings")
    return parsed


def _pattern_error(pattern: str) -> str | None:
    if len(pattern) > MAX_HIDDEN_PATTERN_LENGTH:
        return f"Hidden file pattern longer than {MAX_HIDDEN_PATTERN_LENGTH} characters: {pattern[:40]!r}…"
    if "/" in pattern:
        return f"A hidden file pattern matches a name, not a path, so it cannot contain '/': {pattern!r}"
    if _MATCH_ALL.fullmatch(pattern):
        return f"A hidden file pattern cannot match every name: {pattern!r}"
    return None


def normalize_hidden_presets(raw: str) -> str:
    """Validate the stored form of the presets setting for a save.

    Raises ``ValueError`` for anything but a JSON array of known preset ids.
    Empty stays empty (all presets).
    """
    if not raw.strip():
        return ""
    ids = [item.strip().lower() for item in _load_string_list(raw, HIDDEN_PRESETS_KEY)]
    for preset_id in ids:
        if preset_id not in HIDDEN_PRESETS:
            raise ValueError(f"Unknown hidden file preset: {preset_id!r}")
    return json.dumps(list(dict.fromkeys(ids)))


def normalize_hidden_patterns(raw: str) -> str:
    """Validate the stored form of the patterns setting for a save.

    Strips, drops blanks and dedupes. Raises ``ValueError`` for a pattern that
    is too long, contains ``/`` or matches every name, and for too many
    patterns.
    """
    if not raw.strip():
        return ""
    stripped = (item.strip() for item in _load_string_list(raw, HIDDEN_PATTERNS_KEY))
    patterns = list(dict.fromkeys(item for item in stripped if item))
    for pattern in patterns:
        error = _pattern_error(pattern)
        if error:
            raise ValueError(error)
    if len(patterns) > MAX_HIDDEN_PATTERNS:
        raise ValueError(f"At most {MAX_HIDDEN_PATTERNS} hidden file patterns are allowed")
    return json.dumps(patterns) if patterns else ""


def read_hidden_presets(raw: str | None) -> list[str]:
    """Enabled preset ids of a stored value. Ids no longer known are dropped;
    an unreadable value counts as unset, which means all presets."""
    try:
        ids = _load_string_list(raw or "", HIDDEN_PRESETS_KEY)
    except ValueError:
        return list(HIDDEN_PRESETS)
    return [preset_id for preset_id in HIDDEN_PRESETS if preset_id in ids]


def read_hidden_patterns(raw: str | None) -> list[str]:
    """Custom patterns of a stored value, without the ones a save would refuse."""
    try:
        patterns = _load_string_list(raw or "", HIDDEN_PATTERNS_KEY)
    except ValueError:
        return []
    return [p for p in patterns if p.strip() and _pattern_error(p) is None][:MAX_HIDDEN_PATTERNS]


class HiddenNames:
    """Decides whether a name is hidden: dotfiles, presets, custom patterns."""

    def __init__(self, presets: Iterable[str] = (), patterns: Iterable[str] = ()):
        globs = [pattern for preset_id in presets for pattern in HIDDEN_PRESETS[preset_id].patterns]
        globs.extend(patterns)
        self._regex = re.compile("|".join(fnmatch.translate(glob.lower()) for glob in globs)) if globs else None

    @classmethod
    def from_settings(cls, presets_raw: str | None, patterns_raw: str | None) -> HiddenNames:
        return cls(read_hidden_presets(presets_raw), read_hidden_patterns(patterns_raw))

    def matches(self, name: str) -> bool:
        if name.startswith("."):
            return True
        return self._regex is not None and self._regex.match(name.lower()) is not None

    def matches_any(self, names: Iterable[str]) -> bool:
        """True when one of a path's components is hidden."""
        return any(self.matches(name) for name in names)
