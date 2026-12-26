"""Every default maintenance task has a translation key in the frontend (#4052).

The default tasks are stored and recognised by their English name; the UI
translates them through a name-to-key table. A default added here without a row
there would stay English in every language.
"""

import json
import re
from pathlib import Path

from backend.app.api.routes.maintenance import DEFAULT_MAINTENANCE_TYPES, MODEL_MAINTENANCE_TYPES

FRONTEND = Path(__file__).resolve().parents[3] / "frontend" / "src"


def _default_names() -> list[str]:
    names = [t["name"] for t in DEFAULT_MAINTENANCE_TYPES]
    names += [t["name"] for types in MODEL_MAINTENANCE_TYPES.values() for t in types]
    return names


def _frontend_keys() -> dict[str, str]:
    source = (FRONTEND / "utils" / "maintenanceTypeNames.ts").read_text(encoding="utf-8")
    return dict(re.findall(r"^\s*'((?:[^'\\]|\\.)+)': '(\w+)',$", source, re.MULTILINE))


def test_every_default_task_has_a_translation_key():
    keys = _frontend_keys()
    missing = [name for name in _default_names() if name not in keys]
    assert not missing, f"add these to frontend/src/utils/maintenanceTypeNames.ts: {missing}"


def test_every_key_has_an_english_string():
    en = (FRONTEND / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    block = re.search(r"\n    systemTypes: \{\n(.*?)\n    \},", en, re.DOTALL)
    assert block, "maintenance.systemTypes is missing from en.ts"
    strings = dict(re.findall(r"^\s*(\w+): ('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"),$", block.group(1), re.MULTILINE))
    for name, key in _frontend_keys().items():
        assert key in strings, key
        # The English string is the stored name, so nothing changes in English
        assert json.loads('"' + strings[key][1:-1].replace("\\'", "'") + '"') == name
