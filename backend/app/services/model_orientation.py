"""Per-slice orientation edits for STL and 3MF model instances.

The requested angles are applied to an in-memory copy only. A 3MF build item
has its own affine transform even when several items share a mesh object, so
this is where edits belong: changing mesh vertices would rotate every copy.
Geometry is read with the existing streaming parser. lxml edits only direct
children of ``<build>``; meshes, extension XML and package metadata stay intact.
"""

from __future__ import annotations

import math
import posixpath
import re
import struct
import zipfile
import zlib
from collections.abc import Callable
from io import BytesIO
from xml.parsers import expat

import lxml.etree as etree
import numpy as np
from lxml.etree import XMLSyntaxError

from backend.app.schemas.slicer import ObjectRotation
from backend.app.services.plate_thumbnail import _Object3MF, _parse_model_file
from backend.app.utils.threemf_tools import repair_model_settings_xml

_MODEL_PATH = "3D/3dmodel.model"
_MODEL_SETTINGS_PATH = "Metadata/model_settings.config"
_NON_PRINTED_PART_TYPES = {"modifier_part", "negative_part", "support_enforcer", "support_blocker"}
_UNREADABLE_ZIP = (
    zipfile.BadZipFile,
    OSError,
    UnicodeDecodeError,
    zlib.error,
    NotImplementedError,
    RuntimeError,
    XMLSyntaxError,
)
_MAX_COMPONENT_DEPTH = 64
# Shared component DAGs can expand into exponentially many placements. Keep
# total work bounded across every edit in a request, not only recursion depth.
_MAX_PLACEMENTS = 20_000
_MAX_EXPANDED_VERTICES = 5_000_000
# Exact bounds need every actual vertex, not just its local box's corners.
# Stream them so an unchanged neighbour cannot cause one world-sized allocation.
_BOUNDS_CHUNK_VERTICES = 65_536
_UNIT_SCALES_MM = {
    "micron": 0.001,
    "millimeter": 1.0,
    "centimeter": 10.0,
    "inch": 25.4,
    "foot": 304.8,
    "meter": 1000.0,
}
_MODEL_UNIT_RE = re.compile(
    rb"<(?:(?:[A-Za-z_][A-Za-z0-9_.-]*):)?model\b[^>]*\bunit\s*=\s*(?P<quote>[\"'])(?P<unit>[a-zA-Z]+)(?P=quote)"
)


class ObjectRotationError(ValueError):
    """An orientation edit cannot be applied to the supplied model."""


class _BuildSpanFound(Exception):
    def __init__(self, start: int, end: int):
        self.start = start
        self.end = end


def _xml_tag_end(source: bytes, start: int) -> int:
    quote: int | None = None
    for index in range(start, len(source)):
        byte = source[index]
        if quote is not None:
            if byte == quote:
                quote = None
        elif byte in (ord('"'), ord("'")):
            quote = byte
        elif byte == ord(">"):
            return index + 1
    raise ObjectRotationError("The 3MF build element has no closing delimiter")


def _build_source_span(source: bytes) -> tuple[int, int, str]:
    """Locate only a real direct build child, never tag-like comment text.

    Expat's byte indexes refer to the original document encoding, allowing the
    rest of the XML (including a trailing ``</build>`` comment) to stay exact.
    DTDs are outside the 3MF model contract and are not expanded here.
    """
    if source.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        raise ObjectRotationError("UTF-16 and UTF-32 model XML are not supported; use UTF-8")
    parser = expat.ParserCreate()
    depth = 0
    opening_start: int | None = None
    encoding = "UTF-8"

    def xml_declaration(_version: str, declared_encoding: str | None, _standalone: int) -> None:
        nonlocal encoding
        encoding = declared_encoding or "UTF-8"
        if encoding.lower().replace("_", "-").startswith(("utf-16", "utf-32")):
            raise ObjectRotationError("UTF-16 and UTF-32 model XML are not supported; use UTF-8")

    def start_element(_name: str, _attributes: dict[str, str]) -> None:
        nonlocal depth, opening_start
        if depth == 1 and _name.rsplit(":", 1)[-1] == "build":
            opening_start = parser.CurrentByteIndex
        depth += 1

    def end_element(_name: str) -> None:
        nonlocal depth
        end_depth = depth
        depth -= 1
        if opening_start is None or end_depth != 2 or _name.rsplit(":", 1)[-1] != "build":
            return
        close_start = parser.CurrentByteIndex
        start_end = _xml_tag_end(source, opening_start)
        if close_start == opening_start:
            raise _BuildSpanFound(opening_start, start_end)
        raise _BuildSpanFound(opening_start, _xml_tag_end(source, close_start))

    def reject_doctype(*_args: object) -> None:
        raise ObjectRotationError("A 3MF model document cannot contain a DTD")

    parser.XmlDeclHandler = xml_declaration
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.StartDoctypeDeclHandler = reject_doctype
    try:
        parser.Parse(source, True)
    except _BuildSpanFound as found:
        return found.start, found.end, encoding
    except expat.ExpatError as exc:
        raise ObjectRotationError("The 3MF build element could not be located") from exc
    raise ObjectRotationError("The 3MF build element could not be located")


def _format_transform(matrix: np.ndarray) -> str:
    """Column-vector 4x4 matrix to 3MF's row-vector 3x4 representation."""
    values = (
        matrix[0, 0],
        matrix[1, 0],
        matrix[2, 0],
        matrix[0, 1],
        matrix[1, 1],
        matrix[2, 1],
        matrix[0, 2],
        matrix[1, 2],
        matrix[2, 2],
        matrix[0, 3],
        matrix[1, 3],
        matrix[2, 3],
    )
    return " ".join(f"{float(value):.12g}" for value in values)


def _rotation_matrix(x: float, y: float, z: float) -> np.ndarray:
    """Printer-space X, then Y, then Z rotation (Rz @ Ry @ Rx)."""
    ax, ay, az = (math.radians(value) for value in (x, y, z))
    sx, cx = math.sin(ax), math.cos(ax)
    sy, cy = math.sin(ay), math.cos(ay)
    sz, cz = math.sin(az), math.cos(az)
    rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], dtype=float)
    ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], dtype=float)
    rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]], dtype=float)
    return rz @ ry @ rx


def _apply_transform(points: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    return points @ matrix[:3, :3].T + matrix[:3, 3]


def _model_units_per_mm(model_xml: bytes) -> float:
    """Conversion from one model document's coordinates to printer millimetres."""
    unit_match = _MODEL_UNIT_RE.search(model_xml)
    unit = unit_match.group("unit").decode("ascii").lower() if unit_match else "millimeter"
    try:
        return 1.0 / _UNIT_SCALES_MM[unit]
    except KeyError as exc:
        raise ObjectRotationError(f"The 3MF uses unsupported model units: {unit}") from exc


def _local_name(element: etree._Element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


def _model_object_types(archive: zipfile.ZipFile, path: str) -> dict[str, str]:
    """Read 3MF object types without changing the thumbnail parser's semantics.

    Bambu writes a root ``type=model`` assembly whose component meshes may be
    ``type=other``. Keep this small, independent streaming walk rather than
    adding printable-volume policy to the common thumbnail loader.
    """
    object_types: dict[str, str] = {}
    stream = etree.iterparse(
        BytesIO(archive.read(path)),
        events=("end",),
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
    )
    for _event, element in stream:
        if _local_name(element) == "object" and element.get("id") is not None:
            object_types[element.get("id", "")] = element.get("type", "model")
        element.clear()
        while element.getprevious() is not None:
            del element.getparent()[0]
    return object_types


def _model_part_types(archive: zipfile.ZipFile) -> dict[str, dict[str, str]]:
    """Return Bambu root-object ID to component-ID volume-type mappings.

    Part IDs are matched against each root's direct production components at
    traversal time. Missing mappings intentionally fall back to the 3MF object
    type: Bambu treats an unconfigured component as a normal part, and dropping
    it would silently remove printed geometry.
    """
    if _MODEL_SETTINGS_PATH not in archive.namelist():
        return {}
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    # #3898: a file Bambuddy sliced before carries the slicer's unescaped
    # model_settings.config; read it as the slice path repairs it.
    raw = repair_model_settings_xml(archive.read(_MODEL_SETTINGS_PATH))
    root = etree.fromstring(raw, parser=parser)
    part_types: dict[str, dict[str, str]] = {}
    for config_object in (element for element in root if _local_name(element) == "object"):
        object_id = config_object.get("id")
        if not object_id:
            continue
        for part in (child for child in config_object if _local_name(child) == "part"):
            part_id = part.get("id")
            if part_id is None:
                continue
            part_type = part.get("subtype", "normal_part")
            previous = part_types.setdefault(object_id, {}).get(part_id)
            if previous is not None and previous != part_type:
                raise ObjectRotationError(
                    f"Object {object_id}: part {part_id} has conflicting volume types in the 3MF model settings"
                )
            part_types[object_id][part_id] = part_type
    return part_types


def _pivot_matrix(low: np.ndarray, high: np.ndarray, rotation: ObjectRotation) -> np.ndarray:
    """Rotation about the centre of the current bounds, in printer space."""
    centre = (low + high) / 2
    matrix = np.eye(4, dtype=float)
    matrix[:3, :3] = _rotation_matrix(rotation.x, rotation.y, rotation.z)
    matrix[:3, 3] = centre - matrix[:3, :3] @ centre
    return matrix


def _pivot_adjustment(points: np.ndarray, rotation: ObjectRotation) -> tuple[np.ndarray, float]:
    """Return rotation about the current bounds centre and minimum-Z repair."""
    low = points.min(axis=0)
    high = points.max(axis=0)
    matrix = _pivot_matrix(low, high, rotation)
    rotated = _apply_transform(points, matrix)
    rotated[:, 0] += rotation.translate_x_mm
    rotated[:, 1] += rotation.translate_y_mm
    return matrix, float(low[2] - rotated[:, 2].min())


class _ThreeMFRotator:
    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.names = set(archive.namelist())
        if any(name.lower().endswith(".gcode") for name in self.names):
            raise ObjectRotationError(
                "This 3MF already contains G-code; manual placement requires an un-sliced source model"
            )
        self.documents: dict[str, dict[str, _Object3MF]] = {}
        self.object_types: dict[str, dict[str, str]] = {}
        self.units_per_mm: dict[str, float] = {}
        self.part_types = _model_part_types(archive)
        self.main_path = (
            _MODEL_PATH
            if _MODEL_PATH in self.names
            else next((name for name in archive.namelist() if name.endswith("/3dmodel.model")), "")
        )
        if not self.main_path:
            raise ObjectRotationError("The 3MF has no 3D model document")
        try:
            root_objects, self.build = _parse_model_file(self.archive, self.main_path)
        except (KeyError, ValueError, *_UNREADABLE_ZIP) as exc:
            raise ObjectRotationError(f"Could not read 3MF model document {self.main_path}") from exc
        self.documents[self.main_path] = root_objects
        model_xml = self.archive.read(self.main_path)
        self.document_units_per_mm = _model_units_per_mm(model_xml)
        self.units_per_mm[self.main_path] = self.document_units_per_mm
        self.placements_seen = 0
        self.expanded_vertices_seen = 0

    def _objects(self, path: str) -> dict[str, _Object3MF]:
        if path not in self.names:
            raise ObjectRotationError(f"The 3MF component model {path} is missing")
        if path not in self.documents:
            try:
                objects, _build = _parse_model_file(self.archive, path)
            except (KeyError, ValueError, *_UNREADABLE_ZIP) as exc:
                raise ObjectRotationError(f"Could not read 3MF model document {path}") from exc
            self.documents[path] = objects
            self.units_per_mm[path] = _model_units_per_mm(self.archive.read(path))
        return self.documents[path]

    def _object_type(self, path: str, object_id: str) -> str:
        if path not in self.object_types:
            try:
                self.object_types[path] = _model_object_types(self.archive, path)
            except (KeyError, ValueError, *_UNREADABLE_ZIP) as exc:
                raise ObjectRotationError(f"Could not read 3MF object types in {path}") from exc
        # The core 3MF default is ``model`` when the attribute is absent.
        return self.object_types[path].get(object_id, "model")

    def _child_path(self, parent: str, reference: str | None) -> str:
        if not reference:
            return parent
        if reference in self.names:
            return reference
        relative = posixpath.normpath(posixpath.join(posixpath.dirname(parent), reference))
        if relative.startswith("../"):
            raise ObjectRotationError("A 3MF component points outside the package")
        return relative

    def _reference_transform(self, parent: str, reference: str | None, matrix: np.ndarray) -> np.ndarray:
        """Place a referenced document's transform in its parent's units."""
        child = self._child_path(parent, reference)
        if child != parent:
            self._objects(child)
        conversion = self.units_per_mm[parent] / self.units_per_mm[child]
        scaled = np.eye(4)
        scaled[:3, :3] *= conversion
        # The reference transform's translation is already in parent units.
        # Convert child geometry after that parent-space transform, not the
        # parent translation into child-to-parent units a second time.
        return matrix @ scaled

    def _collect_placements(
        self,
        document_path: str,
        object_id: str,
        transform: np.ndarray,
        ancestry: frozenset[tuple[str, str]],
        placements: list[tuple[np.ndarray, np.ndarray]],
        low: np.ndarray,
        high: np.ndarray,
        *,
        part_types: dict[str, str] | None = None,
        part_type: str | None = None,
        count_expanded_vertices: bool = True,
        bounds_only: bool = False,
        bounds_vertex_budget: Callable[[int], None] | None = None,
    ) -> None:
        """Collect printable mesh references and bounds without joining arrays.

        A shared component is revisited for each placement, as the slicer does.
        Bambu root ``part_types`` apply only to that root's direct components;
        nested generic 3MF components retain their own object-type semantics.
        Traversal work is capped. The expanded-vertex budget counts roots that
        are actually edited; an unchanged neighbour contributes only its bounds
        to an overlap check, not to the user's edit-processing budget. Bounds-only
        visits stream exact world-space extrema in fixed-size chunks, so that
        accounting distinction removes no allocation guard.
        """
        key = (document_path, object_id)
        if key in ancestry or len(ancestry) >= _MAX_COMPONENT_DEPTH:
            raise ObjectRotationError("The 3MF contains a circular object component reference")
        self.placements_seen += 1
        if self.placements_seen > _MAX_PLACEMENTS:
            raise ObjectRotationError(f"The rotation exceeds the {_MAX_PLACEMENTS:,}-placement safety limit")
        obj = self._objects(document_path).get(object_id)
        if obj is None:
            raise ObjectRotationError(f"The 3MF has no object {object_id} in {document_path}")
        if part_type in _NON_PRINTED_PART_TYPES or (
            part_type is None and self._object_type(document_path, object_id) != "model"
        ):
            return
        ancestry = ancestry | {key}
        if isinstance(obj.vertices, np.ndarray) and obj.vertices.size:
            if count_expanded_vertices:
                self.expanded_vertices_seen += len(obj.vertices)
            if not bounds_only and self.expanded_vertices_seen > _MAX_EXPANDED_VERTICES:
                raise ObjectRotationError(f"The rotation exceeds the {_MAX_EXPANDED_VERTICES:,}-vertex safety limit")
            vertices = np.asarray(obj.vertices, dtype=float)
            if bounds_only and bounds_vertex_budget is not None:
                bounds_vertex_budget(len(vertices))
            if bounds_only:
                # Affine-transforming the local AABB's corners is only a
                # conservative superset for asymmetric geometry. Exact extrema
                # require the actual vertices; memory, not their precision,
                # is what we bound here.
                for start in range(0, len(vertices), _BOUNDS_CHUNK_VERTICES):
                    world = _apply_transform(vertices[start : start + _BOUNDS_CHUNK_VERTICES], transform)
                    np.minimum(low, world.min(axis=0), out=low)
                    np.maximum(high, world.max(axis=0), out=high)
            else:
                world = _apply_transform(vertices, transform)
                np.minimum(low, world.min(axis=0), out=low)
                np.maximum(high, world.max(axis=0), out=high)
            # Keep the shared mesh by reference; only the small affine matrix
            # belongs to this placement. No recursive vertex concatenation.
            placements.append((obj.vertices, transform.copy()))
        for reference, child_id, child_matrix in obj.components:
            child_path = self._child_path(document_path, reference)
            child_part_type = part_types.get(child_id) if part_types is not None else None
            # Production references may point to a document in different units.
            # Scale both child vertices and its offset into the parent reference
            # space before composing any ancestor/build transforms.
            self._collect_placements(
                child_path,
                child_id,
                transform @ self._reference_transform(document_path, reference, child_matrix),
                ancestry,
                placements,
                low,
                high,
                part_type=child_part_type,
                count_expanded_vertices=count_expanded_vertices,
                bounds_only=bounds_only,
                bounds_vertex_budget=bounds_vertex_budget,
            )

    def _edit_build_xml(self, replacements: dict[int, str]) -> bytes:
        """Change direct build items with lxml, preserving all other XML bytes.

        Streaming avoids materialising a large mesh as a second XML tree. Only
        the small build element is retained long enough to update its items.
        """
        source = self.archive.read(self.main_path)
        build_start, build_end, encoding = _build_source_span(source)
        build = None
        try:
            stream = etree.iterparse(
                BytesIO(source),
                events=("end",),
                resolve_entities=False,
                no_network=True,
                load_dtd=False,
            )
            for _event, element in stream:
                if isinstance(element.tag, str) and etree.QName(element).localname == "build":
                    parent = element.getparent()
                    if parent is not None and etree.QName(parent).localname == "model":
                        build = element
                        break
                if any(etree.QName(parent).localname == "build" for parent in element.iterancestors()):
                    continue  # retain the entire build subtree, including extensions
                element.clear()
                while element.getprevious() is not None:
                    del element.getparent()[0]
        except (ValueError, *_UNREADABLE_ZIP) as exc:
            raise ObjectRotationError("The 3MF build list could not be parsed") from exc
        if build is None:
            raise ObjectRotationError("The 3MF has no build list")
        items = [child for child in build if isinstance(child.tag, str) and etree.QName(child).localname == "item"]
        if len(items) != len(self.build):
            raise ObjectRotationError("The 3MF build list could not be mapped to its XML items")
        for index, item in enumerate(items):
            expected_reference, expected_object_id, _transform = self.build[index]
            item_reference = next(
                (value for name, value in item.attrib.items() if etree.QName(name).localname == "path"),
                None,
            )
            actual_reference = item_reference.lstrip("/") if item_reference else None
            if item.get("objectid") != expected_object_id or actual_reference != expected_reference:
                raise ObjectRotationError("The 3MF build items do not match the instances being edited")
            if index in replacements:
                item.set("transform", replacements[index])

        try:
            edited_build = etree.tostring(build, encoding=encoding, xml_declaration=False, with_tail=False)
        except LookupError as exc:
            raise ObjectRotationError(f"The 3MF uses an unsupported XML encoding: {encoding}") from exc
        return source[:build_start] + edited_build + source[build_end:]

    def apply(self, edits: list[ObjectRotation]) -> bytes:
        replacements: dict[int, str] = {}
        for edit in edits:
            index = edit.instance_index
            if index >= len(self.build):
                raise ObjectRotationError(
                    f"Object instance {index} does not exist; the 3MF has {len(self.build)} build items"
                )
            reference, object_id, original = self.build[index]
            document_path = self._child_path(self.main_path, reference)
            expanded_original = self._reference_transform(self.main_path, reference, original)
            placements: list[tuple[np.ndarray, np.ndarray]] = []
            low = np.full(3, np.inf)
            high = np.full(3, -np.inf)
            self._collect_placements(
                document_path,
                object_id,
                expanded_original,
                frozenset(),
                placements,
                low,
                high,
                part_types=self.part_types.get(object_id),
            )
            if not placements:
                raise ObjectRotationError(f"Object {object_id} contains no vertices to rotate")
            adjustment = _pivot_matrix(low, high, edit)
            composite = adjustment @ original
            rotated_min_z = min(
                float(_apply_transform(vertices, adjustment @ matrix)[:, 2].min()) for vertices, matrix in placements
            )
            composite[2, 3] += float(low[2] - rotated_min_z)
            composite[0, 3] += edit.translate_x_mm * self.document_units_per_mm
            composite[1, 3] += edit.translate_y_mm * self.document_units_per_mm
            replacements[index] = _format_transform(composite)

        edited_xml = self._edit_build_xml(replacements)
        out = BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
            for info in self.archive.infolist():
                data = edited_xml if info.filename == self.main_path else self.archive.read(info)
                target.writestr(info, data)
        return out.getvalue()


def _rotate_binary_stl(model_bytes: bytes, rotation: ObjectRotation) -> bytes | None:
    """Rotate binary facets directly, retaining headers and attribute bytes."""
    if len(model_bytes) < 84:
        return None
    count = struct.unpack_from("<I", model_bytes, 80)[0]
    if len(model_bytes) != 84 + count * 50:
        return None
    if count == 0:
        raise ObjectRotationError("The STL contains no facets to rotate")
    facet_dtype = np.dtype([("normal", "<f4", (3,)), ("vertices", "<f4", (3, 3)), ("attributes", "<u2")])
    source_facets = np.frombuffer(model_bytes, dtype=facet_dtype, count=count, offset=84)
    flat = np.asarray(source_facets["vertices"], dtype=float).reshape(-1, 3)
    adjustment, min_z_delta = _pivot_adjustment(flat, rotation)
    rotated = _apply_transform(flat, adjustment) + np.array(
        [rotation.translate_x_mm, rotation.translate_y_mm, min_z_delta]
    )
    rotated_normals = np.asarray(source_facets["normal"], dtype=float) @ adjustment[:3, :3].T
    output = bytearray(model_bytes)
    output_facets = np.frombuffer(output, dtype=facet_dtype, count=count, offset=84)
    output_facets["normal"] = rotated_normals
    output_facets["vertices"] = rotated.reshape(count, 3, 3)
    # All non-float bytes, including each facet's attribute word, stay intact.
    return bytes(output)


def _rotate_stl(model_bytes: bytes, edits: list[ObjectRotation]) -> bytes:
    by_index = {edit.instance_index: edit for edit in edits}
    if set(by_index) != {0}:
        raise ObjectRotationError("STL has exactly one object instance, at index 0")
    binary = _rotate_binary_stl(model_bytes, by_index[0])
    if binary is not None:
        return binary

    import trimesh
    from trimesh.exchange.stl import export_stl_ascii

    try:
        mesh = trimesh.load(BytesIO(model_bytes), file_type="stl", force="mesh", process=False)
    except Exception as exc:
        raise ObjectRotationError(f"Could not read STL geometry: {exc}") from exc
    if not isinstance(mesh, trimesh.Trimesh):
        raise ObjectRotationError("The STL contains no triangle mesh to rotate")
    vertices = np.asarray(mesh.vertices, dtype=float)
    if vertices.ndim != 2 or vertices.shape[0] == 0:
        raise ObjectRotationError("The STL contains no vertices to rotate")
    adjustment, min_z_delta = _pivot_adjustment(vertices, by_index[0])
    mesh.vertices = _apply_transform(vertices, adjustment) + np.array(
        [by_index[0].translate_x_mm, by_index[0].translate_y_mm, min_z_delta]
    )
    return export_stl_ascii(mesh).encode("ascii")


def apply_object_rotations(
    model_bytes: bytes,
    model_filename: str,
    edits: list[ObjectRotation],
) -> bytes:
    """Return *model_bytes* with the requested per-instance rotations applied.

    Returns the original object when there is nothing to change, including an
    entry whose three angles are all zero. Raises ``ObjectRotationError`` for a
    bad instance or geometry instead of silently slicing the wrong orientation.
    """
    active = [
        edit
        for edit in edits
        if edit.x != 0 or edit.y != 0 or edit.z != 0 or edit.translate_x_mm != 0 or edit.translate_y_mm != 0
    ]
    if not active:
        return model_bytes
    if model_filename.lower().endswith(".stl"):
        return _rotate_stl(model_bytes, active)
    if not model_filename.lower().endswith(".3mf"):
        raise ObjectRotationError("Per-object rotation supports STL and 3MF models")
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as archive:
            return _ThreeMFRotator(archive).apply(active)
    except ObjectRotationError:
        raise
    except (ValueError, *_UNREADABLE_ZIP) as exc:
        raise ObjectRotationError(f"Could not rotate 3MF geometry: {exc}") from exc
