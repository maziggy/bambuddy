"""Geometry-only layout preflight for STL and 3MF inputs."""

from __future__ import annotations

import zipfile
from io import BytesIO

import numpy as np
import pytest
import trimesh

import backend.app.services.model_layout as model_layout
from backend.app.schemas.slicer import ObjectRotation
from backend.app.services.model_layout import (
    ModelLayoutError,
    _InstanceBounds,
    _three_mf_instances,
    _validate_plate,
    stl_bed_import_offset,
    validate_model_layout,
)
from backend.app.services.model_orientation import apply_object_rotations
from backend.tests.unit.services.test_model_orientation import (
    _CUBE,
    _assembly_with_nonprinted_parts,
    _build_items,
    _matrix,
    _object_mesh,
    _three_mf,
)

_BED = (0.0, 0.0, 256.0, 256.0)


def _translation(x: float = 0, y: float = 0, z: float = 0) -> str:
    return f"1 0 0 0 1 0 0 0 1 {x} {y} {z}"


def _one_object(*, points: np.ndarray = _CUBE, transform: str | None = None, unit: str = "millimeter") -> bytes:
    transform_attribute = f' transform="{transform}"' if transform is not None else ""
    return _three_mf(
        f"<resources>{_object_mesh('1', points=points)}</resources>"
        f'<build><item objectid="1"{transform_attribute}/></build>',
        unit=unit,
    )


def _two_shared_items(second_transform: str) -> bytes:
    return _three_mf(
        f"<resources>{_object_mesh('1')}</resources>"
        f'<build><item objectid="1"/><item objectid="1" transform="{second_transform}"/></build>'
    )


def _plate_settings(plates: list[tuple[int, list[tuple[str, int]]]]) -> bytes:
    blocks = []
    for plate_id, instances in plates:
        model_instances = "".join(
            "<model_instance>"
            f'<metadata key="object_id" value="{object_id}"/>'
            f'<metadata key="instance_id" value="{instance_id}"/>'
            "</model_instance>"
            for object_id, instance_id in instances
        )
        blocks.append(f'<plate><metadata key="plater_id" value="{plate_id}"/>{model_instances}</plate>')
    return f"<config>{''.join(blocks)}</config>".encode()


def _validate(
    model: bytes,
    *,
    source: bytes | None = None,
    plate: int | None = None,
    bed=_BED,
    retarget_source_bed: tuple[float, float, float, float] | None = None,
) -> None:
    items = _build_items(model)
    if not items:
        # Exercise the underlying all-instance reader for this legacy empty
        # fixture; the selective public validator correctly has no edits to do.
        _three_mf_instances(model, plate)
        return
    validate_model_layout(
        model,
        model if source is None else source,
        "objects.3mf",
        bed_bounds=bed,
        plate=plate,
        retarget_source_bed_bounds=retarget_source_bed,
        source_bed_bounds=retarget_source_bed if retarget_source_bed is not None else bed,
        edited_instance_indices=set(range(len(items))),
    )


def test_simple_object_within_bed_including_exact_bed_edges():
    _validate(_one_object())
    # The cube is 2 x 4 mm. Exact contact with every bed edge is inside.
    _validate(_one_object(transform=_translation(0, 0)), bed=(0.0, 0.0, 2.0, 4.0))


def test_negative_outside_bounds_report_object_and_bed_dimensions():
    with pytest.raises(ModelLayoutError) as caught:
        _validate(_one_object(transform=_translation(-1, 3)))

    message = str(caught.value)
    assert "Plate 1: object #1" in message
    assert "X=-1.000..1.000 mm" in message
    assert "Y=3.000..7.000 mm" in message
    assert "selected-printer bed bounds: X=0.000..256.000 mm" in message
    assert "Move it inside the bed or enable Auto arrange" in message


def test_too_large_object_does_not_suggest_arrange_as_a_fix():
    points = _CUBE * np.array([200.0, 100.0, 1.0])
    with pytest.raises(ModelLayoutError) as caught:
        _validate(_one_object(points=points))

    message = str(caught.value)
    assert "X=0.000..400.000 mm" in message
    assert "Y=0.000..400.000 mm" in message
    assert "Auto arrange cannot make it fit" in message
    assert "enable Auto arrange" not in message
    assert "larger printer" in message


def test_two_objects_separated_intersecting_and_touching():
    _validate(_two_shared_items(_translation(10, 20)))

    source = _two_shared_items(_translation(10, 20))
    edited = apply_object_rotations(
        source,
        "objects.3mf",
        [ObjectRotation(instance_index=1, translate_x_mm=-9, translate_y_mm=-20)],
    )
    with pytest.raises(ModelLayoutError, match="X/Y bounding boxes intersect") as caught:
        _validate(edited, source=source)
    message = str(caught.value)
    assert "Plate 1: objects #1 and #2" in message
    assert "Move them apart or enable Auto arrange" in message

    # One shared edge, then only one shared corner: neither has positive-area
    # XY overlap and both are deliberately valid.
    _validate(_two_shared_items(_translation(2, 0)))
    _validate(_two_shared_items(_translation(2, 4)))


def test_duplicates_sharing_one_mesh_keep_distinct_instance_identity():
    separated = _two_shared_items(_translation(10, 0))
    _validate(separated)

    # Both raw build items reference object 1. Moving occurrence 1 back onto
    # occurrence 0 must still be diagnosed as objects #1 and #2, not deduped.
    model = apply_object_rotations(
        separated,
        "objects.3mf",
        [ObjectRotation(instance_index=1, translate_x_mm=-10)],
    )
    with pytest.raises(ModelLayoutError) as caught:
        _validate(model, source=separated)
    assert "objects #1 and #2" in str(caught.value)


def test_conservative_error_names_bounds_not_triangle_exact_mesh_collision():
    # These two triangles only share their diagonal x+y=10; their interiors
    # do not overlap. Their root AABBs do overlap, which is the intentionally
    # conservative condition this service rejects. The unused fourth vertex on
    # each gives the test object a non-degenerate Z bound.
    first = _object_mesh(
        "1",
        points=np.array([[0, 0, 0], [10, 0, 0], [0, 10, 0], [0, 0, 1]], dtype=float),
    )
    second = _object_mesh(
        "2",
        points=np.array([[10, 0, 0], [10, 10, 0], [0, 10, 0], [10, 10, 1]], dtype=float),
    )
    source = _three_mf(
        f"<resources>{first}{second}</resources>"
        f'<build><item objectid="1"/><item objectid="2" transform="{_translation(100, 0)}"/></build>'
    )
    model = apply_object_rotations(
        source,
        "objects.3mf",
        [ObjectRotation(instance_index=1, translate_x_mm=-100)],
    )

    with pytest.raises(ModelLayoutError) as caught:
        _validate(model, source=source)
    message = str(caught.value)
    assert "X/Y bounding boxes intersect" in message
    assert "triangle-exact mesh collision" not in message
    assert "meshes intersect" not in message


def test_empty_and_degenerate_geometry_are_rejected():
    with pytest.raises(ModelLayoutError, match="no object instances"):
        _validate(_three_mf("<resources/><build/>"))

    with pytest.raises(ModelLayoutError, match="contains no vertices"):
        _validate(_one_object(points=np.empty((0, 3))))

    with pytest.raises(ModelLayoutError, match="degenerate"):
        _validate(_one_object(points=np.ones((8, 3))))


def test_nonfinite_geometry_is_rejected():
    points = _CUBE.copy()
    points[3, 0] = np.nan
    with pytest.raises(ModelLayoutError, match="non-finite"):
        _validate(_one_object(points=points))


def test_model_settings_reject_an_unresolved_or_missing_instance_mapping():
    source = _three_mf(
        f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>',
        entries={"Metadata/model_settings.config": _plate_settings([(1, [("1", 1)])])},
    )
    with pytest.raises(ModelLayoutError, match="does not match any 3MF build item"):
        _validate(source)

    malformed = _three_mf(
        f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>',
        entries={
            "Metadata/model_settings.config": (
                b'<config><plate><metadata key="plater_id" value="1"/>'
                b'<model_instance><metadata key="object_id" value="1"/></model_instance>'
                b"</plate></config>"
            )
        },
    )
    with pytest.raises(ModelLayoutError, match="no valid object_id/instance_id pair"):
        _validate(malformed)


def test_twin_plates_use_real_grid_offsets_and_remain_independent():
    # Two plates use two grid columns. Their world transforms differ by the
    # 1.2 * 256 mm plate stride, although their plate-local geometry is equal.
    stride = 1.2 * _BED[2]
    model = _three_mf(
        f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/>'
        f'<item objectid="1" transform="{_translation(stride, 10)}"/></build>',
        entries={
            "Metadata/model_settings.config": _plate_settings(
                [
                    (1, [("1", 0)]),
                    (2, [("1", 1)]),
                ]
            )
        },
    )
    _validate(model, plate=0)
    _validate(model, plate=1)
    _validate(model, plate=2)
    bounds = _three_mf_instances(model, 0, source_bed_bounds=_BED, target_bed_bounds=_BED)
    np.testing.assert_allclose([bounds[0].low, bounds[1].low], [[0, 0, 0], [0, 10, 0]], atol=1e-9)


def test_selected_plate_does_not_compare_instances_on_another_plate():
    second_origin = 1.2 * _BED[2]
    model = _three_mf(
        f"<resources>{_object_mesh('1')}</resources>"
        f'<build><item objectid="1"/><item objectid="1" transform="20 0 0 0 1 0 0 0 1 {second_origin} 0 0"/>'
        f'<item objectid="1" transform="{_translation(20, 0)}"/></build>',
        entries={
            "Metadata/model_settings.config": _plate_settings(
                [
                    (1, [("1", 0), ("1", 2)]),
                    (2, [("1", 1)]),
                ]
            )
        },
    )
    _validate(model, plate=1)
    _validate(model, plate=2)
    # Object #2's local 40 mm AABB overlaps both plate-1 local AABBs, but it is
    # alone on plate 2: slice-all must retain that per-plate independence.
    _validate(model, plate=0)


def test_five_plate_grid_shared_mesh_and_empty_plate_are_checked_independently():
    bed = (0.0, 0.0, 400.0, 400.0)
    stride = 1.2 * bed[2]
    world_positions: list[tuple[float, float]] = [(5.0, 5.0), (509.0, 10.0), (1160.0, 250.0), (510.0, -440.0)]
    settings = _plate_settings(
        [
            (1, [("1", 0)]),
            (2, [("1", 1)]),
            (3, [("1", 2)]),
            (4, []),  # An arbitrary empty plate still occupies a grid position.
            (5, [("1", 3)]),
        ]
    )

    def make_model(positions: list[tuple[float, float]]) -> bytes:
        items = "".join(f'<item objectid="1" transform="{_translation(x, y)}"/>' for x, y in positions)
        return _three_mf(
            f"<resources>{_object_mesh('1')}</resources><build>{items}</build>",
            entries={"Metadata/model_settings.config": settings},
        )

    model = make_model(world_positions)
    _validate(model, plate=0, bed=bed)
    for nonempty_plate in (1, 2, 3, 5):
        _validate(model, plate=nonempty_plate, bed=bed)
    with pytest.raises(ModelLayoutError, match="Plate 4 contains no object instances"):
        _validate(model, plate=4, bed=bed)

    # Five plates use three columns. Plate 2 starts at X=480 and this shared
    # cube's real X=509..511 is plate-local 29..31, not an automatic rejection.
    raw_plate_two = _three_mf_instances(model, 2)[0]
    np.testing.assert_allclose([raw_plate_two.low[:2], raw_plate_two.high[:2]], [[509, 10], [511, 14]])
    localized = _three_mf_instances(model, 0, source_bed_bounds=bed, target_bed_bounds=bed)
    expected_lows = {
        1: [5, 5, 0],
        2: [29, 10, 0],
        3: [200, 250, 0],
        5: [30, 40, 0],
    }
    assert stride == 480
    for instance in localized:
        np.testing.assert_allclose(instance.low, expected_lows[instance.plate_id], atol=1e-9)

    # The empty plate must not stop slice-all before the nonempty fifth plate.
    outside_fifth = world_positions.copy()
    outside_fifth[-1] = (stride + 401, -440)
    with pytest.raises(ModelLayoutError, match="Plate 5"):
        _validate(make_model(outside_fifth), plate=0, bed=bed)


def test_centimeter_document_bounds_are_converted_to_millimetres():
    _validate(_one_object(unit="centimeter"), bed=(0.0, 0.0, 20.0, 40.0))

    with pytest.raises(ModelLayoutError) as caught:
        _validate(_one_object(transform=_translation(2, 0), unit="centimeter"), bed=(0.0, 0.0, 30.0, 40.0))
    assert "X=20.000..40.000 mm" in str(caught.value)


@pytest.mark.parametrize("external_build_item", [False, True])
def test_external_part_units_scale_into_the_millimetre_root(external_build_item: bool):
    packed_part = _three_mf(_object_mesh("7"), unit="centimeter")
    with zipfile.ZipFile(BytesIO(packed_part)) as archive:
        part = archive.read("3D/3dmodel.model")
    if external_build_item:
        resources = "<resources/>"
        build = '<item objectid="7" p:path="/3D/Objects/part.model" transform="1 0 0 0 1 0 0 0 1 100 0 0"/>'
        expected = [[100.0, 0.0, 0.0], [120.0, 40.0, 20.0]]
    else:
        resources = (
            '<resources><object id="1" type="model"><components>'
            '<component objectid="7" p:path="/3D/Objects/part.model" transform="1 0 0 0 1 0 0 0 1 30 0 0"/>'
            "</components></object></resources>"
        )
        build = '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 0 0"/>'
        expected = [[130.0, 0.0, 0.0], [150.0, 40.0, 20.0]]
    model = _three_mf(
        f"{resources}<build>{build}</build>",
        entries={"3D/Objects/part.model": part},
    )
    # The centimetre part is 20 x 40 mm. Its parent-space translations stay 100
    # (and 30) mm, rather than also being multiplied by ten.
    bounds = _three_mf_instances(model, None)
    np.testing.assert_allclose([bounds[0].low, bounds[0].high], expected, atol=1e-9)
    _validate(model, bed=(0.0, 0.0, 200.0, 40.0))
    with pytest.raises(ModelLayoutError) as caught:
        _validate(model, bed=(0.0, 0.0, 10.0, 10.0))
    assert "larger than the bed" in str(caught.value)


def test_layout_bounds_use_only_printed_root_components():
    model = _assembly_with_nonprinted_parts()
    bounds = _three_mf_instances(model, None)
    # The duplicate normal placement is retained. Auxiliary meshes at negative
    # X/Y/Z cannot enlarge the root AABB or pull its minimum Z below the bed.
    np.testing.assert_allclose(bounds[0].low, [0, 0, 10], atol=1e-9)
    np.testing.assert_allclose(bounds[0].high, [12, 4, 12], atol=1e-9)
    _validate(model)


def test_repeated_moves_never_embed_external_unit_conversion_in_root_transform():
    packed_part = _three_mf(_object_mesh("7"), unit="centimeter")
    with zipfile.ZipFile(BytesIO(packed_part)) as archive:
        part = archive.read("3D/3dmodel.model")
    model = _three_mf(
        '<resources/><build><item objectid="7" p:path="/3D/Objects/part.model" '
        'transform="1 0 0 0 1 0 0 0 1 100 0 0"/></build>',
        entries={"3D/Objects/part.model": part},
    )
    for offset in (101.0, 102.0):
        model = apply_object_rotations(model, "external.3mf", [ObjectRotation(instance_index=0, translate_x_mm=1)])
        matrix = _matrix(_build_items(model)[0])
        np.testing.assert_allclose(matrix[:3, :3], np.eye(3), atol=1e-9)  # no embedded 10x / 100x scale
        bounds = _three_mf_instances(model, None)[0]
        np.testing.assert_allclose([bounds.low, bounds.high], [[offset, 0, 0], [offset + 20, 40, 20]], atol=1e-9)


def test_many_separated_instances_use_a_sweep_instead_of_all_pairs():
    instances = [
        _InstanceBounds(
            plate_id=1,
            instance_index=index,
            low=np.array([index * 5.0, 0.0, 0.0]),
            high=np.array([index * 5.0 + 2.0, 2.0, 2.0]),
        )
        for index in range(20_000)
    ]
    _validate_plate(1, instances, (0.0, 0.0, 100_000.0, 2.0))


def test_selected_instance_budget_fails_before_expanding_a_huge_project(monkeypatch):
    monkeypatch.setattr(model_layout, "_MAX_LAYOUT_INSTANCES", 3)
    model = _three_mf(f"<resources>{_object_mesh('1')}</resources><build>" + '<item objectid="1"/>' * 4 + "</build>")
    with pytest.raises(ModelLayoutError, match="at most 3 instances"):
        _validate(model)


def test_slice_all_ignores_overlapping_objects_on_an_unedited_plate():
    # The two instances on plate 2 deliberately have identical, overlapping
    # transforms. They are already laid out by Studio; rotating the unrelated
    # instance on plate 1 must not revalidate their pre-existing layout.
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources><build>"
        f'<item objectid="1" transform="{_translation(100, 100)}"/>'
        f'<item objectid="1" transform="{_translation(307.2, 10)}"/>'
        f'<item objectid="1" transform="{_translation(307.2, 10)}"/></build>',
        entries={"Metadata/model_settings.config": _plate_settings([(1, [("1", 0)]), (2, [("1", 1), ("1", 2)])])},
    )
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=0, z=90)])

    for model in (source, edited):
        validate_model_layout(model, source, "objects.3mf", bed_bounds=_BED, plate=0)


def test_validation_still_checks_edited_objects_against_their_neighbours_and_bed_edges():
    source = _two_shared_items(_translation(10, 20))
    overlapping = apply_object_rotations(
        source,
        "objects.3mf",
        [ObjectRotation(instance_index=1, translate_x_mm=-10, translate_y_mm=-20)],
    )
    with pytest.raises(ModelLayoutError, match="objects #1 and #2"):
        validate_model_layout(overlapping, source, "objects.3mf", bed_bounds=_BED, plate=None)

    outside = apply_object_rotations(
        source,
        "objects.3mf",
        [ObjectRotation(instance_index=0, translate_x_mm=-1)],
    )
    with pytest.raises(ModelLayoutError, match="object #1 is outside"):
        validate_model_layout(outside, source, "objects.3mf", bed_bounds=_BED, plate=None)


def test_edited_plate_preserves_an_overlap_that_already_existed_in_the_source():
    # Studio's outline packing permits these neighbouring AABBs to overlap in
    # the source. A mathematically no-op edit must not introduce a new refusal.
    source = _two_shared_items(_translation(0, 0))
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=0, z=360)])
    validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)


def test_untouched_overlapping_pair_is_ignored_when_another_object_on_that_plate_was_edited():
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources><build>"
        f'<item objectid="1" transform="{_translation(100, 100)}"/>'
        '<item objectid="1"/><item objectid="1"/></build>'
    )
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=0, z=360)])
    validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)


def test_edited_plate_does_not_reject_an_unchanged_neighbour_already_outside_the_bed():
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources><build>"
        f'<item objectid="1" transform="{_translation(100, 100)}"/>'
        f'<item objectid="1" transform="{_translation(-10, 5)}"/></build>'
    )
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=0, z=360)])
    validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)


def test_a_new_overlap_after_editing_is_still_rejected():
    source = _two_shared_items(_translation(10, 0))
    edited = apply_object_rotations(
        source,
        "objects.3mf",
        [ObjectRotation(instance_index=1, translate_x_mm=-10)],
    )
    with pytest.raises(ModelLayoutError, match="objects #1 and #2"):
        validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)


@pytest.mark.parametrize(
    ("second", "move"),
    [
        # 0.5 mm of X overlap in the source, moved fully on top of #1
        ((1.5, 0), {"translate_x_mm": -1.5}),
        # 0.5 x 2 mm in the source, the Y overlap grows to the full 4 mm
        ((1.5, 2), {"translate_y_mm": -2}),
    ],
)
def test_an_overlap_from_the_source_that_grows_is_rejected(second, move):
    # The source exemption covers the overlap Studio packed, not a deeper one
    # (#3978 round 4): moving the object onto its neighbour is a collision.
    source = _two_shared_items(_translation(*second))
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=1, **move)])
    with pytest.raises(ModelLayoutError, match="objects #1 and #2"):
        validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)


def test_an_overlap_from_the_source_that_shrinks_is_accepted():
    source = _two_shared_items(_translation(1.5, 0))
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=1, translate_x_mm=0.3)])
    validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)


def test_unchanged_geometry_has_a_traversal_budget_per_pass(monkeypatch):
    source = _three_mf(
        f"<resources>{_object_mesh('1')}{_object_mesh('2', points=np.tile(_CUBE, (2, 1)))}</resources>"
        f'<build><item objectid="1" transform="{_translation(100, 100)}"/>'
        f'<item objectid="2" transform="{_translation(110, 100)}"/></build>'
    )
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=0, z=360)])

    # The neighbour has 16 vertices and the source and edited passes each walk
    # it once: a limit of 16 fits, as the message promises (#3978 round 4).
    monkeypatch.setattr(model_layout, "_MAX_NEIGHBOUR_VERTICES", 16)
    validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)

    monkeypatch.setattr(model_layout, "_MAX_NEIGHBOUR_VERTICES", 15)
    with pytest.raises(ModelLayoutError) as caught:
        validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)
    assert "15-vertex" in str(caught.value)
    assert "neighbour" in str(caught.value)
    assert "Could not read 3MF geometry" not in str(caught.value)


def test_vertex_budget_does_not_charge_unchanged_neighbours_and_reports_a_safety_limit(monkeypatch):
    import backend.app.services.model_orientation as model_orientation

    # Eight printed vertices on the edited object fit the budget exactly. Its
    # larger, unchanged neighbour still contributes its bounds to the overlap
    # check, but does not consume the edited geometry's processing budget.
    monkeypatch.setattr(model_orientation, "_MAX_EXPANDED_VERTICES", 8)
    monkeypatch.setattr(model_orientation, "_BOUNDS_CHUNK_VERTICES", 8)
    transformed_sizes = []
    original_transform = model_orientation._apply_transform

    def record_transform(vertices, matrix):
        transformed_sizes.append(len(vertices))
        return original_transform(vertices, matrix)

    monkeypatch.setattr(model_orientation, "_apply_transform", record_transform)
    source = _three_mf(
        f"<resources>{_object_mesh('1')}{_object_mesh('2', points=np.tile(_CUBE, (2, 1)))}</resources>"
        f'<build><item objectid="1" transform="{_translation(100, 100)}"/>'
        f'<item objectid="2" transform="{_translation(110, 100)}"/></build>',
        entries={"Metadata/model_settings.config": _plate_settings([(1, [("1", 0), ("2", 0)])])},
    )
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=0, z=90)])
    transformed_sizes.clear()
    validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=0)
    assert transformed_sizes
    assert max(transformed_sizes) == 8, "the unchanged 16-vertex neighbour is streamed in bounded chunks"

    monkeypatch.setattr(model_orientation, "_MAX_EXPANDED_VERTICES", 7)
    with pytest.raises(ModelLayoutError) as caught:
        validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)
    assert "vertex safety limit" in str(caught.value)
    assert "Could not read 3MF geometry" not in str(caught.value)


def test_streamed_neighbour_bounds_are_exact_for_an_asymmetric_affine_transform(monkeypatch):
    import backend.app.services.model_orientation as model_orientation

    monkeypatch.setattr(model_orientation, "_BOUNDS_CHUNK_VERTICES", 8)
    asymmetric = np.array(
        [
            [0, 0, 0],
            [7, 0, 0],
            [2, 9, 1],
            [1, 3, 2],
            [11, 4, 5],
            [-4, 8, 6],
            [5, -7, 3],
            [-8, -3, 1],
            [4, 2, 12],
            [1, 14, -6],
        ],
        dtype=float,
    )
    source = _three_mf(
        f"<resources>{_object_mesh('1')}{_object_mesh('2', points=asymmetric)}</resources>"
        f'<build><item objectid="1" transform="{_translation(100, 100)}"/>'
        '<item objectid="2" transform="0 1 0.2 1 0.25 0 0.5 0 1 15 -20 0"/></build>',
        entries={"Metadata/model_settings.config": _plate_settings([(1, [("1", 0), ("2", 0)])])},
    )
    for target_bed in (None, (0.0, 0.0, 100.0, 100.0)):
        expected = _three_mf_instances(source, None, source_bed_bounds=_BED, target_bed_bounds=target_bed)
        actual = _three_mf_instances(
            source,
            None,
            source_bed_bounds=_BED,
            target_bed_bounds=target_bed,
            edited_instance_indices={0},
        )
        for before, after in zip(expected, actual, strict=True):
            np.testing.assert_allclose(after.low, before.low, atol=1e-12)
            np.testing.assert_allclose(after.high, before.high, atol=1e-12)


def test_cross_class_layout_uses_source_grid_without_target_normalization():
    source_bed = (0.0, 0.0, 256.0, 256.0)
    target_bed = (0.0, 0.0, 350.0, 320.0)
    source = _three_mf(
        f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/>'
        f'<item objectid="1" transform="{_translation(317.2, 10)}"/></build>',
        entries={"Metadata/model_settings.config": _plate_settings([(1, [("1", 0)]), (2, [("1", 1)])])},
    )
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=1, z=180)])

    # A failed forced arrange is retried on the original source grid. The H2D
    # target must not move the grid origin to 420mm or normalize the edit.
    validate_model_layout(
        edited,
        source,
        "objects.3mf",
        bed_bounds=target_bed,
        plate=2,
        source_bed_bounds=source_bed,
    )


def test_same_class_smaller_target_normalizes_the_edited_geometry_not_stale_source():
    source_bed = (0.0, 0.0, 300.0, 300.0)
    target_bed = (0.0, 0.0, 200.0, 200.0)
    source = _one_object(transform=_translation(280, 100))
    edited = apply_object_rotations(
        source,
        "objects.3mf",
        [ObjectRotation(instance_index=0, z=90, translate_x_mm=100)],
    )
    placed = _three_mf_instances(edited, None)[0]
    np.testing.assert_allclose([placed.low[:2], placed.high[:2]], [[379, 101], [383, 103]], atol=1e-9)

    # Ordinary direct validation remains strict: explicit retargeting is what
    # opts into the slicer's larger-to-smaller translate_models normalization.
    with pytest.raises(ModelLayoutError, match="outside the selected-printer bed"):
        _validate(edited, source=source, bed=target_bed)
    _validate(edited, source=source, bed=target_bed, retarget_source_bed=source_bed)

    # The result centres the EDITED (381,102) full-plate AABB on (100,100).
    # Normalizing stale source geometry instead would put the edit at X198..202.
    normalized = _three_mf_instances(
        edited,
        None,
        source_bed_bounds=source_bed,
        target_bed_bounds=target_bed,
    )[0]
    np.testing.assert_allclose([normalized.low, normalized.high], [[98, 99, 0], [102, 101, 2]], atol=1e-9)

    # Supplying source information is not permission to centre arbitrary models
    # when the source and target beds are the same size.
    with pytest.raises(ModelLayoutError, match="outside the selected-printer bed"):
        _validate(source, bed=target_bed, retarget_source_bed=target_bed)


def test_origin_centred_stl_is_normalized_onto_the_target_bed():
    source = trimesh.creation.box(extents=[20, 20, 20]).export(file_type="stl")
    assert isinstance(source, bytes)
    # Raw bounds are -10..10 on X/Y and would fail a naive absolute-coordinate
    # check. Plain-STL centre-on-bed import places them at 40..60 instead.
    validate_model_layout(source, source, "centred.stl", bed_bounds=(0, 0, 100, 100), plate=None)


def test_stl_bed_import_offset_preserves_exact_requested_move_delta():
    source = trimesh.creation.box(extents=[80, 40, 10]).export(file_type="stl")
    assert isinstance(source, bytes)
    offset = stl_bed_import_offset(source, _BED)
    assert offset == (128.0, 128.0, 0.0)
    normalized = apply_object_rotations(
        source, "box.stl", [ObjectRotation(instance_index=0, translate_x_mm=25, translate_y_mm=-15)]
    )
    normalized = apply_object_rotations(
        normalized, "box.stl", [ObjectRotation(instance_index=0, translate_x_mm=128, translate_y_mm=128)]
    )
    mesh = trimesh.load(BytesIO(normalized), file_type="stl", force="mesh", process=False)
    assert isinstance(mesh, trimesh.Trimesh)
    np.testing.assert_allclose((mesh.bounds[0] + mesh.bounds[1]) / 2, [153, 113, 0], atol=1e-9)


def test_rotation_only_stl_validation_uses_its_actual_edited_centre():
    source = trimesh.Trimesh(
        vertices=np.array([[0, 0, 0], [2, 0, 0], [0, 4, 0], [0, 0, 2]], dtype=float),
        faces=np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]]),
        process=False,
    ).export(file_type="stl")
    assert isinstance(source, bytes)
    edited = apply_object_rotations(source, "asymmetric.stl", [ObjectRotation(instance_index=0, z=45)])
    mesh = trimesh.load(BytesIO(edited), file_type="stl", force="mesh", process=False)
    assert isinstance(mesh, trimesh.Trimesh)
    span_x, span_y = (mesh.bounds[1] - mesh.bounds[0])[:2]
    assert span_x == pytest.approx(4.242640687, abs=1e-6)
    assert span_y == pytest.approx(2.828427125, abs=1e-6)
    validate_model_layout(edited, source, "asymmetric.stl", bed_bounds=(0.0, 0.0, span_x, span_y), plate=None)
    # The ordinary CLI centres the rotated triangle's edited bounds, so it fits
    # this exact bed. Baking in the source centre too would incorrectly reject it.
    with pytest.raises(ModelLayoutError, match="outside the selected-printer bed"):
        validate_model_layout(
            edited,
            source,
            "asymmetric.stl",
            bed_bounds=(0.0, 0.0, span_x, span_y),
            plate=None,
            stl_import_normalized=True,
        )


def test_stl_manual_translation_survives_import_centering_and_can_fail():
    source = trimesh.creation.box(extents=[20, 20, 20]).export(file_type="stl")
    assert isinstance(source, bytes)
    placed = apply_object_rotations(
        source,
        "centred.stl",
        [ObjectRotation(instance_index=0, translate_x_mm=60)],
    )

    with pytest.raises(ModelLayoutError) as caught:
        validate_model_layout(
            placed, source, "centred.stl", bed_bounds=(0, 0, 100, 100), plate=None, stl_import_normalized=True
        )
    message = str(caught.value)
    assert "Plate 1: object #1" in message
    assert "X=100.000..120.000 mm" in message
    assert "enable Auto arrange" in message


# Bambu Studio's CLI output before #3898: a list value with its quotes unescaped.
_UNESCAPED_MODEL_SETTINGS = b"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="1">
    <metadata key="name" value="a.stl"/>
    <metadata key="compatible_printers" value=""Bambu Lab H3C 0.4 nozzle""/>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <model_instance>
      <metadata key="object_id" value="1"/>
      <metadata key="instance_id" value="0"/>
    </model_instance>
  </plate>
</config>
"""


def test_a_file_bambuddy_sliced_before_3898_can_be_edited_and_checked():
    # The slice path repairs this config before the CLI sees it; the editor
    # reads it before that, so it repairs it too (#3978 round 4).
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources>"
        f'<build><item objectid="1" transform="{_translation(100, 100)}"/></build>',
        entries={"Metadata/model_settings.config": _UNESCAPED_MODEL_SETTINGS},
    )
    edited = apply_object_rotations(source, "objects.3mf", [ObjectRotation(instance_index=0, translate_x_mm=5)])
    validate_model_layout(edited, source, "objects.3mf", bed_bounds=_BED, plate=1)
