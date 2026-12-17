"""The frontend's slot types are the backend's, in its order (#4006).

The backend reduces every material to ``_PRINTER_TYPES``; the Add/Configure
slot dialog finds the type in a preset name from its own copy in
``frontend/src/utils/printerFilamentTypes.ts``. The two lists drifting apart is
how a type gets lost between the dialog and the printer. The check lives here
and not in vitest because the frontend test container has no ``backend/``,
while the backend one mounts ``frontend/src``.
"""

import re
from pathlib import Path

from backend.app.utils.filament_types import _PRINTER_TYPES, _TYPE_ALIASES

FRONTEND_TYPES = Path(__file__).resolve().parents[3] / "frontend/src/utils/printerFilamentTypes.ts"


def _ts_block(source: str, start: str, end: str) -> str:
    block = source[source.index(start) + len(start) :]
    return block[: block.index(end)]


def test_slot_types_match_the_backend_in_order():
    source = FRONTEND_TYPES.read_text(encoding="utf-8")
    block = _ts_block(source, "export const PRINTER_FILAMENT_TYPES: readonly string[] = [", "];")
    frontend = re.findall(r"'([^']+)'", block)
    assert len(frontend) > 30
    assert frontend == list(_PRINTER_TYPES)


def test_type_aliases_match_the_backend():
    source = FRONTEND_TYPES.read_text(encoding="utf-8")
    block = _ts_block(source, "const TYPE_ALIASES: Record<string, string> = {", "}")
    frontend = dict(re.findall(r"(\w[\w-]*): '([^']+)'", block))
    assert frontend == dict(_TYPE_ALIASES)
