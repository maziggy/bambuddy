"""Small Bambu-style project 3MFs, built the way Bambu Studio writes them.

Top-level objects in ``3D/3dmodel.model`` are assemblies whose meshes live in
``3D/Objects/*.model`` (production extension); plates and per-object settings
live in ``Metadata/model_settings.config``.
"""

import io
import zipfile

NS = (
    'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
    'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
    'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p"'
)
MODEL_REL = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"

_TRIANGLES = [
    (0, 2, 1),
    (1, 2, 3),
    (4, 5, 6),
    (5, 7, 6),
    (0, 1, 4),
    (1, 5, 4),
    (2, 6, 3),
    (3, 6, 7),
    (0, 4, 2),
    (2, 4, 6),
    (1, 3, 5),
    (3, 7, 5),
]


def box_mesh_model(object_id: int, paint: list[str] | None = None) -> str:
    """A sub-model file with one 10 mm cube; ``paint`` is a ``paint_color`` per triangle ("" for none)."""
    verts = [(x, y, z) for z in (0, 10) for y in (0, 10) for x in (0, 10)]
    v = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}"'
        + (f' paint_color="{paint[i]}"' if paint and i < len(paint) and paint[i] else "")
        + "/>"
        for i, (a, b, c) in enumerate(_TRIANGLES)
    )
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" {NS}>\n <resources>\n'
        f'  <object id="{object_id}" p:UUID="0000{object_id:04x}-81cb-4c03-9d28-80fed5dfa1dc" type="model">'
        f"<mesh><vertices>{v}</vertices><triangles>{t}</triangles></mesh></object>\n"
        " </resources>\n <build/>\n</model>\n"
    )


def make_project_3mf(parts: list[dict], plates: list[list[tuple[int, int]]]) -> bytes:
    """A project 3MF.

    parts: ``{id, name, items: [(x, y), ...], paint: [...], volumes: [subtype, ...],
    settings: {key: value}}``. ``items`` are the object's build items, one per
    position; ``volumes`` are extra components of the object (``modifier_part``,
    ``negative_part``...), each in its own mesh file; ``settings`` are per-object
    process settings. plates: per plate, the (object id, instance index) pairs
    on it, the index counting that object's build items.
    """
    resources, items, settings_objects, rels, files = [], [], [], [], {}
    n = 0
    for part in parts:
        oid, mesh_id = part["id"], part["id"] - 1
        path = f"3D/Objects/object_{oid}.model"
        files[path] = box_mesh_model(mesh_id, part.get("paint"))
        components = [f'<component p:path="/{path}" objectid="{mesh_id}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>']
        rels.append(f' <Relationship Target="/{path}" Id="rel-{oid}" Type="{MODEL_REL}"/>')
        volume_parts = ""
        for k, subtype in enumerate(part.get("volumes", []), start=1):
            vid = 1000 * oid + k
            vpath = f"3D/Objects/object_{oid}_{k}.model"
            files[vpath] = box_mesh_model(vid)
            components.append(f'<component p:path="/{vpath}" objectid="{vid}" transform="1 0 0 0 1 0 0 0 1 2 2 2"/>')
            rels.append(f' <Relationship Target="/{vpath}" Id="rel-{vid}" Type="{MODEL_REL}"/>')
            volume_parts += (
                f'    <part id="{vid}" subtype="{subtype}">\n'
                '      <metadata key="sparse_infill_density" value="80%"/>\n    </part>\n'
            )
        resources.append(
            f'<object id="{oid}" p:UUID="0000{oid:04x}-61cb-4c03-9d28-80fed5dfa1dc" type="model"><components>'
            + "".join(components)
            + "</components></object>"
        )
        for x, y in part["items"]:
            n += 1
            items.append(
                f'<item objectid="{oid}" p:UUID="{n:08x}-b1ec-4553-aec9-835e5b724bb4" '
                f'transform="1 0 0 0 1 0 0 0 1 {x} {y} 0" printable="1"/>'
            )
        own = "".join(f'    <metadata key="{k}" value="{v}"/>\n' for k, v in part.get("settings", {}).items())
        settings_objects.append(
            f'  <object id="{oid}">\n    <metadata key="name" value="{part["name"]}"/>\n'
            f'    <metadata key="extruder" value="1"/>\n{own}'
            f'    <part id="{mesh_id}" subtype="normal_part">\n'
            f'      <metadata key="name" value="{part["name"]}"/>\n    </part>\n' + volume_parts + "  </object>\n"
        )
    plate_xml = []
    for pi, instances in enumerate(plates, start=1):
        body = "".join(
            "    <model_instance>\n"
            f'      <metadata key="object_id" value="{o}"/>\n'
            f'      <metadata key="instance_id" value="{i}"/>\n'
            f'      <metadata key="identify_id" value="{100 * pi + k}"/>\n'
            "    </model_instance>\n"
            for k, (o, i) in enumerate(instances)
        )
        plate_xml.append(
            f'  <plate>\n    <metadata key="plater_id" value="{pi}"/>\n'
            f'    <metadata key="plater_name" value="Plate {pi}"/>\n'
            f'    <metadata key="locked" value="false"/>\n{body}  </plate>\n'
        )
    model = (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" {NS}>\n'
        ' <metadata name="Application">BambuStudio-02.08.02.61</metadata>\n <resources>\n  '
        + "\n  ".join(resources)
        + '\n </resources>\n <build p:UUID="2c7c17d8-22b5-4d84-8835-1976022ea369">\n  '
        + "\n  ".join(items)
        + "\n </build>\n</model>\n"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", model)
        z.writestr(
            "3D/_rels/3dmodel.model.rels",
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            + "\n".join(rels)
            + "\n</Relationships>\n",
        )
        for path, text in files.items():
            z.writestr(path, text)
        z.writestr("Metadata/project_settings.config", '{"filament_colour": ["#FFFFFF", "#C12E1F"]}')
        z.writestr(
            "Metadata/model_settings.config",
            '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
            + "".join(settings_objects)
            + "".join(plate_xml)
            + "</config>\n",
        )
    return out.getvalue()
