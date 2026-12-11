"""Per-slice orientation edits for STL and 3MF model instances.

The requested angles are applied to an in-memory copy only. A 3MF build item
has its own affine transform even when several items share a mesh object, so
this is where edits belong: changing mesh vertices would rotate every copy.
Geometry is read with the existing streaming parser and only the selected
``transform`` attribute bytes change; meshes and extension XML stay intact.
"""

from __future__ import annotations

import math
import posixpath
import re
import struct
import zipfile
import zlib
from io import BytesIO

import numpy as np
from lxml.etree import XMLSyntaxError

from backend.app.schemas.slicer import ObjectRotation
from backend.app.services.plate_thumbnail import _Object3MF, _parse_model_file

_MODEL_PATH = "3D/3dmodel.model"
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
_ITEM_TAG_RE = re.compile(
    rb"<(?:(?:[A-Za-z_][A-Za-z0-9_.-]*):)?item\b"
    rb"(?:[^\"'>]|\"[^\"]*\"|'[^']*')*?/?>"
)
_TRANSFORM_ATTR_RE = re.compile(
    rb"\stransform\s*=\s*(?P<quote>[\"'])(?P<value>.*?)(?P=quote)",
    re.DOTALL,
)


class ObjectRotationError(ValueError):
    """An orientation edit cannot be applied to the supplied model."""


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
    return matrix, float(low[2] - rotated[:, 2].min())


class _ThreeMFRotator:
    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.names = set(archive.namelist())
        self.documents: dict[str, dict[str, _Object3MF]] = {}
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
        return self.documents[path]

    def _child_path(self, parent: str, reference: str | None) -> str:
        if not reference:
            return parent
        if reference in self.names:
            return reference
        relative = posixpath.normpath(posixpath.join(posixpath.dirname(parent), reference))
        if relative.startswith("../"):
            raise ObjectRotationError("A 3MF component points outside the package")
        return relative

    def _collect_placements(
        self,
        document_path: str,
        object_id: str,
        transform: np.ndarray,
        ancestry: frozenset[tuple[str, str]],
        placements: list[tuple[np.ndarray, np.ndarray]],
        low: np.ndarray,
        high: np.ndarray,
    ) -> None:
        """Collect mesh references and bounds without combining vertex arrays.

        A shared component is revisited for each placement, as the slicer does.
        Both that work and its expanded vertex count are capped: a tiny cyclic
        or heavily shared package must not consume unbounded CPU or memory.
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
        ancestry = ancestry | {key}
        if isinstance(obj.vertices, np.ndarray) and obj.vertices.size:
            self.expanded_vertices_seen += len(obj.vertices)
            if self.expanded_vertices_seen > _MAX_EXPANDED_VERTICES:
                raise ObjectRotationError(f"The rotation exceeds the {_MAX_EXPANDED_VERTICES:,}-vertex safety limit")
            world = _apply_transform(np.asarray(obj.vertices, dtype=float), transform)
            np.minimum(low, world.min(axis=0), out=low)
            np.maximum(high, world.max(axis=0), out=high)
            # Keep the shared mesh by reference; only the small affine matrix
            # belongs to this placement. No recursive vertex concatenation.
            placements.append((obj.vertices, transform.copy()))
        for reference, child_id, child_matrix in obj.components:
            self._collect_placements(
                self._child_path(document_path, reference),
                child_id,
                transform @ child_matrix,
                ancestry,
                placements,
                low,
                high,
            )

    def apply(self, edits: list[ObjectRotation]) -> bytes:
        replacements: dict[int, bytes] = {}
        for edit in edits:
            index = edit.instance_index
            if index >= len(self.build):
                raise ObjectRotationError(
                    f"Object instance {index} does not exist; the 3MF has {len(self.build)} build items"
                )
            reference, object_id, original = self.build[index]
            document_path = self._child_path(self.main_path, reference)
            placements: list[tuple[np.ndarray, np.ndarray]] = []
            low = np.full(3, np.inf)
            high = np.full(3, -np.inf)
            self._collect_placements(document_path, object_id, original, frozenset(), placements, low, high)
            if not placements:
                raise ObjectRotationError(f"Object {object_id} contains no vertices to rotate")
            adjustment = _pivot_matrix(low, high, edit)
            composite = adjustment @ original
            rotated_min_z = min(
                float(_apply_transform(vertices, adjustment @ matrix)[:, 2].min()) for vertices, matrix in placements
            )
            composite[2, 3] += float(low[2] - rotated_min_z)
            replacements[index] = _format_transform(composite).encode("ascii")

        model_xml = self.archive.read(self.main_path)
        changed = 0

        def replace_item(match: re.Match[bytes]) -> bytes:
            nonlocal changed
            index = changed
            changed += 1
            if index not in replacements:
                return match.group(0)
            tag = match.group(0)
            transform = replacements[index]
            attribute = _TRANSFORM_ATTR_RE.search(tag)
            if attribute:
                return tag[: attribute.start("value")] + transform + tag[attribute.end("value") :]
            close = b"/>" if tag.endswith(b"/>") else b">"
            return tag[: -len(close)] + b' transform="' + transform + b'"' + close

        edited_xml = _ITEM_TAG_RE.sub(replace_item, model_xml)
        if changed != len(self.build):
            raise ObjectRotationError("The 3MF build list could not be mapped to its XML items")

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
    rotated = _apply_transform(flat, adjustment) + np.array([0, 0, min_z_delta])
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
    mesh.vertices = _apply_transform(vertices, adjustment) + np.array([0, 0, min_z_delta])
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
    active = [edit for edit in edits if edit.x != 0 or edit.y != 0 or edit.z != 0]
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
