"""Per-instance model orientation before slicer dispatch."""

from __future__ import annotations

import math
import zipfile
from io import BytesIO

import numpy as np
import pytest
import trimesh
from defusedxml import ElementTree as ET

import backend.app.services.model_orientation as model_orientation
from backend.app.schemas.slicer import ObjectRotation
from backend.app.services.model_orientation import ObjectRotationError, apply_object_rotations

_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
_PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"

_CUBE = np.array(
    [
        [0, 0, 0],
        [2, 0, 0],
        [2, 4, 0],
        [0, 4, 0],
        [0, 0, 2],
        [2, 0, 2],
        [2, 4, 2],
        [0, 4, 2],
    ],
    dtype=float,
)


def _object_mesh(object_id: str, *, points: np.ndarray = _CUBE) -> str:
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in points)
    return (
        f'<object id="{object_id}" type="model"><mesh><vertices>{vertices}</vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
    )


def _three_mf(
    model: str,
    *,
    entries: dict[str, bytes] | None = None,
) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "3D/3dmodel.model",
            f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{_CORE}" '
            f'xmlns:p="{_PRODUCTION}">{model}</model>',
        )
        for name, data in (entries or {}).items():
            archive.writestr(name, data)
    return out.getvalue()


def _build_items(source: bytes) -> list[ET.Element]:
    with zipfile.ZipFile(BytesIO(source)) as archive:
        root = ET.fromstring(archive.read("3D/3dmodel.model"))
    build = next(element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "build")
    return [element for element in build if element.tag.rsplit("}", 1)[-1] == "item"]


def _matrix(item: ET.Element) -> np.ndarray:
    values = [float(value) for value in (item.get("transform") or "").split()]
    if not values:
        return np.eye(4)
    return np.array(
        [
            [values[0], values[3], values[6], values[9]],
            [values[1], values[4], values[7], values[10]],
            [values[2], values[5], values[8], values[11]],
            [0, 0, 0, 1],
        ]
    )


def _transform(points: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    return points @ matrix[:3, :3].T + matrix[:3, 3]


def test_empty_edits_are_an_exact_passthrough():
    source = _three_mf("<resources/><build/>")
    assert apply_object_rotations(source, "cube.3mf", []) is source
    assert apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=99)]) is source


def test_rotates_one_build_item_but_not_its_shared_mesh_sibling():
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources>"
        '<build><item objectid="1"/><item objectid="1" transform="1 0 0 0 1 0 0 0 1 50 20 0"/></build>'
    )

    result = apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=0, x=90)])
    items = _build_items(result)

    first = _transform(_CUBE, _matrix(items[0]))
    second = _transform(_CUBE, _matrix(items[1]))
    np.testing.assert_allclose(first.min(axis=0), [0, 1, 0], atol=1e-9)
    np.testing.assert_allclose(first.max(axis=0), [2, 3, 4], atol=1e-9)
    np.testing.assert_allclose(second.min(axis=0), [50, 20, 0], atol=1e-9)
    np.testing.assert_allclose(second.max(axis=0), [52, 24, 2], atol=1e-9)


def test_composes_with_source_transform_and_preserves_minimum_z():
    lifted = _CUBE + np.array([0, 0, 10])
    source = _three_mf(
        f"<resources>{_object_mesh('1', points=lifted)}</resources>"
        '<build><item objectid="1" transform="2 0 0 0 3 0 0 0 1 10 20 30"/></build>'
    )
    result = apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=0, y=90)])
    points = _transform(lifted, _matrix(_build_items(result)[0]))

    original_matrix = np.diag([2.0, 3.0, 1.0, 1.0])
    original_matrix[:3, 3] = [10, 20, 30]
    original = _transform(lifted, original_matrix)
    np.testing.assert_allclose(points.min(axis=0)[2], original.min(axis=0)[2], atol=1e-9)
    np.testing.assert_allclose(points.mean(axis=0)[:2], original.mean(axis=0)[:2], atol=1e-9)


@pytest.mark.parametrize(
    ("rotation", "expected_min", "expected_size"),
    [
        (ObjectRotation(instance_index=0, x=90), [0, 1, 0], [2, 2, 4]),
        (ObjectRotation(instance_index=0, y=90), [0, 0, 0], [2, 4, 2]),
        (ObjectRotation(instance_index=0, z=90), [-1, 1, 0], [4, 2, 2]),
        (ObjectRotation(instance_index=0, x=360), [0, 0, 0], [2, 4, 2]),
    ],
)
def test_axis_rotation_bounds(rotation: ObjectRotation, expected_min: list[float], expected_size: list[float]):
    source = _three_mf(f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>')
    result = apply_object_rotations(source, "cube.3mf", [rotation])
    points = _transform(_CUBE, _matrix(_build_items(result)[0]))
    np.testing.assert_allclose(points.min(axis=0), expected_min, atol=1e-9)
    np.testing.assert_allclose(np.ptp(points, axis=0), expected_size, atol=1e-9)


def test_follows_external_components_and_preserves_other_zip_entries():
    config = b"designer settings must survive byte for byte"
    part = _three_mf(_object_mesh("7"))
    with zipfile.ZipFile(BytesIO(part)) as archive:
        part_model = archive.read("3D/3dmodel.model")
    main = (
        '<resources><object id="1" type="model"><components>'
        '<component objectid="7" p:path="/3D/Objects/part.model" transform="1 0 0 0 1 0 0 0 1 4 0 0"/>'
        '</components></object></resources><build><item objectid="1"/></build>'
    )
    source = _three_mf(
        main,
        entries={"3D/Objects/part.model": part_model, "Metadata/project_settings.config": config},
    )

    result = apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=0, z=90)])
    items = _build_items(result)
    points = _transform(_CUBE + np.array([4, 0, 0]), _matrix(items[0]))
    np.testing.assert_allclose(np.ptp(points, axis=0), [4, 2, 2], atol=1e-9)
    with zipfile.ZipFile(BytesIO(result)) as archive:
        assert archive.read("Metadata/project_settings.config") == config
        assert archive.read("3D/Objects/part.model") == part_model


def test_combined_angles_follow_x_then_y_then_z_order():
    source = _three_mf(f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>')
    result = apply_object_rotations(
        source,
        "cube.3mf",
        [ObjectRotation(instance_index=0, x=30, y=45, z=60)],
    )

    x, y, z = map(math.radians, (30, 45, 60))
    rx = np.array([[1, 0, 0], [0, math.cos(x), -math.sin(x)], [0, math.sin(x), math.cos(x)]])
    ry = np.array([[math.cos(y), 0, math.sin(y)], [0, 1, 0], [-math.sin(y), 0, math.cos(y)]])
    rz = np.array([[math.cos(z), -math.sin(z), 0], [math.sin(z), math.cos(z), 0], [0, 0, 1]])
    np.testing.assert_allclose(_matrix(_build_items(result)[0])[:3, :3], rz @ ry @ rx, atol=1e-9)


def test_external_build_item_and_unedited_xml_bytes_survive():
    part = _three_mf(_object_mesh("7"))
    with zipfile.ZipFile(BytesIO(part)) as archive:
        part_model = archive.read("3D/3dmodel.model")
    source = _three_mf(
        "<!--keep this extension/comment byte for byte--><resources/>"
        '<build><item objectid="7" p:path="/3D/Objects/part.model"/></build>',
        entries={"3D/Objects/part.model": part_model},
    )
    result = apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=0, y=90)])
    with zipfile.ZipFile(BytesIO(result)) as archive:
        model = archive.read("3D/3dmodel.model")
        assert b"<!--keep this extension/comment byte for byte-->" in model
        assert archive.read("3D/Objects/part.model") == part_model
    assert _build_items(result)


def test_rotation_preserves_an_existing_mirror():
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources>"
        '<build><item objectid="1" transform="-1 0 0 0 2 0 0 0 3 0 0 0"/></build>'
    )
    result = apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=0, z=45)])
    matrix = _matrix(_build_items(result)[0])
    assert np.linalg.det(matrix[:3, :3]) < 0


def test_malformed_model_xml_is_a_caller_error_not_an_internal_exception():
    source = _three_mf("<model><unclosed>")
    with pytest.raises(ObjectRotationError, match="Could not read 3MF model document"):
        apply_object_rotations(source, "broken.3mf", [ObjectRotation(instance_index=0, x=90)])


def test_shared_component_dag_hits_placement_budget_instead_of_expanding_forever(monkeypatch):
    monkeypatch.setattr(model_orientation, "_MAX_PLACEMENTS", 16)
    objects = [_object_mesh("0")]
    for object_id in range(1, 6):
        child = object_id - 1
        objects.append(
            f'<object id="{object_id}" type="model"><components>'
            f'<component objectid="{child}"/><component objectid="{child}"/>'
            "</components></object>"
        )
    source = _three_mf(f'<resources>{"".join(objects)}</resources><build><item objectid="5"/></build>')
    with pytest.raises(ObjectRotationError, match="placement safety limit"):
        apply_object_rotations(source, "shared.3mf", [ObjectRotation(instance_index=0, z=45)])


def test_expanded_vertex_budget_covers_direct_meshes(monkeypatch):
    monkeypatch.setattr(model_orientation, "_MAX_EXPANDED_VERTICES", 4)
    source = _three_mf(f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>')
    with pytest.raises(ObjectRotationError, match="vertex safety limit"):
        apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=0, z=45)])


def test_unknown_instance_fails_instead_of_slicing_the_wrong_object():
    source = _three_mf(f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>')
    with pytest.raises(ObjectRotationError, match="does not exist"):
        apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=1, x=90)])


def test_stl_rotation_uses_the_single_instance_contract():
    mesh = trimesh.creation.box(extents=[2, 4, 6])
    mesh.apply_translation([1, 2, 3])
    exported = mesh.export(file_type="stl")
    source = bytearray(exported)
    source[:8] = b"MYHEADER"
    source[84 + 48 : 84 + 50] = b"\x37\x42"
    facet_attribute = source[84 + 48 : 84 + 50]
    result = apply_object_rotations(bytes(source), "cube.stl", [ObjectRotation(instance_index=0, x=90)])
    assert result[:80] == source[:80]
    assert result[84 + 48 : 84 + 50] == facet_attribute
    rotated = trimesh.load(BytesIO(result), file_type="stl", force="mesh")

    assert rotated.bounds[0, 2] == pytest.approx(mesh.bounds[0, 2], abs=1e-6)
    np.testing.assert_allclose(rotated.centroid[:2], mesh.centroid[:2], atol=1e-6)
    np.testing.assert_allclose(np.ptp(rotated.vertices, axis=0), [2, 6, 4], atol=1e-6)
    with pytest.raises(ObjectRotationError, match="index 0"):
        apply_object_rotations(source, "cube.stl", [ObjectRotation(instance_index=1, x=90)])


def test_ascii_stl_rotation_stays_ascii():
    from trimesh.exchange.stl import export_stl_ascii

    mesh = trimesh.creation.box(extents=[2, 4, 6])
    source = export_stl_ascii(mesh)
    if isinstance(source, str):
        source = source.encode("ascii")
    result = apply_object_rotations(source, "cube.stl", [ObjectRotation(instance_index=0, y=90)])
    assert result.startswith(b"solid ")
    rotated = trimesh.load(BytesIO(result), file_type="stl", force="mesh")
    np.testing.assert_allclose(np.ptp(rotated.vertices, axis=0), [6, 4, 2], atol=1e-6)
