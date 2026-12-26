"""Repeat a plate of a 3MF: N copies of everything on it, in one file.

Printing a plate ten times over on one bed means, in a desktop slicer, opening
the project, cloning every object and arranging. The Slice dialog does it with
a copies count instead (#3865): this module builds the repeated file, and the
slicer's own auto-arrange, forced on for such a slice, lays the copies out.

A copy is one more ``<build><item>`` pointing at the same ``<object>``, the way
the slicers store an instance. Nothing is re-meshed or duplicated: the mesh,
its painting (the triangles' ``paint_color``), its modifier and negative parts
(components of the object) and the per-object settings in
``Metadata/model_settings.config`` (keyed by object id) all belong to the
object, so every copy carries them. Ten copies of a 50 MB plate cost a few
hundred bytes.

The copies get the transform of the item they repeat, so they sit on top of
each other until the slicer arranges them. The file is only ever sent to the
slicer, never stored or opened by hand.

The XML is edited as text, on purpose: these files carry namespaces and
attributes an XML round-trip would rewrite, and the slicers are picky about
them.
"""

from __future__ import annotations

import io
import re
import uuid
import zipfile

MODEL_PATH = "3D/3dmodel.model"
MODEL_SETTINGS_PATH = "Metadata/model_settings.config"

MAX_PLATE_COPIES = 100
# Build items on the repeated plate, whatever the copies count: every one is a
# full object for the slicer to arrange and slice.
MAX_PLATE_ITEMS = 400

_PLATE = re.compile(r"<plate>.*?</plate>", re.S)
_PLATE_INSTANCE = re.compile(
    r"<model_instance>\s*"
    r'<metadata key="object_id" value="(\d+)"/>\s*'
    r'<metadata key="instance_id" value="(\d+)"/>'
)
_ITEM = re.compile(r"<item\b[^>]*/>")


class PlateCopiesError(ValueError):
    """The plate cannot be repeated. The message is user-facing (a 400 detail)."""


def _plate_id(plate_xml: str) -> str | None:
    m = re.search(r'<metadata key="plater_id" value="(\d+)"', plate_xml)
    return m.group(1) if m else None


def repeat_plate(data: bytes, plate: int, copies: int) -> bytes:
    """``data`` with ``copies`` of everything on ``plate`` instead of one.

    Other plates are left as they are. A 3MF without plates (a plain export,
    or one made by Combine to 3MF) is one plate holding every build item.

    Blocking: call it through ``asyncio.to_thread`` from request handlers.

    Raises:
        PlateCopiesError: not a 3MF, no such plate, an empty plate, or more
            copies or build items than a plate takes.
    """
    if not 1 <= copies <= MAX_PLATE_COPIES:
        raise PlateCopiesError(f"Copies must be between 1 and {MAX_PLATE_COPIES}")
    if copies == 1:
        return data
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PlateCopiesError("Copies need a 3MF file") from exc
    with zf:
        names = zf.namelist()
        if MODEL_PATH not in names:
            raise PlateCopiesError(f"Copies need a 3MF file: {MODEL_PATH} is missing")
        model = zf.read(MODEL_PATH).decode("utf-8")
        settings = zf.read(MODEL_SETTINGS_PATH).decode("utf-8") if MODEL_SETTINGS_PATH in names else None

        # The build section closes the file; searched from the end because a
        # 3MF with inline meshes has all of them before it.
        start = model.rfind("<build")
        end = model.rfind("</build>")
        if start < 0 or end < start:
            raise PlateCopiesError("Nothing to copy: the 3MF has no objects on a plate")
        items: dict[str, list[str]] = {}
        for tag in _ITEM.findall(model, start, end):
            oid = re.search(r'\bobjectid="(\d+)"', tag)
            if oid:
                items.setdefault(oid.group(1), []).append(tag)

        plates = _PLATE.findall(settings) if settings is not None else []
        target: str | None = None
        if plates:
            target = next((p for p in plates if _plate_id(p) == str(plate)), None)
            if target is None:
                found = ", ".join(pid for pid in map(_plate_id, plates) if pid)
                raise PlateCopiesError(f"There is no plate {plate} in this file (plates: {found})")
            # (object id, instance index): the index counts that object's build items.
            on_plate = [(oid, int(inst)) for oid, inst in _PLATE_INSTANCE.findall(target)]
            on_plate = [(oid, inst) for oid, inst in on_plate if inst < len(items.get(oid, []))]
        elif plate != 1:
            raise PlateCopiesError(f"There is no plate {plate} in this file (plates: 1)")
        else:
            on_plate = [(oid, inst) for oid, tags in items.items() for inst in range(len(tags))]
        if not on_plate:
            raise PlateCopiesError(f"Nothing to copy: plate {plate} is empty")
        if len(on_plate) * copies > MAX_PLATE_ITEMS:
            raise PlateCopiesError(
                f"{copies} copies of {len(on_plate)} objects are {len(on_plate) * copies} objects on one plate, "
                f"at most {MAX_PLATE_ITEMS}"
            )

        counts = {oid: len(tags) for oid, tags in items.items()}
        identify_id = max((int(v) for v in re.findall(r'key="identify_id" value="(\d+)"', settings or "")), default=0)
        new_items: list[str] = []
        new_instances: list[str] = []
        for _ in range(copies - 1):
            for oid, inst in on_plate:
                new_items.append(re.sub(r'p:UUID="[^"]*"', lambda _m: f'p:UUID="{uuid.uuid4()}"', items[oid][inst]))
                identify_id += 1
                new_instances.append(
                    "    <model_instance>\n"
                    f'      <metadata key="object_id" value="{oid}"/>\n'
                    f'      <metadata key="instance_id" value="{counts[oid]}"/>\n'
                    f'      <metadata key="identify_id" value="{identify_id}"/>\n'
                    "    </model_instance>\n"
                )
                counts[oid] += 1

        # Appended to the build: an instance index counts an object's items in
        # order, so the existing indexes, on this plate and the others, hold.
        model = model[:end] + " " + "\n  ".join(new_items) + "\n " + model[end:]
        if settings is not None and target is not None:
            close = target.rfind("</plate>")
            settings = settings.replace(target, target[:close] + "".join(new_instances) + "  " + target[close:], 1)

        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zo:
            for info in zf.infolist():
                if info.filename == MODEL_PATH:
                    zo.writestr(info, model.encode("utf-8"))
                elif info.filename == MODEL_SETTINGS_PATH and settings is not None:
                    zo.writestr(info, settings.encode("utf-8"))
                else:
                    zo.writestr(info, zf.read(info.filename))
    return out.getvalue()
