"""Geometry-only preflight for an already-placed STL or 3MF.

This deliberately validates conservative root-build-item AABBs, not exact
triangle intersections. Components within one build item contribute to that
item's single AABB; they are not compared with one another. The caller resolves
the selected printer's bed and decides whether automatic arrangement makes this
check unnecessary.
"""

from __future__ import annotations

import math
import zipfile
from dataclasses import dataclass
from io import BytesIO

import lxml.etree as etree
import numpy as np

from backend.app.services.model_orientation import ObjectRotationError, _ThreeMFRotator
from backend.app.utils.threemf_tools import repair_model_settings_xml

_EPSILON_MM = 1e-6
_MODEL_SETTINGS_PATH = "Metadata/model_settings.config"
_MAX_LAYOUT_INSTANCES = 2000
_MAX_NEIGHBOUR_VERTICES = 5_000_000
_PLATE_STRIDE_FACTOR = 1.2  # Bambu PartPlateList::LOGICAL_PART_PLATE_GAP = 1/5


class _NeighbourVertexBudget:
    """CPU-work bound for one traversal of the unchanged neighbours."""

    def __init__(self) -> None:
        self.remaining = _MAX_NEIGHBOUR_VERTICES

    def charge(self, count: int) -> None:
        self.remaining -= count
        if self.remaining < 0:
            raise ObjectRotationError(
                f"Unchanged neighbour geometry exceeds the {_MAX_NEIGHBOUR_VERTICES:,}-vertex traversal budget "
                "for this layout validation. Split the model or enable Auto arrange."
            )


class ModelLayoutError(ValueError):
    """The placed model cannot be checked or does not fit the selected bed."""


@dataclass(frozen=True)
class _InstanceBounds:
    plate_id: int
    instance_index: int
    low: np.ndarray
    high: np.ndarray


def _local_name(element: etree._Element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


def _plate_assignments(archive: zipfile.ZipFile, rotator: _ThreeMFRotator) -> dict[int, set[int]]:
    """Return strict plate-to-raw-build-item assignments.

    Bambu's ``instance_id`` is the zero-based occurrence of an object ID, not
    the build list's global index. Every reference must resolve: retaining the
    thumbnail parser's best-effort fallbacks could compare objects from
    different plates or miss a collision on the selected plate.
    """
    if _MODEL_SETTINGS_PATH not in rotator.names:
        # A mesh-only 3MF has no independent Bambu plate definitions.
        return {1: set(range(len(rotator.build)))}

    occurrence: dict[str, int] = {}
    by_pair: dict[tuple[str, int], int] = {}
    for index, (_reference, object_id, _transform) in enumerate(rotator.build):
        instance_id = occurrence.get(object_id, 0)
        occurrence[object_id] = instance_id + 1
        by_pair[(object_id, instance_id)] = index

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    # #3898: repaired as the slice path repairs it (unescaped slicer output).
    raw = repair_model_settings_xml(archive.read(_MODEL_SETTINGS_PATH))
    root = etree.fromstring(raw, parser=parser)
    assignments: dict[int, set[int]] = {}
    plate_elements = [element for element in root.iter() if _local_name(element) == "plate"]
    if not plate_elements:
        raise ModelLayoutError("The 3MF model settings contain no plate assignments; the plate mapping is ambiguous")

    for plate in plate_elements:
        metadata = [child for child in plate if _local_name(child) == "metadata"]
        plate_ids: list[int] = []
        for element in metadata:
            if element.get("key") not in ("plater_id", "plate_id"):
                continue
            try:
                plate_id = int(element.get("value", ""))
            except (TypeError, ValueError) as exc:
                raise ModelLayoutError(
                    "A 3MF plate has an invalid plate number; the plate mapping is ambiguous"
                ) from exc
            if plate_id <= 0:
                raise ModelLayoutError("A 3MF plate has an invalid plate number; the plate mapping is ambiguous")
            plate_ids.append(plate_id)
        if not plate_ids or any(value != plate_ids[0] for value in plate_ids):
            raise ModelLayoutError("A 3MF plate has no unambiguous plate number; the plate mapping is ambiguous")
        plate_id = plate_ids[0]
        if plate_id in assignments:
            raise ModelLayoutError(f"Plate {plate_id} is defined more than once; the plate mapping is ambiguous")

        indexes: set[int] = set()
        for instance in (child for child in plate if _local_name(child) == "model_instance"):
            values = {
                child.get("key"): child.get("value")
                for child in instance
                if _local_name(child) == "metadata" and child.get("key") is not None
            }
            object_id = values.get("object_id")
            raw_instance_id = values.get("instance_id")
            try:
                instance_id = int(raw_instance_id) if raw_instance_id is not None else None
            except (TypeError, ValueError):
                instance_id = None
            if not object_id or instance_id is None or instance_id < 0:
                raise ModelLayoutError(
                    f"Plate {plate_id}: a model instance has no valid object_id/instance_id pair; "
                    "the plate mapping is ambiguous"
                )
            index = by_pair.get((object_id, instance_id))
            if index is None:
                raise ModelLayoutError(
                    f"Plate {plate_id}: model instance (object_id={object_id!r}, instance_id={instance_id}) "
                    "does not match any 3MF build item; the plate mapping is ambiguous"
                )
            indexes.add(index)
        assignments[plate_id] = indexes
    return assignments


def _selected_plates(assignments: dict[int, set[int]], plate: int | None) -> list[tuple[int, set[int]]]:
    if plate == 0:
        return [(plate_id, assignments[plate_id]) for plate_id in sorted(assignments)]
    plate_id = 1 if plate is None else plate
    if plate_id not in assignments:
        raise ModelLayoutError(f"Plate {plate_id} does not exist in the 3MF plate assignments")
    return [(plate_id, assignments[plate_id])]


def _checked_instance(plate_id: int, instance_index: int, low: np.ndarray, high: np.ndarray) -> _InstanceBounds:
    """Check shape, finiteness and non-zero extents on the millimetre bounds."""
    low = np.asarray(low, dtype=float)
    high = np.asarray(high, dtype=float)
    label = f"Plate {plate_id}: object #{instance_index + 1}"
    if low.shape != (3,) or high.shape != (3,):
        raise ModelLayoutError(f"{label} has invalid geometry bounds")
    if not np.isfinite(low).all() or not np.isfinite(high).all():
        raise ModelLayoutError(f"{label} has non-finite geometry coordinates")
    if np.any(high <= low):
        raise ModelLayoutError(f"{label} has degenerate (zero-size) geometry bounds")
    return _InstanceBounds(plate_id, instance_index, low, high)


def _plate_origin(
    plate_id: int,
    plate_count: int,
    bed_bounds: tuple[float, float, float, float],
) -> np.ndarray:
    """Return Bambu's world-space origin for a one-based ``plater_id``.

    PartPlateList lays plates out row-major with ``ceil(sqrt(count))`` columns.
    The second row advances in negative Y; source (not target) bed dimensions
    define the stride during a printer conversion.
    """
    columns = math.ceil(math.sqrt(plate_count))
    index = plate_id - 1
    min_x, min_y, max_x, max_y = bed_bounds
    return np.array(
        [
            (index % columns) * _PLATE_STRIDE_FACTOR * (max_x - min_x),
            -(index // columns) * _PLATE_STRIDE_FACTOR * (max_y - min_y),
            0.0,
        ]
    )


def _target_normalized_instances(
    instances: list[_InstanceBounds],
    *,
    source_bed: tuple[float, float, float, float],
    target_bed: tuple[float, float, float, float],
) -> list[_InstanceBounds]:
    """Apply BambuStudio.cpp's same-class ``translate_models`` XY policy.

    A reduction in either source bed dimension centres each plate's complete
    object bounding box on the target. Enlarging either dimension instead moves
    the source bed centre to the target centre. Other printer-specific exclude
    and shared-nozzle regions remain outside this rectangular-bed preflight.
    """
    source_width = source_bed[2] - source_bed[0]
    source_depth = source_bed[3] - source_bed[1]
    target_width = target_bed[2] - target_bed[0]
    target_depth = target_bed[3] - target_bed[1]
    shrunk = source_width > target_width + _EPSILON_MM or source_depth > target_depth + _EPSILON_MM
    enlarged = source_width < target_width - _EPSILON_MM or source_depth < target_depth - _EPSILON_MM
    if not shrunk and not enlarged:
        return instances

    normalized: list[_InstanceBounds] = []
    target_centre = np.array([(target_bed[0] + target_bed[2]) / 2, (target_bed[1] + target_bed[3]) / 2, 0.0])
    for plate_id in sorted({instance.plate_id for instance in instances}):
        on_plate = [instance for instance in instances if instance.plate_id == plate_id]
        if shrunk:
            low = np.min(np.stack([instance.low for instance in on_plate]), axis=0)
            high = np.max(np.stack([instance.high for instance in on_plate]), axis=0)
            offset = target_centre - (low + high) / 2
            offset[2] = 0.0
        else:
            source_centre = np.array([(source_bed[0] + source_bed[2]) / 2, (source_bed[1] + source_bed[3]) / 2, 0.0])
            offset = target_centre - source_centre
        normalized.extend(
            _InstanceBounds(
                instance.plate_id,
                instance.instance_index,
                instance.low + offset,
                instance.high + offset,
            )
            for instance in on_plate
        )
    return normalized


def _edited_three_mf_instances(placed_bytes: bytes, source_bytes: bytes) -> set[int]:
    """Return root build items changed from the unedited source.

    The source and placed copies have the same build ordering: the editing
    service replaces only direct ``<build><item>`` transforms. Comparing those
    transforms avoids counting an untouched, deliberately packed object as an
    edit. New indices are supplied explicitly by the slicing path; this
    comparison keeps direct validation callers on the same selective policy.
    """
    try:
        with (
            zipfile.ZipFile(BytesIO(source_bytes)) as source_archive,
            zipfile.ZipFile(BytesIO(placed_bytes)) as placed_archive,
        ):
            source = _ThreeMFRotator(source_archive)
            placed = _ThreeMFRotator(placed_archive)
            if len(source.build) != len(placed.build):
                raise ModelLayoutError("The edited 3MF build items cannot be matched to the unedited source")
            changed: set[int] = set()
            for index, (before, after) in enumerate(zip(source.build, placed.build, strict=True)):
                if before[:2] != after[:2]:
                    raise ModelLayoutError("The edited 3MF build items cannot be matched to the unedited source")
                if not np.array_equal(before[2], after[2]):
                    changed.add(index)
            return changed
    except ModelLayoutError:
        raise
    except Exception as exc:
        raise ModelLayoutError(f"Could not compare 3MF build items for layout validation: {exc}") from exc


def _three_mf_instances(
    model_bytes: bytes,
    plate: int | None,
    *,
    source_bed_bounds: tuple[float, float, float, float] | None = None,
    target_bed_bounds: tuple[float, float, float, float] | None = None,
    edited_instance_indices: set[int] | None = None,
    neighbour_vertex_budget: _NeighbourVertexBudget | None = None,
) -> list[_InstanceBounds]:
    budget = neighbour_vertex_budget or _NeighbourVertexBudget()
    try:
        with zipfile.ZipFile(BytesIO(model_bytes)) as archive:
            rotator = _ThreeMFRotator(archive)
            assignments = _plate_assignments(archive, rotator)
            selected = _selected_plates(assignments, plate)
            if plate != 0:
                for plate_id, indexes in selected:
                    if not indexes:
                        raise ModelLayoutError(f"Plate {plate_id} contains no object instances to validate")
            if edited_instance_indices is not None:
                unknown = edited_instance_indices.difference(range(len(rotator.build)))
                if unknown:
                    raise ModelLayoutError(
                        f"Edited build item {min(unknown)} does not exist; the 3MF has {len(rotator.build)} build items"
                    )
                # Keep every object on a touched plate for neighbour checks and
                # for the slicer's whole-plate normalization. Unchanged plates
                # need neither geometry expansion nor collision validation.
                selected = [
                    (plate_id, indexes)
                    for plate_id, indexes in selected
                    if not indexes.isdisjoint(edited_instance_indices)
                ]
            if (
                source_bed_bounds is None
                and edited_instance_indices is not None
                and any(plate_id > 1 for plate_id, _indexes in selected)
            ):
                raise ModelLayoutError(
                    "Manual placement on a multi-plate project needs the source project's printable_area "
                    "or bed_shape to locate the source plates. Supply complete embedded settings."
                )
            checked_indexes = {index for _plate_id, indexes in selected for index in indexes}
            if len(checked_indexes) > _MAX_LAYOUT_INSTANCES:
                raise ModelLayoutError(
                    "Manual placement validation supports at most "
                    f"{_MAX_LAYOUT_INSTANCES:,} instances across the selected plates. "
                    "Split the model or enable Auto arrange."
                )
            instances: list[_InstanceBounds] = []
            # A raw build item can be named by more than one plate. Compute its
            # world bounds once, while retaining its independent identity on
            # each plate for collision checks and diagnostics.
            cache: dict[int, tuple[np.ndarray, np.ndarray]] = {}
            for plate_id, indexes in selected:
                if not indexes:
                    # ``--slice 0`` accepts an empty configured plate. A direct
                    # request for one still has no geometry to validate.
                    if plate == 0:
                        continue
                    raise ModelLayoutError(f"Plate {plate_id} contains no object instances to validate")
                for index in sorted(indexes):
                    if index not in cache:
                        reference, object_id, transform = rotator.build[index]
                        document_path = rotator._child_path(rotator.main_path, reference)
                        transform = rotator._reference_transform(rotator.main_path, reference, transform)
                        placements: list[tuple[np.ndarray, np.ndarray]] = []
                        low = np.full(3, np.inf)
                        high = np.full(3, -np.inf)
                        rotator._collect_placements(
                            document_path,
                            object_id,
                            transform,
                            frozenset(),
                            placements,
                            low,
                            high,
                            part_types=rotator.part_types.get(object_id),
                            count_expanded_vertices=(
                                edited_instance_indices is None or index in edited_instance_indices
                            ),
                            bounds_only=(edited_instance_indices is not None and index not in edited_instance_indices),
                            bounds_vertex_budget=budget.charge,
                        )
                        if not placements:
                            raise ModelLayoutError(f"Plate {plate_id}: object #{index + 1} contains no vertices")
                        # _collect_placements applies the complete build/component
                        # transforms with model_orientation._apply_transform.
                        cache[index] = (
                            low / rotator.document_units_per_mm,
                            high / rotator.document_units_per_mm,
                        )
                    low_mm, high_mm = cache[index]
                    instances.append(_checked_instance(plate_id, index, low_mm, high_mm))

        if source_bed_bounds is None:
            if target_bed_bounds is not None:
                raise ModelLayoutError("A source bed is required when target-local normalization is requested")
            return instances
        source_bed = _validate_bed_bounds(source_bed_bounds)
        target_bed = _validate_bed_bounds(target_bed_bounds) if target_bed_bounds is not None else source_bed
        localized = [
            _checked_instance(
                instance.plate_id,
                instance.instance_index,
                instance.low - _plate_origin(instance.plate_id, len(assignments), source_bed),
                instance.high - _plate_origin(instance.plate_id, len(assignments), source_bed),
            )
            for instance in instances
        ]
        return _target_normalized_instances(localized, source_bed=source_bed, target_bed=target_bed)
    except ModelLayoutError:
        raise
    except ObjectRotationError as exc:
        raise ModelLayoutError(f"Manual placement validation could not safely traverse this geometry: {exc}") from exc
    except Exception as exc:
        raise ModelLayoutError(f"Could not read 3MF geometry for layout validation: {exc}") from exc


def _stl_vertices(model_bytes: bytes, role: str) -> np.ndarray:
    import trimesh

    try:
        mesh = trimesh.load(BytesIO(model_bytes), file_type="stl", force="mesh", process=False)
    except Exception as exc:
        raise ModelLayoutError(f"Could not read {role} STL geometry: {exc}") from exc
    if not isinstance(mesh, trimesh.Trimesh):
        raise ModelLayoutError(f"The {role} STL contains no triangle mesh")
    vertices = np.asarray(mesh.vertices, dtype=float)
    faces = np.asarray(mesh.faces)
    if vertices.ndim != 2 or vertices.shape[1:] != (3,) or len(vertices) == 0 or len(faces) == 0:
        raise ModelLayoutError(f"The {role} STL contains no printable geometry")
    if not np.isfinite(vertices).all():
        raise ModelLayoutError(f"The {role} STL contains non-finite geometry coordinates")
    return vertices


def _stl_instance(
    placed_bytes: bytes,
    source_bytes: bytes,
    bed_bounds: tuple[float, float, float, float],
    *,
    import_normalized: bool = False,
) -> _InstanceBounds:
    """Match the actual STL import mode used by the signal-handling dispatch.

    With ``--arrange 0`` manual movement, the source-copy import normalization
    already applies source-centre -> bed-centre, leaving the user's delta to
    the edited geometry. Ordinary CLI imports instead centre the *edited* bounds,
    which is what a rotation-only call does; relative centres can otherwise
    move unexpectedly if the source is asymmetric and non-right-angle rotated.
    """
    source_vertices = _stl_vertices(source_bytes, "source")
    placed_vertices = _stl_vertices(placed_bytes, "placed")
    source_low = source_vertices.min(axis=0)
    source_high = source_vertices.max(axis=0)
    placed_low = placed_vertices.min(axis=0)
    placed_high = placed_vertices.max(axis=0)
    source_centre = (source_low + source_high) / 2
    if not np.isfinite(source_centre).all():
        raise ModelLayoutError("The source STL has non-finite geometry coordinates")

    if not import_normalized:
        placed_centre = (placed_low + placed_high) / 2
        if not np.isfinite(placed_centre).all():
            raise ModelLayoutError("The placed STL has non-finite geometry coordinates")
        source_centre = placed_centre
    min_x, min_y, max_x, max_y = bed_bounds
    offset = np.array([(min_x + max_x) / 2 - source_centre[0], (min_y + max_y) / 2 - source_centre[1], 0.0])
    return _checked_instance(1, 0, placed_low + offset, placed_high + offset)


def stl_bed_import_offset(
    source_bytes: bytes, bed_bounds: tuple[float, float, float, float]
) -> tuple[float, float, float]:
    """Original XY bounds centre -> selected bed centre, in printer millimetres.

    A plaintext/binary STL has no build-item placement. With ``--arrange 0``
    both slicers retain raw coordinates, so put an in-memory import copy on
    the bed before applying it. Validate against that same import copy rather
    than adding this normalization a second time to the edited mesh.
    """
    source = _stl_vertices(source_bytes, "source")
    centre = (source.min(axis=0) + source.max(axis=0)) / 2
    min_x, min_y, max_x, max_y = _validate_bed_bounds(bed_bounds)
    return (
        float((min_x + max_x) / 2 - centre[0]),
        float((min_y + max_y) / 2 - centre[1]),
        0.0,
    )


def _format_xy_bounds(bounds: tuple[float, float, float, float]) -> str:
    min_x, min_y, max_x, max_y = bounds
    return f"X={min_x:.3f}..{max_x:.3f} mm, Y={min_y:.3f}..{max_y:.3f} mm"


def _validate_bed_bounds(bed_bounds: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    try:
        values = tuple(float(value) for value in bed_bounds)
    except (TypeError, ValueError) as exc:
        raise ModelLayoutError("The selected-printer bed bounds are invalid") from exc
    if len(values) != 4:
        raise ModelLayoutError("The selected-printer bed bounds are invalid")
    min_x, min_y, max_x, max_y = values
    if not all(math.isfinite(value) for value in values) or min_x >= max_x or min_y >= max_y:
        raise ModelLayoutError("The selected-printer bed bounds are invalid")
    return min_x, min_y, max_x, max_y


def _xy_overlap_extents(first: _InstanceBounds, second: _InstanceBounds) -> tuple[float, float]:
    """The X and Y extents of two footprints' intersection (negative: apart)."""
    overlap_x = min(first.high[0], second.high[0]) - max(first.low[0], second.low[0])
    overlap_y = min(first.high[1], second.high[1]) - max(first.low[1], second.low[1])
    return float(overlap_x), float(overlap_y)


def _validate_plate(
    plate_id: int,
    instances: list[_InstanceBounds],
    bed_bounds: tuple[float, float, float, float],
    edited_instance_indices: set[int] | None = None,
    source_instances: list[_InstanceBounds] | None = None,
) -> None:
    if not instances:
        raise ModelLayoutError(f"Plate {plate_id} contains no mesh geometry to validate")
    min_x, min_y, max_x, max_y = bed_bounds
    bed_width = max_x - min_x
    bed_depth = max_y - min_y
    bed_text = _format_xy_bounds(bed_bounds)

    for instance in instances:
        if edited_instance_indices is not None and instance.instance_index not in edited_instance_indices:
            continue
        dx, dy = instance.high[:2] - instance.low[:2]
        object_text = _format_xy_bounds((instance.low[0], instance.low[1], instance.high[0], instance.high[1]))
        outside = (
            instance.low[0] < min_x - _EPSILON_MM
            or instance.low[1] < min_y - _EPSILON_MM
            or instance.high[0] > max_x + _EPSILON_MM
            or instance.high[1] > max_y + _EPSILON_MM
        )
        if not outside:
            continue
        prefix = (
            f"Plate {plate_id}: object #{instance.instance_index + 1} is outside the selected-printer bed. "
            f"Object bounds: {object_text}; selected-printer bed bounds: {bed_text}. "
        )
        if dx > bed_width + _EPSILON_MM or dy > bed_depth + _EPSILON_MM:
            raise ModelLayoutError(
                prefix + "The object's X/Y footprint is larger than the bed, so Auto arrange cannot make it fit. "
                "Rotate or resize the object, or choose a larger printer."
            )
        raise ModelLayoutError(prefix + "Move it inside the bed or enable Auto arrange.")

    # Edge and corner touching are valid. Reject only positive-area XY overlap
    # beyond numerical noise; Z does not separate or join build-plate footprints.
    source_by_index = {instance.instance_index: instance for instance in source_instances or []}
    active: list[_InstanceBounds] = []
    for current in sorted(instances, key=lambda item: (item.low[0], item.instance_index)):
        # Discard rectangles ending at or to the left of this object's left
        # edge. They cannot contribute any positive X intersection now or later.
        active = [other for other in active if other.high[0] - current.low[0] > _EPSILON_MM]
        for other in active:
            if (
                edited_instance_indices is not None
                and current.instance_index not in edited_instance_indices
                and other.instance_index not in edited_instance_indices
            ):
                continue
            overlap_y = min(other.high[1], current.high[1]) - max(other.low[1], current.low[1])
            if overlap_y > _EPSILON_MM:
                source_other = source_by_index.get(other.instance_index)
                source_current = source_by_index.get(current.instance_index)
                if source_other is not None and source_current is not None:
                    # Studio packed these outlines before us: their AABBs were
                    # already allowed to intersect in the source. The edit must
                    # not turn that conservative false positive into a refusal,
                    # but it must not grow it either: an object moved or turned
                    # deeper into its neighbour is a new collision.
                    source_x, source_y = _xy_overlap_extents(source_other, source_current)
                    overlap_x, _ = _xy_overlap_extents(other, current)
                    if (
                        source_x > _EPSILON_MM
                        and source_y > _EPSILON_MM
                        and overlap_x <= source_x + _EPSILON_MM
                        and overlap_y <= source_y + _EPSILON_MM
                    ):
                        continue
                first, second = sorted((other, current), key=lambda item: item.instance_index)
                raise ModelLayoutError(
                    f"Plate {plate_id}: objects #{first.instance_index + 1} and #{second.instance_index + 1} "
                    "may overlap after placement: their X/Y bounding boxes intersect (conservative AABB check, "
                    "not triangle-exact). Move them apart or enable Auto arrange."
                )
        active.append(current)


def validate_model_layout(
    placed_bytes: bytes,
    source_bytes: bytes,
    model_filename: str,
    *,
    bed_bounds: tuple[float, float, float, float],
    plate: int | None,
    retarget_source_bed_bounds: tuple[float, float, float, float] | None = None,
    source_bed_bounds: tuple[float, float, float, float] | None = None,
    edited_instance_indices: set[int] | None = None,
    stl_import_normalized: bool = False,
) -> None:
    """Validate an already-transformed model against an absolute XY bed.

    ``source_bytes`` supplies the original STL for its import-centred reference.
    Ordinary imports centre the edited bounds; set ``stl_import_normalized`` only
    when the dispatch path already applied ``stl_bed_import_offset`` to both the
    source and edited copies for ``--arrange 0`` movement. That keeps the user's
    delta without centering the edited mesh a second time.
    ``plate=None`` selects the config's one-based ``plater_id=1``, a positive N
    selects that exact ID (the CLI's ``--slice N`` plate), and ``plate=0`` checks
    each configured plate that contains an edited object. Only those edited
    objects are checked against bed edges, but their pairs with unchanged
    neighbours are still checked. With no explicit indices, root build-item
    transforms are compared to ``source_bytes`` to find the edited objects.

    Bambu build coordinates may be dispersed over its multi-plate grid, so they
    are localized with the source bed's 1.2x/1.2y stride before validation.
    ``source_bed_bounds`` supplies those dimensions independently of the target;
    a same-class retarget bed may supply them instead. If neither is available,
    only touched plate 1 can be validated, since its grid origin needs no bed
    size; a touched later plate reports the missing source dimensions. For a
    same-nozzle-class printer-model change only, ``retarget_source_bed_bounds``
    opts into BambuStudio's target normalization using the edited geometry in
    ``placed_bytes`` (rotation/translation may already have changed its centre).
    A failed cross-class arrange instead retargets nothing: its grids still come
    from the source. Normalization models rectangular printable beds, not
    exclude regions or changed shared-nozzle centres.

    Raises :class:`ModelLayoutError` for unreadable, non-finite or degenerate
    geometry, an ambiguous plate map, an object outside the bed, or intersecting
    printed root-object XY AABBs.
    """
    checked_bed = _validate_bed_bounds(bed_bounds)
    if plate is not None and plate < 0:
        raise ModelLayoutError("Plate number must be zero (all plates) or a positive plate number")

    lower_name = model_filename.lower()
    if lower_name.endswith(".3mf"):
        if edited_instance_indices is None:
            edited_instance_indices = _edited_three_mf_instances(placed_bytes, source_bytes)
        if not edited_instance_indices:
            return
        source_dimensions = source_bed_bounds if source_bed_bounds is not None else retarget_source_bed_bounds
        source_bed = None if source_dimensions is None else _validate_bed_bounds(source_dimensions)
        # Compare against source-localized places, never target-normalized ones.
        # An already accepted packed overlap is not invented by an edit; a new
        # pair, or an edited object outside the target bed, still fails.
        source_instances = _three_mf_instances(
            source_bytes,
            plate,
            source_bed_bounds=source_bed,
            edited_instance_indices=edited_instance_indices,
            # One budget per pass: both walk the same unchanged neighbours, so
            # a shared one would refuse a plate at half the stated limit.
            neighbour_vertex_budget=_NeighbourVertexBudget(),
        )
        instances = _three_mf_instances(
            placed_bytes,
            plate,
            source_bed_bounds=source_bed,
            # Localizing the grid is independent of Bambu's same-class target
            # normalization. In particular, failed forced-arrange retries use
            # the source project bed but retain its original XY positions.
            target_bed_bounds=checked_bed if retarget_source_bed_bounds is not None else None,
            edited_instance_indices=edited_instance_indices,
            neighbour_vertex_budget=_NeighbourVertexBudget(),
        )
        for plate_id in sorted({instance.plate_id for instance in instances}):
            _validate_plate(
                plate_id,
                [instance for instance in instances if instance.plate_id == plate_id],
                checked_bed,
                edited_instance_indices,
                [instance for instance in source_instances if instance.plate_id == plate_id],
            )
        return
    if lower_name.endswith(".stl"):
        if plate not in (None, 0, 1):
            raise ModelLayoutError(f"STL has exactly one plate (plate 1), not plate {plate}")
        _validate_plate(
            1,
            [_stl_instance(placed_bytes, source_bytes, checked_bed, import_normalized=stl_import_normalized)],
            checked_bed,
        )
        return
    raise ModelLayoutError("Layout validation supports STL and 3MF models")
