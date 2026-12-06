"""Real slicer project configs for the "Add filament" padding tests (#3826).

Two captured ``Metadata/project_settings.config`` / ``model_settings.config``
pairs, stored as JSON next to this module:

* ``p3c_single``: a Bambu Lab P3C project with one filament (Bambu PLA Basic).
  Taken from a real Bambu Studio 02.09 project; the object and plate names are
  replaced with neutral ones.
* ``h2d_dual``: a Bambu Lab H2D (dual nozzle) project with two filaments
  (PLA Basic + PETG HF on extruders 1 and 2), as written by the Bambu Studio
  02.09.02.62 CLI for a 20 mm cube.

Each file is ``{"project_settings": {...}, "model_settings": "<xml>"}``.
"""

import copy
import io
import json
import re
import zipfile
from pathlib import Path

_DIR = Path(__file__).parent

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
    ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
    ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
    "</Types>\n"
)
_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
    ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
    "</Relationships>\n"
)
_MODEL_STUB = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<model unit="millimeter" xml:lang="en-US" '
    'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
    ' <metadata name="Application">BambuStudio-02.09.02.62</metadata>\n'
    " <resources/>\n"
    " <build/>\n"
    "</model>\n"
)

_PLATE_RE = re.compile(r"[ \t]*<plate>.*?</plate>\n?", re.DOTALL)


def _load(name: str) -> dict:
    return json.loads((_DIR / f"{name}.json").read_text(encoding="utf-8"))


def load_config(name: str) -> dict:
    """The ``project_settings`` dict of fixture ``name`` (``p3c_single`` or ``h2d_dual``).

    A fresh copy on every call, so tests may mutate it.
    """
    return copy.deepcopy(_load(name)["project_settings"])


def _model_settings(name: str, plates: int) -> str:
    xml = _load(name)["model_settings"]
    match = _PLATE_RE.search(xml)
    if match is None:
        raise ValueError(f"fixture {name!r} has no <plate> block")
    template = match.group(0)
    copies = "".join(
        re.sub(r'(key="plater_id" value=")\d+', rf"\g<1>{index}", template, count=1) for index in range(1, plates + 1)
    )
    return xml[: match.start()] + copies + xml[match.end() :]


def make_3mf(name: str, *, plates: int = 1, extra: dict[str, bytes] | None = None) -> bytes:
    """A minimal 3MF built from fixture ``name``.

    Holds a ``3D/3dmodel.model`` stub, ``Metadata/project_settings.config`` and a
    ``Metadata/model_settings.config`` with ``plates`` plates, each carrying
    ``filament_map_mode`` and ``filament_maps``. ``extra`` adds (or overrides)
    archive entries by path.
    """
    if plates < 1:
        raise ValueError("plates must be >= 1")
    entries: dict[str, bytes] = {
        "[Content_Types].xml": _CONTENT_TYPES.encode(),
        "_rels/.rels": _RELS.encode(),
        "3D/3dmodel.model": _MODEL_STUB.encode(),
        "Metadata/project_settings.config": json.dumps(load_config(name), indent=4).encode(),
        "Metadata/model_settings.config": _model_settings(name, plates).encode(),
    }
    entries.update(extra or {})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in entries.items():
            archive.writestr(path, data)
    return buffer.getvalue()
