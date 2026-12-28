"""Per-slice 3MF input normalisation for the slicer pipeline.

This module currently exposes one helper, :func:`substitute_unused_plate_filaments`,
which rewrites the user's filament list so unused-slot entries don't trip
BambuStudio's loaded-filament temperature validator. The original goal of
this module — a two-pass cross-nozzle-class config-splice (#1493) — was
replaced by a simpler approach: forwarding the sidecar's existing
``--arrange`` flag (see ``slicer_api.SlicerApiService.slice_with_profiles``
and ``_run_slicer_with_fallback`` in ``api/routes/library.py``). BambuStudio
itself reconciles the embedded ``project_settings.config`` against the
target printer when ``--arrange`` is on, so Bambuddy never has to reproduce
that schema logic locally.
"""

from __future__ import annotations

import json
import logging
import re
import zipfile
from io import BytesIO

logger = logging.getLogger(__name__)

_PROJECT_SETTINGS_PATH = "Metadata/project_settings.config"
_MODEL_SETTINGS_PATH = "Metadata/model_settings.config"
_SLICE_INFO_PATH = "Metadata/slice_info.config"


def count_plates_in_3mf(zip_bytes: bytes) -> int:
    """Return the number of plates the source 3MF defines, or ``0`` if the
    file isn't a parseable 3MF / has no plate metadata. Used by the
    cross-class slice-all loop (#1493) to know how many ``--slice N``
    calls to dispatch before merging the per-plate outputs back into one
    multi-plate 3MF.
    """
    try:
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
            if _MODEL_SETTINGS_PATH not in zf.namelist():
                return 0
            xml = zf.read(_MODEL_SETTINGS_PATH).decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, OSError, KeyError):
        return 0
    # Count ``<metadata key="plater_id" value="..."/>`` entries — each
    # ``<plate>`` element carries exactly one. Cheap and tolerant of the
    # full schema (no need to parse the whole XML, which is large and may
    # contain CDATA quirks).
    return len(re.findall(r'<metadata key="plater_id" value="(\d+)"', xml))


def plates_with_objects_in_3mf(zip_bytes: bytes) -> list[int]:
    """The plates of the source 3MF that hold at least one object, in order.

    Bambu Studio writes a ``<model_instance>`` under a ``<plate>`` for every
    object on it, so a plate without one is empty: slicing it alone fails with
    nothing to slice. A file that lists no instance on any plate carries no
    such data, and every plate it declares is returned. ``[]`` when the file
    isn't a parseable 3MF or declares no plate (#2818).
    """
    import defusedxml.ElementTree as ET

    try:
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
            if _MODEL_SETTINGS_PATH not in zf.namelist():
                return []
            root = ET.fromstring(zf.read(_MODEL_SETTINGS_PATH))
    except (zipfile.BadZipFile, OSError, KeyError, ET.ParseError, ValueError):
        return []
    plates: list[tuple[int, bool]] = []
    for plate_elem in root.iter("plate"):
        for meta in plate_elem.findall("metadata"):
            if meta.get("key") == "plater_id":
                try:
                    plates.append((int(meta.get("value", "")), plate_elem.find("model_instance") is not None))
                except ValueError:
                    pass
                break
    if not any(has_objects for _, has_objects in plates):
        return [plate for plate, _ in plates]
    return [plate for plate, has_objects in plates if has_objects]


def plate_names_in_3mf(zip_bytes: bytes) -> dict[int, str]:
    """The names the source 3MF gives its plates, by plate number (#4146).

    Bambu Studio stores a plate's name as ``plater_name`` next to its
    ``plater_id``. A plate without a name, or with a blank one, is left out;
    ``{}`` when the file isn't a parseable 3MF.
    """
    import defusedxml.ElementTree as ET

    try:
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
            if _MODEL_SETTINGS_PATH not in zf.namelist():
                return {}
            root = ET.fromstring(zf.read(_MODEL_SETTINGS_PATH))
    except (zipfile.BadZipFile, OSError, KeyError, ET.ParseError, ValueError):
        return {}
    names: dict[int, str] = {}
    for plate_elem in root.iter("plate"):
        meta = {m.get("key"): m.get("value") or "" for m in plate_elem.findall("metadata")}
        try:
            plate = int(meta.get("plater_id", ""))
        except ValueError:
            continue
        if name := " ".join(meta.get("plater_name", "").split()):
            names[plate] = name
    return names


def extract_source_printer_model(zip_bytes: bytes) -> str | None:
    """Return the canonical short model code (e.g. ``"X1C"``, ``"H2D"``) for
    the 3MF's embedded ``printer_model`` field, or ``None`` if the input
    isn't a 3MF, has no embedded settings, the field is missing, or the
    model isn't recognised. Canonicalisation goes through
    :func:`normalize_printer_model`, which strips the ``"Bambu Lab "``
    vendor prefix and maps long display names to the short codes that
    :func:`is_dual_nozzle_model` matches against (the raw field is
    ``"Bambu Lab H2D"``, not ``"H2D"``).
    """
    from backend.app.utils.printer_models import normalize_printer_model

    try:
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
            if _PROJECT_SETTINGS_PATH not in zf.namelist():
                return None
            cfg = json.loads(zf.read(_PROJECT_SETTINGS_PATH).decode("utf-8"))
    except (zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError, OSError, KeyError):
        return None
    if not isinstance(cfg, dict):
        return None
    raw = cfg.get("printer_model")
    if not raw:
        return None
    canonical = normalize_printer_model(str(raw))
    return canonical or None


_PLATE_BLOCK_RE = re.compile(r"<plate>.*?</plate>", re.DOTALL)
_SLICE_INFO_HEADER_RE = re.compile(r"<header>.*?</header>", re.DOTALL)
_MODEL_SETTINGS_PLATE_RE = re.compile(r"[ \t]*<plate>.*?</plate>", re.DOTALL)
_PLATER_ID_RE = re.compile(r'<metadata key="plater_id" value="(\d+)"\s*/>')
_MODEL_INSTANCE_RE = re.compile(r"[ \t]*<model_instance>.*?</model_instance>\n?", re.DOTALL)
_FILAMENT_SEQUENCE_PATH = "Metadata/filament_sequence.json"
_PLATE_GCODE_RE = re.compile(r"Metadata/plate_(\d+)\.gcode")
_MODEL_SETTINGS_RELS_PATH = "Metadata/_rels/model_settings.config.rels"
_GCODE_RELATIONSHIP_TYPE = "http://schemas.bambulab.com/package/2021/gcode"
_DEFAULT_SLICE_INFO_HEADER = (
    "<header>\n"
    '    <header_item key="X-BBL-Client-Type" value="slicer"/>\n'
    '    <header_item key="X-BBL-Client-Version" value="02.06.00.51"/>\n'
    "  </header>"
)


def _model_settings_plates(xml: str) -> dict[int, str]:
    """``model_settings.config``'s ``<plate>`` blocks by ``plater_id``."""
    plates: dict[int, str] = {}
    for match in _MODEL_SETTINGS_PLATE_RE.finditer(xml):
        plater_id = _PLATER_ID_RE.search(match.group(0))
        if plater_id:
            plates[int(plater_id.group(1))] = match.group(0)
    return plates


def _merged_model_settings(base_xml: str, plate_xmls: dict[int, str]) -> str:
    """*base_xml* with each plate's ``<plate>`` block taken from that plate's own slice (#3898).

    A single-plate slice fills in only its own plate's block (gcode file,
    filament map, thumbnails); the other plates' blocks stay as they were
    before slicing, with no gcode file. Each plate's metadata therefore
    comes from its own output. The objects placed on it (``model_instance``)
    stay the base's: they refer to the base's objects, and a plate's own
    output numbers its objects independently.
    """
    base_plates = _model_settings_plates(base_xml)
    merged = base_xml
    for plate_num, plate_xml in plate_xmls.items():
        own = _model_settings_plates(plate_xml).get(plate_num)
        base_block = base_plates.get(plate_num)
        if own is None or base_block is None:
            continue
        instances = "".join(m.group(0) for m in _MODEL_INSTANCE_RE.finditer(base_block))
        block = _insert_before_close(_MODEL_INSTANCE_RE.sub("", own), instances)
        merged = merged.replace(base_block, block, 1)
    return merged


def _insert_before_close(block: str, inner: str) -> str:
    """*block* with *inner* placed just before its closing ``</plate>`` line."""
    if not inner:
        return block
    close = block.rfind("</plate>")
    line_start = block.rfind("\n", 0, close) + 1
    return block[:line_start] + inner + block[line_start:]


def _merged_filament_sequence(base_json: bytes, plate_jsons: dict[int, bytes]) -> bytes | None:
    """``filament_sequence.json`` with each plate's entry taken from that plate's own slice (#3898).

    None when the base's file does not read as a JSON object, so the caller
    keeps it as it is.
    """
    try:
        merged = json.loads(base_json)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(merged, dict):
        return None
    for plate_num, raw in plate_jsons.items():
        key = f"plate_{plate_num}"
        try:
            own = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(own, dict) and key in own:
            merged[key] = own[key]
    return json.dumps(merged, separators=(",", ":")).encode("utf-8")


def _gcode_relationships(gcode_names: list[str]) -> bytes:
    """``model_settings.config.rels`` listing every plate's G-code, as Bambu Studio writes it."""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    ]
    for index, name in enumerate(gcode_names, start=1):
        lines.append(f' <Relationship Target="/{name}" Id="rel-{index}" Type="{_GCODE_RELATIONSHIP_TYPE}"/>')
    lines.append("</Relationships>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def merge_plate_3mfs(
    plate_outputs: list[tuple[int, bytes]],
    source_3mf_bytes: bytes | None = None,
) -> bytes:
    """Combine N single-plate sliced 3MFs into one multi-plate 3MF.

    Used by the cross-class slice-all loop (#1493) where Bambuddy slices
    each plate independently against the target printer (BS CLI's
    ``--arrange`` is project-wide so a single ``--slice 0`` call would
    consolidate every plate's objects onto one bed — the bug this whole
    path exists to work around). Each input is a single-plate 3MF whose
    ``Metadata/plate_N.gcode`` / ``plate_N.json`` / ``plate_N.png``
    entries already carry the right plate index because the BS CLI
    preserves the requested plate number in the output filenames.

    The merge strategy:
    - The first plate's 3MF is the base — its ``project_settings.config``
      (target printer), ``3D/3dmodel.model``, and Auxiliaries images
      carry forward.
    - Per-plate artifacts from the other inputs (``plate_N.gcode``,
      ``plate_N.gcode.md5``, ``plate_N.json``, ``plate_N.png``,
      ``plate_N_small.png``, ``plate_no_light_N.png``, ``top_N.png``,
      ``pick_N.png``) are overlaid into the base.
    - ``slice_info.config`` is re-assembled from each input's single
      ``<plate>`` block so the resulting file lists all N plates.
    - ``source_3mf_bytes``, when supplied, is used as a fallback source
      of per-plate thumbnails (``plate_N.png`` and ``plate_N_small.png``)
      when the sliced outputs don't carry them — BS CLI with ``--arrange``
      regenerates the plate gcode but rarely writes a fresh per-plate
      preview, so without this fallback the merged 3MF would only have
      a cover image for plate 1 (the base 3MF) and the archive page's
      per-plate previews would be blank.

    Returns the merged 3MF bytes. Single-element input is a passthrough.
    Empty input raises ``ValueError``.
    """
    if not plate_outputs:
        raise ValueError("merge_plate_3mfs: at least one plate output required")
    ordered = sorted(plate_outputs, key=lambda p: p[0])

    if len(ordered) == 1:
        return ordered[0][1]

    from backend.app.utils.threemf_tools import repair_3mf_model_settings

    # Per-plate artifact filenames we lift from each input into the base.
    def _per_plate_entries(n: int) -> set[str]:
        return {
            f"Metadata/plate_{n}.gcode",
            f"Metadata/plate_{n}.gcode.md5",
            f"Metadata/plate_{n}.json",
            f"Metadata/plate_{n}.png",
            f"Metadata/plate_{n}_small.png",
            f"Metadata/plate_no_light_{n}.png",
            f"Metadata/top_{n}.png",
            f"Metadata/pick_{n}.png",
        }

    # Read each plate's output once: its <plate> block of slice_info.config,
    # its own entry of model_settings.config and filament_sequence.json
    # (#3898), and the per-plate artifacts to overlay. The <plate> blocks
    # are taken as text, so the unescaped values the CLI writes elsewhere
    # in model_settings.config don't matter here; the base is repaired
    # below, as it is what the merged file carries. A plate whose output
    # can't be read is skipped -- better to ship a partial multi-plate 3MF
    # than to fail the whole merge.
    slice_info_blocks: list[str] = []
    slice_info_header = _DEFAULT_SLICE_INFO_HEADER
    plate_model_settings: dict[int, str] = {}
    plate_sequences: dict[int, bytes] = {}
    plate_artifacts: dict[int, dict[str, bytes]] = {}
    for index, (plate_num, plate_bytes) in enumerate(ordered):
        try:
            with zipfile.ZipFile(BytesIO(plate_bytes), "r") as zf:
                names = set(zf.namelist())
                slice_info = (
                    zf.read(_SLICE_INFO_PATH).decode("utf-8", errors="replace") if _SLICE_INFO_PATH in names else None
                )
                if _MODEL_SETTINGS_PATH in names:
                    plate_model_settings[plate_num] = zf.read(_MODEL_SETTINGS_PATH).decode("utf-8", errors="replace")
                if _FILAMENT_SEQUENCE_PATH in names:
                    plate_sequences[plate_num] = zf.read(_FILAMENT_SEQUENCE_PATH)
                if index > 0:
                    plate_artifacts[plate_num] = {
                        name: zf.read(name) for name in _per_plate_entries(plate_num) if name in names
                    }
        except (zipfile.BadZipFile, OSError, KeyError) as exc:
            logger.warning("merge_plate_3mfs: couldn't read plate %d (%s); skipping", plate_num, exc)
            continue
        if slice_info is None:
            continue
        match = _PLATE_BLOCK_RE.search(slice_info)
        if match:
            slice_info_blocks.append(match.group(0))
        # The header (slicer version) as the slicer wrote it, from the
        # first plate that has one.
        header = _SLICE_INFO_HEADER_RE.search(slice_info)
        if header and slice_info_header is _DEFAULT_SLICE_INFO_HEADER:
            slice_info_header = header.group(0)

    combined_slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<config>\n"
        f"  {slice_info_header}\n" + "\n".join(f"  {block}" for block in slice_info_blocks) + "\n</config>\n"
    ).encode("utf-8")

    # When the per-plate slices skip writing ``plate_N.png`` (BS CLI with
    # ``--arrange`` does this — the gcode is fresh but the preview slot
    # is empty), fall back to the source 3MF's stored render of the same
    # plate. The visual layout will differ from the arranged H2D version
    # but a recognisable preview is much better than a blank card.
    def _source_thumbnail_fallback(plate_num: int) -> dict[str, bytes]:
        if source_3mf_bytes is None:
            return {}
        wanted = {
            f"Metadata/plate_{plate_num}.png",
            f"Metadata/plate_{plate_num}_small.png",
        }
        found: dict[str, bytes] = {}
        try:
            with zipfile.ZipFile(BytesIO(source_3mf_bytes), "r") as src_zf:
                for name in src_zf.namelist():
                    if name in wanted:
                        found[name] = src_zf.read(name)
        except (zipfile.BadZipFile, OSError) as exc:
            logger.warning("merge_plate_3mfs: source thumbnail fallback failed (%s)", exc)
        return found

    base_num, base_bytes = ordered[0]
    out_buf = BytesIO()
    base_zip_names: set[str] = set()
    with (
        zipfile.ZipFile(BytesIO(repair_3mf_model_settings(base_bytes)), "r") as base_zf,
        zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as out_zf,
    ):
        base_names = set(base_zf.namelist())
        # Every plate's G-code the merged file carries, for the rels the
        # slicer lists them in (#3898).
        gcode_names = sorted(
            {name for name in base_names if _PLATE_GCODE_RE.fullmatch(name)}
            | {name for artifacts in plate_artifacts.values() for name in artifacts if _PLATE_GCODE_RE.fullmatch(name)},
            key=lambda name: int(name.removeprefix("Metadata/plate_").removesuffix(".gcode")),
        )

        # Pass 1: emit base entries, with the files every plate writes its
        # own part of merged. Track which per-plate-N thumbnails the base
        # actually had so the fallback pass below can fill in the ones
        # that are missing.
        for item in base_zf.infolist():
            base_zip_names.add(item.filename)
            payload = base_zf.read(item.filename)
            if item.filename == _SLICE_INFO_PATH:
                payload = combined_slice_info
            elif item.filename == _MODEL_SETTINGS_PATH:
                payload = _merged_model_settings(
                    payload.decode("utf-8", errors="replace"), plate_model_settings
                ).encode("utf-8")
            elif item.filename == _FILAMENT_SEQUENCE_PATH:
                payload = _merged_filament_sequence(payload, plate_sequences) or payload
            elif item.filename == _MODEL_SETTINGS_RELS_PATH and gcode_names:
                payload = _gcode_relationships(gcode_names)
            out_zf.writestr(item, payload)

        # Source-thumbnail fallback for the base plate when the slicer
        # didn't write its own preview.
        for name, payload in _source_thumbnail_fallback(base_num).items():
            if name not in base_zip_names:
                out_zf.writestr(name, payload)
                base_zip_names.add(name)

        # Pass 2: overlay per-plate artifacts from the other plates'
        # 3MFs, falling back to the source for any plate-N thumbnails
        # the slicer didn't write.
        for plate_num, artifacts in plate_artifacts.items():
            for name, payload in artifacts.items():
                out_zf.writestr(name, payload)
            for name, payload in _source_thumbnail_fallback(plate_num).items():
                if name not in artifacts and name not in base_zip_names:
                    out_zf.writestr(name, payload)

    return out_buf.getvalue()


def _with_own_colour(anchor_json: str, own_json: str) -> str:
    """*anchor_json* carrying *own_json*'s ``filament_colour`` (#3355).

    The substitution is there for the slicer's material and printer checks,
    which never read the colour. Copying the anchor's colour too recoloured
    the slot in the sliced file, and the print's AMS mapping then matched it
    to the anchor's spool, so a slot wrongly taken for unused printed in the
    wrong colour. A profile that isn't a JSON object is passed through as is.
    """
    try:
        anchor = json.loads(anchor_json)
        own = json.loads(own_json)
    except json.JSONDecodeError:
        return anchor_json
    if not isinstance(anchor, dict) or not isinstance(own, dict) or "filament_colour" not in own:
        return anchor_json
    return json.dumps({**anchor, "filament_colour": own["filament_colour"]})


_PLATE_MAP_KEYS = re.compile(r'(<metadata\s+key="(filament_map_mode|filament_maps)"\s+value=")[^"]*(")')
_PLATE_MAP_MODE = re.compile(r'<metadata\s+key="filament_map_mode"\s+value="([^"]*)"')


def with_plate_filament_map(source_3mf_bytes: bytes, filament_map: list[int]) -> bytes:
    """*source_3mf_bytes* with every plate's own filament map set to *filament_map*.

    A 3MF saved by Bambu Studio 2.x gives each plate its own
    ``filament_map_mode`` and ``filament_maps`` in ``model_settings.config``.
    The Bambu Studio CLI lets those win over ``--filament-map`` and
    ``--filament-map-mode Manual``, so a map sent only as flags left such a
    project on one nozzle. The plate values are set to ``Manual`` and the map
    here, which Bambu Studio follows on its own.

    OrcaSlicer takes a plate's map from ``slice_info.config`` instead (#3826),
    so its plates' ``filament_maps`` get the map too; that file carries no
    mode. Without this, Orca put every filament of a dual-nozzle slice on the
    left nozzle, and refused a slice with more filaments than the plate's map.
    Plates without those keys, a 3MF without either file and anything that is
    not a readable zip come back unchanged.
    """
    values = {"filament_map_mode": "Manual", "filament_maps": " ".join(str(e) for e in filament_map)}

    def _set_map(text: str) -> str:
        return _PLATE_MAP_KEYS.sub(lambda m: f"{m.group(1)}{values[m.group(2)]}{m.group(3)}", text)

    try:
        with zipfile.ZipFile(BytesIO(source_3mf_bytes), "r") as zf:
            names = set(zf.namelist())
            updated: dict[str, bytes] = {}
            for path in (_MODEL_SETTINGS_PATH, _SLICE_INFO_PATH):
                if path not in names:
                    continue
                text = zf.read(path).decode("utf-8")
                new_text = _set_map(text)
                if new_text != text:
                    updated[path] = new_text.encode("utf-8")
            if not updated:
                return source_3mf_bytes
            out_buf = BytesIO()
            with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as out_zf:
                for item in zf.infolist():
                    out_zf.writestr(item, updated.get(item.filename) or zf.read(item.filename))
    except (zipfile.BadZipFile, OSError, UnicodeDecodeError) as exc:
        logger.warning("Could not write the filament map into the plate settings (%s); sending the 3MF as is", exc)
        return source_3mf_bytes
    return out_buf.getvalue()


def has_manual_plate_filament_map(source_3mf_bytes: bytes) -> bool:
    """True when a plate of the 3MF already carries a map the user set by hand.

    Bambu Studio 2.x stores ``filament_map_mode="Manual"`` with the user's
    ``filament_maps`` per plate. A planned map moves at most one filament, so
    writing it over such a plate (``with_plate_filament_map``) would undo the
    user's choice; the slice keeps theirs instead. Anything unreadable is not
    a manual map.
    """
    try:
        with zipfile.ZipFile(BytesIO(source_3mf_bytes), "r") as zf:
            if _MODEL_SETTINGS_PATH not in zf.namelist():
                return False
            settings = zf.read(_MODEL_SETTINGS_PATH).decode("utf-8")
    except (zipfile.BadZipFile, OSError, UnicodeDecodeError):
        return False
    return any(mode.strip().lower() == "manual" for mode in _PLATE_MAP_MODE.findall(settings))


# What ``plate_filament_map`` returns for a plate the file does not describe.
PLATE_NOT_FOUND: list[int] = []


def plate_filament_map(source_3mf_bytes: bytes, plate_id: int | None) -> list[int] | None:
    """The map a plate was given by hand in Bambu Studio (#3814).

    Reads the ``model_settings.config`` plate whose ``plater_id`` is
    ``plate_id`` (None reads as 1, the only plate of a single-plate project).
    Its ``filament_maps`` when its ``filament_map_mode`` is Manual; None when
    the plate is in another mode; ``PLATE_NOT_FOUND`` (an empty list) when
    the file has no such plate or cannot be read, or the Manual map is not
    one 1 or 2 per filament, so the caller cannot tell.
    """
    from backend.app.utils.threemf_tools import read_model_settings

    try:
        with zipfile.ZipFile(BytesIO(source_3mf_bytes), "r") as zf:
            if _MODEL_SETTINGS_PATH not in zf.namelist():
                return PLATE_NOT_FOUND
            root = read_model_settings(zf)
    except Exception:
        return PLATE_NOT_FOUND
    wanted = str(plate_id or 1)
    for plate in root.iter("plate"):
        values = {m.get("key"): (m.get("value") or "") for m in plate.findall("metadata")}
        if values.get("plater_id", "").strip() != wanted:
            continue
        if values.get("filament_map_mode", "").strip().lower() != "manual":
            return None
        try:
            sides = [int(part) for part in values.get("filament_maps", "").split()]
        except ValueError:
            return PLATE_NOT_FOUND
        return sides if sides and all(side in (1, 2) for side in sides) else PLATE_NOT_FOUND
    return PLATE_NOT_FOUND


def plate_used_slots(
    source_3mf_bytes: bytes, plate_id: int | None, support_slots: set[int] | None = None
) -> set[int] | None:
    """The 1-indexed filament slots ``plate_id`` prints with, or ``None`` when unknown.

    ``support_slots`` are the support / support-interface slots of the process
    settings the slice runs with. A caller that knows them passes them: a slot
    picked in the slice dialog is in no file, and a support slot the dialog
    switched off is still in the file (#3736). ``None`` reads them from the
    3MF's own ``project_settings.config``.

    ``None`` means "treat every slot as used": ``plate_id`` is not a real
    plate (``None``, or ``0`` for slice-all, see below), the source is not a
    readable 3MF, or it carries no plate-extruder metadata. The last case
    usually means a single-filament unsliced project, and reading "no info"
    as "every slot is used" matches the SliceModal's fail-open default.
    Callers that rewrite or move slots must leave the user's picks alone on
    ``None``.
    """
    if plate_id is None or plate_id < 1:
        return None
    # Local import keeps the bytes->ZipFile boundary in this module and
    # avoids dragging zipfile into every caller.
    from backend.app.utils.mixed_filaments import project_mixed_filaments, with_mix_components
    from backend.app.utils.threemf_tools import (
        extract_plate_extruder_set_from_3mf,
        extract_support_filament_slots_from_3mf,
    )

    try:
        with zipfile.ZipFile(BytesIO(source_3mf_bytes), "r") as zf:
            # Geometry-derived slots (per-object metadata + paint_color)
            # plus process-derived support-filament slots. Supports aren't
            # attached to object geometry so the geometry pass alone
            # misses PVA-in-support-slot setups (#1881).
            used = extract_plate_extruder_set_from_3mf(zf, plate_id)
            # A plate printing a mixed filament prints with its components'
            # spools, which no object names (#3919).
            used = with_mix_components(used, project_mixed_filaments(zf))
            if support_slots is None:
                support_slots = extract_support_filament_slots_from_3mf(zf)
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Plate-filament parse failed (%s); leaving filament list unchanged", exc)
        return None
    # No geometry means "every slot is used". The support slots must not turn
    # that into "only the support slot is used", which would rewrite the
    # model's own filament to the support material.
    if not used:
        return None
    return used | support_slots


def substitute_unused_plate_filaments(
    source_3mf_bytes: bytes, plate_id: int | None, items: list[str], support_slots: set[int] | None = None
) -> list[str]:
    """Replace any filament-list entry whose 1-indexed slot isn't used by
    ``plate_id`` with the entry from the plate's lowest *used* slot.

    Why: the slice modal lets the user pick a filament profile per slot,
    but each plate in a multi-plate project only uses a subset of those
    slots. The modal labels the unused rows "not used by this plate" yet
    still submits their dropdown values. BambuStudio then validates every
    loaded filament — for material compatibility (PLA in a used slot +
    ABS defaulted into an unused slot trips "the temperature difference
    of the filaments used is too large", exit 194) and for printer
    compatibility ("filament preset X (slot N) is not compatible with
    printer Y", exit -5) — even though the plate's G-code never touches
    the unused slot. Substituting unused entries with a used slot's
    filament keeps the per-filament array length intact (so the source
    3MF's per-slot references stay valid) while making the loaded set
    both materially homogeneous and printer-correct, so both validators
    pass.

    The anchor is the lowest used slot, NOT slot 1 (#2628). Slot 1 is
    itself unused on plenty of plates, and anchoring there did the two
    things this function exists to prevent: the substitution became a
    no-op for the slot that needed it most, and — with more than one
    unused slot — it propagated slot 1's own preset (in the reported
    case an ``@Bambu Lab H2D`` profile baked into the source 3MF) into
    every other unused slot, blocking an A1 slice on slots the plate
    doesn't even use.

    The substitution is a no-op when:
    - ``plate_id`` is not a real plate — ``None`` (caller couldn't say) or
      ``0`` (the slice-all sentinel, where every slot is used by *some*
      plate so there is nothing unused to substitute). Callers that know
      "absent means plate 1" must resolve that themselves before calling;
      this function will not guess, because guessing wrong rewrites a
      filament the plate actually prints with.
    - the source isn't a valid 3MF / zip,
    - the source doesn't carry plate-extruder metadata (parse returns
      empty set — treat as "every slot is used", same fallback the
      SliceModal uses),
    - ``items`` has fewer than 2 entries (nothing to substitute).

    The ``0`` guard is load-bearing rather than cosmetic. Plate ids are
    1-indexed, so the geometry lookup for plate 0 matches nothing — but
    the support-filament slots unioned in below come from the project
    config and carry no plate scope at all. Without the guard a slice-all
    of a project with a dedicated support slot would see ``used`` as just
    that one slot, anchor on it, and rewrite every colour in the project
    to the support material (#2711).
    """
    if len(items) < 2:
        return items
    used = plate_used_slots(source_3mf_bytes, plate_id, support_slots)
    if used is None:
        return items
    out = list(items)
    # Anchor on the lowest used slot that actually exists in the list. A
    # plate can reference a slot beyond the submitted list (a truncated or
    # mismatched pick set) — those can't be an anchor, and if none of the
    # used slots is in range there is nothing trustworthy to copy from, so
    # leave the user's picks alone rather than inventing a substitution.
    in_range_used = sorted(s for s in used if 1 <= s <= len(out))
    if not in_range_used:
        return items
    anchor_slot = in_range_used[0]
    substituted = []
    for idx in range(len(out)):
        slot = idx + 1
        if slot not in used:
            substituted.append(slot)
            out[idx] = _with_own_colour(out[anchor_slot - 1], items[idx])
    if substituted:
        logger.info(
            "Substituted slot-%s filament for unused slot(s) %s on plate %s "
            "(avoids loaded-filament temp-spread and printer-compatibility validators)",
            anchor_slot,
            substituted,
            plate_id,
        )
    return out
