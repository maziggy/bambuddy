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
    unit: str = "millimeter",
) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "3D/3dmodel.model",
            f'<?xml version="1.0" encoding="UTF-8"?><model unit="{unit}" xmlns="{_CORE}" '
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


def _assembly_with_nonprinted_parts(*, root_transform: str | None = None, component_type: str = "model") -> bytes:
    """One root, two printed placements, and misleading auxiliary geometry."""
    transform_attribute = f' transform="{root_transform}"' if root_transform is not None else ""
    normal = _object_mesh("11", points=_CUBE + np.array([0, 0, 10]))
    modifier = _object_mesh("20", points=_CUBE + np.array([-100, -100, -100])).replace(
        'type="model"', f'type="{component_type}"', 1
    )
    negative = _object_mesh("21", points=_CUBE + np.array([-50, -50, -200])).replace(
        'type="model"', f'type="{component_type}"', 1
    )
    root = (
        '<object id="10" type="model"><components>'
        '<component objectid="11"/><component objectid="11" transform="1 0 0 0 1 0 0 0 1 10 0 0"/>'
        '<component objectid="20"/><component objectid="21"/>'
        "</components></object>"
    )
    settings = (
        b'<config><object id="10"><metadata key="name" value="ordinary printed assembly"/>'
        b'<part id="11" subtype="normal_part"/><part id="20" subtype="modifier_part"/>'
        b'<part id="21" subtype="negative_part"/></object>'
        b'<plate><metadata key="plater_id" value="1"/><model_instance>'
        b'<metadata key="object_id" value="10"/><metadata key="instance_id" value="0"/>'
        b"</model_instance></plate></config>"
    )
    return _three_mf(
        f"<resources>{root}{normal}{modifier}{negative}</resources>"
        f'<build><item objectid="10"{transform_attribute}/></build>',
        entries={"Metadata/model_settings.config": settings},
    )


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


def test_rotates_only_build_items_and_preserves_assemble_metadata():
    metadata = (
        b'<config><assemble><assemble_item object_id="1" instance_id="0" '
        b'transform="1 0 0 0 1 0 0 0 1 120 120 0"/></assemble></config>'
    )
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources>"
        '<!-- <item objectid="1" transform="9 9 9 9 9 9 9 9 9 9 9 9"/> -->'
        '<build><item objectid="1"/></build>',
        entries={"Metadata/model_settings.config": metadata},
    )
    result = apply_object_rotations(source, "cube.3mf", [ObjectRotation(instance_index=0, z=90)])
    with zipfile.ZipFile(BytesIO(result)) as original, zipfile.ZipFile(BytesIO(source)) as untouched:
        assert b'<item objectid="1" transform="' in original.read("3D/3dmodel.model")
        assert original.read("Metadata/model_settings.config") == metadata
        assert b"9 9 9 9 9 9 9 9 9 9 9 9" in original.read("3D/3dmodel.model")
        for name in untouched.namelist():
            if name != "3D/3dmodel.model":
                assert original.read(name) == untouched.read(name)


def test_prefixed_build_comments_and_extension_subtree_survive():
    source = _three_mf(f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>')
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(source)) as original, zipfile.ZipFile(out, "w") as target:
        for info in original.infolist():
            data = original.read(info)
            if info.filename == "3D/3dmodel.model":
                data = data.replace(b"<model unit=", f'<model xmlns:m="{_CORE}" unit='.encode())
                data = data.replace(
                    b'<build><item objectid="1"/></build>',
                    b'<m:build><m:item objectid="1"><m:meta><m:value>KEEP</m:value>'
                    b'<![CDATA[</build><item objectid="not-an-item">]]></m:meta></m:item></m:build>'
                    b"<!-- trailing </build> is just a comment -->",
                )
            target.writestr(info, data)
    result = apply_object_rotations(out.getvalue(), "prefixed.3mf", [ObjectRotation(instance_index=0, z=45)])
    with zipfile.ZipFile(BytesIO(result)) as archive:
        model = archive.read("3D/3dmodel.model")
    assert model.endswith(b"<!-- trailing </build> is just a comment --></model>")
    assert len(_build_items(result)) == 1
    root = ET.fromstring(model)
    assert root.find(f".//{{{_CORE}}}meta/{{{_CORE}}}value").text == "KEEP"
    assert root.find(f".//{{{_CORE}}}meta/{{{_CORE}}}value").tail == '</build><item objectid="not-an-item">'


def test_latin1_build_metadata_keeps_its_original_encoding():
    out = BytesIO()
    model = (
        '<?xml version="1.0" encoding="ISO-8859-1"?>'
        f'<model xmlns="{_CORE}" unit="millimeter"><resources>{_object_mesh("1")}</resources>'
        '<build><item objectid="1" partnumber="café"/></build></model>'
    ).encode("iso-8859-1")
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("3D/3dmodel.model", model)
    result = apply_object_rotations(out.getvalue(), "latin1.3mf", [ObjectRotation(instance_index=0, z=45)])
    with zipfile.ZipFile(BytesIO(result)) as archive:
        edited = archive.read("3D/3dmodel.model")
    assert b'encoding="ISO-8859-1"' in edited
    assert ET.fromstring(edited).find(f".//{{{_CORE}}}item").get("partnumber") == "café"


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be"])
def test_utf16_model_is_rejected_instead_of_corrupting_the_package(encoding: str):
    source = _three_mf(f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>')
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(source)) as original, zipfile.ZipFile(out, "w") as target:
        for info in original.infolist():
            data = original.read(info)
            if info.filename == "3D/3dmodel.model":
                data = data.decode("utf-8").replace('encoding="UTF-8"', f'encoding="{encoding}"').encode(encoding)
            target.writestr(info, data)
    with pytest.raises(ObjectRotationError, match="UTF-16|UTF-32"):
        apply_object_rotations(out.getvalue(), "utf16.3mf", [ObjectRotation(instance_index=0, z=90)])


def test_mismatched_build_items_are_rejected_instead_of_retargeted():
    source = _three_mf(
        f'<resources>{_object_mesh("1")}{_object_mesh("99")}<note><item objectid="99"/></note></resources>'
        '<build><item objectid="1"/></build>'
    )
    with pytest.raises(ObjectRotationError, match="build list|build items"):
        apply_object_rotations(source, "nested-items.3mf", [ObjectRotation(instance_index=0, z=90)])
    source = _three_mf(f"<resources>{_object_mesh('1')}</resources><build><item/></build>")
    with pytest.raises(ObjectRotationError, match="build list|build items"):
        apply_object_rotations(source, "missing-id.3mf", [ObjectRotation(instance_index=0, z=90)])


def test_rejects_an_already_sliced_3mf_instead_of_ignoring_gcode():
    source = _three_mf(
        f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>',
        entries={"Metadata/plate_1.gcode": b"; already sliced\nG1 X0 Y0\n"},
    )
    with pytest.raises(ObjectRotationError, match="already contains G-code"):
        apply_object_rotations(source, "already-sliced.3mf", [ObjectRotation(instance_index=0, z=90)])


def test_translation_moves_one_instance_without_touching_its_sibling_or_bed_height():
    source = _three_mf(
        f"<resources>{_object_mesh('1')}</resources>"
        '<build><item objectid="1"/><item objectid="1" transform="1 0 0 0 1 0 0 0 1 50 20 0"/></build>'
    )
    result = apply_object_rotations(
        source,
        "cube.3mf",
        [ObjectRotation(instance_index=0, translate_x_mm=12.5, translate_y_mm=-8)],
    )
    items = _build_items(result)
    moved = _transform(_CUBE, _matrix(items[0]))
    untouched = _transform(_CUBE, _matrix(items[1]))
    np.testing.assert_allclose(moved.min(axis=0), [12.5, -8, 0], atol=1e-9)
    np.testing.assert_allclose(untouched.min(axis=0), [50, 20, 0], atol=1e-9)


@pytest.mark.parametrize(("unit", "expected"), [("micron", [12000, -4000]), ("centimeter", [1.2, -0.4])])
def test_translations_are_millimetres_regardless_of_document_units(unit: str, expected: list[float]):
    source = _three_mf(
        f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>',
        unit=unit,
    )
    result = apply_object_rotations(
        source,
        "cube.3mf",
        [ObjectRotation(instance_index=0, translate_x_mm=12, translate_y_mm=-4)],
    )
    moved = _transform(_CUBE, _matrix(_build_items(result)[0]))
    np.testing.assert_allclose(moved.min(axis=0)[:2], expected, atol=1e-9)


def test_rotation_and_translation_compose_with_the_same_center():
    source = _three_mf(f'<resources>{_object_mesh("1")}</resources><build><item objectid="1"/></build>')
    result = apply_object_rotations(
        source,
        "cube.3mf",
        [ObjectRotation(instance_index=0, z=90, translate_x_mm=10, translate_y_mm=20)],
    )
    points = _transform(_CUBE, _matrix(_build_items(result)[0]))
    np.testing.assert_allclose(points.min(axis=0), [9, 21, 0], atol=1e-9)
    np.testing.assert_allclose(points.max(axis=0), [13, 23, 2], atol=1e-9)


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


@pytest.mark.parametrize("component_type", ["model", "other"])
def test_nonprinted_parts_do_not_change_pivot_or_minimum_z(component_type: str):
    # The root already has Rz(90). Both duplicated normal placements must count;
    # modifier/negative meshes reach far below and to the left of them but play
    # no role in pivot selection or minimum-Z repair.
    root_z90 = "0 1 0 -1 0 0 0 0 1 0 0 0"
    source = _assembly_with_nonprinted_parts(root_transform=root_z90, component_type=component_type)
    result = apply_object_rotations(source, "assembly.3mf", [ObjectRotation(instance_index=0, x=90)])

    build_matrix = _matrix(_build_items(result)[0])
    normal = _CUBE + np.array([0, 0, 10])
    first = _transform(normal, build_matrix)
    second_component = np.eye(4)
    second_component[0, 3] = 10
    second = _transform(normal, build_matrix @ second_component)
    printed = np.concatenate([first, second])

    np.testing.assert_allclose(printed.min(axis=0), [-4, 5, 10], atol=1e-9)
    np.testing.assert_allclose(printed.max(axis=0), [0, 7, 22], atol=1e-9)
    assert printed[:, 2].min() >= 0
    np.testing.assert_allclose(printed[:, :2].mean(axis=0), [-2, 6], atol=1e-9)

    with zipfile.ZipFile(BytesIO(source)) as original, zipfile.ZipFile(BytesIO(result)) as edited:
        assert edited.read("Metadata/model_settings.config") == original.read("Metadata/model_settings.config")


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


def test_stl_translations_preserve_bed_height_and_existing_normals():
    mesh = trimesh.creation.box(extents=[2, 4, 6])
    source = mesh.export(file_type="stl")
    result = apply_object_rotations(
        source,
        "cube.stl",
        [ObjectRotation(instance_index=0, translate_x_mm=12, translate_y_mm=-4)],
    )
    rotated = trimesh.load(BytesIO(result), file_type="stl", force="mesh", process=False)
    np.testing.assert_allclose(rotated.bounds[0], mesh.bounds[0] + [12, -4, 0], atol=1e-6)
    np.testing.assert_allclose(rotated.bounds[1], mesh.bounds[1] + [12, -4, 0], atol=1e-6)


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
