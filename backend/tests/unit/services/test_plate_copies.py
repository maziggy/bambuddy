"""Unit tests for repeating a plate of a 3MF (copies in the Slice dialog, #3865)."""

import io
import re
import zipfile

import pytest

from backend.app.services.plate_copies import MAX_PLATE_ITEMS, PlateCopiesError, repeat_plate
from backend.tests._fixtures.painted_cube_3355 import CUBE_PAINT_COLORS
from backend.tests._fixtures.project_3mf import make_project_3mf

MODEL = "3D/3dmodel.model"
SETTINGS = "Metadata/model_settings.config"


def _files(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {name: z.read(name) for name in z.namelist()}


def _items(data: bytes) -> list[tuple[str, str]]:
    """(object id, transform) of every build item, in order."""
    model = _files(data)[MODEL].decode()
    build = model[model.index("<build") :]
    return re.findall(r'<item objectid="(\d+)"[^>]*transform="([^"]*)"', build)


def _plates(data: bytes) -> dict[str, list[tuple[str, int]]]:
    """plate id -> the (object id, instance index) pairs on it."""
    settings = _files(data)[SETTINGS].decode()
    out = {}
    for plate in re.findall(r"<plate>.*?</plate>", settings, re.S):
        pid = re.search(r'key="plater_id" value="(\d+)"', plate).group(1)
        out[pid] = [
            (o, int(i))
            for o, i in re.findall(
                r'key="object_id" value="(\d+)"/>\s*<metadata key="instance_id" value="(\d+)"', plate
            )
        ]
    return out


def _object_settings(data: bytes) -> list[str]:
    return re.findall(r"<object id=.*?</object>", _files(data)[SETTINGS].decode(), re.S)


def _two_plates() -> bytes:
    """Plate 1: a body. Plate 2: two eyes (one object placed twice) and a hat."""
    return make_project_3mf(
        [
            {"id": 2, "name": "Body.stl", "items": [(120, 120)]},
            {"id": 4, "name": "Eye.stl", "items": [(400, 100), (420, 100)]},
            {"id": 6, "name": "Hat.stl", "items": [(440, 100)]},
        ],
        [[(2, 0)], [(4, 0), (4, 1), (6, 0)]],
    )


def test_a_painted_object_is_repeated_without_touching_its_mesh():
    source = make_project_3mf(
        [{"id": 2, "name": "Cube.stl", "items": [(100, 100)], "paint": CUBE_PAINT_COLORS}], [[(2, 0)]]
    )
    assert b"paint_color=" in _files(source)["3D/Objects/object_2.model"]

    result = repeat_plate(source, 1, 3)

    before, after = _files(source), _files(result)
    # Every copy is one more item pointing at the painted object: the paint is
    # in its mesh, which is the same bytes, once.
    assert _items(result) == [("2", "1 0 0 0 1 0 0 0 1 100 100 0")] * 3
    assert after["3D/Objects/object_2.model"] == before["3D/Objects/object_2.model"]
    assert set(after) == set(before)
    assert _plates(result) == {"1": [("2", 0), ("2", 1), ("2", 2)]}


def test_modifiers_and_per_object_settings_come_with_every_copy():
    source = make_project_3mf(
        [
            {
                "id": 2,
                "name": "Bracket.stl",
                "items": [(100, 100)],
                "volumes": ["modifier_part", "negative_part"],
                "settings": {"wall_loops": "5", "brim_type": "outer_only"},
            }
        ],
        [[(2, 0)]],
    )

    result = repeat_plate(source, 1, 4)

    before, after = _files(source), _files(result)
    assert [oid for oid, _ in _items(result)] == ["2"] * 4
    # The object, with its modifier and negative part, is defined once; so are
    # its settings, which every instance of it shares.
    model = after[MODEL].decode()
    assert model[: model.index("<build")] == before[MODEL].decode()[: before[MODEL].decode().index("<build")]
    assert _object_settings(result) == _object_settings(source)
    assert 'subtype="modifier_part"' in _object_settings(result)[0]
    assert 'key="wall_loops" value="5"' in _object_settings(result)[0]
    for name in ("3D/Objects/object_2_1.model", "3D/Objects/object_2_2.model", "3D/_rels/3dmodel.model.rels"):
        assert after[name] == before[name]


def test_only_the_chosen_plate_of_a_multi_plate_source_is_repeated():
    source = _two_plates()

    result = repeat_plate(source, 2, 3)

    plates = _plates(result)
    assert plates["1"] == [("2", 0)]
    assert plates["2"] == [("4", 0), ("4", 1), ("6", 0), ("4", 2), ("4", 3), ("6", 1), ("4", 4), ("4", 5), ("6", 2)]
    items = _items(result)
    # The source's items keep their place, so the instance indexes of both
    # plates still point at them; the copies follow.
    assert items[:4] == _items(source)
    assert [oid for oid, _ in items[4:]] == ["4", "4", "6", "4", "4", "6"]
    # A copy stands where the item it repeats stands.
    transforms = {oid: [t for o, t in items if o == oid] for oid in ("4", "6")}
    assert transforms["4"][0::2] == [transforms["4"][0]] * 3
    assert transforms["4"][1::2] == [transforms["4"][1]] * 3
    assert transforms["6"] == [transforms["6"][0]] * 3


def test_every_instance_index_points_at_an_item_and_ids_stay_unique():
    result = repeat_plate(_two_plates(), 2, 5)

    count: dict[str, int] = {}
    for oid, _ in _items(result):
        count[oid] = count.get(oid, 0) + 1
    seen = [pair for pairs in _plates(result).values() for pair in pairs]
    assert len(seen) == len(set(seen)) == sum(count.values())
    assert all(index < count[oid] for oid, index in seen)

    files = _files(result)
    identify = re.findall(r'key="identify_id" value="(\d+)"', files[SETTINGS].decode())
    assert len(identify) == len(set(identify)) == len(seen)
    uuids = re.findall(r'<item [^>]*p:UUID="([^"]+)"', files[MODEL].decode())
    assert len(uuids) == len(set(uuids)) == len(seen)


def test_an_object_shared_by_two_plates_keeps_the_other_plates_instance():
    source = make_project_3mf([{"id": 2, "name": "Clip.stl", "items": [(100, 100), (400, 100)]}], [[(2, 0)], [(2, 1)]])

    result = repeat_plate(source, 1, 3)

    assert _plates(result) == {"1": [("2", 0), ("2", 2), ("2", 3)], "2": [("2", 1)]}
    transforms = [t for _, t in _items(result)]
    assert transforms == [transforms[0], transforms[1], transforms[0], transforms[0]]


def test_a_plate_instance_with_no_build_item_is_not_copied():
    # Plate 1 lists a second instance of the clip and an object with no item at
    # all; neither has a build item behind it, so only the one clip is repeated.
    source = make_project_3mf([{"id": 2, "name": "Clip.stl", "items": [(100, 100)]}], [[(2, 0), (2, 1), (9, 0)]])

    result = repeat_plate(source, 1, 3)

    assert [oid for oid, _ in _items(result)] == ["2", "2", "2"]


def test_one_copy_is_the_file_itself():
    source = _two_plates()
    assert repeat_plate(source, 2, 1) is source


def test_a_3mf_without_plates_is_one_plate_with_every_item():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(
            MODEL,
            '<model><resources><object id="1"><mesh/></object><object id="2"><mesh/></object></resources>'
            '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
            '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 30 0 0"/></build></model>',
        )
    source = out.getvalue()

    assert [oid for oid, _ in _items(repeat_plate(source, 1, 3))] == ["1", "2"] * 3
    with pytest.raises(PlateCopiesError, match=r"no plate 2 in this file \(plates: 1\)"):
        repeat_plate(source, 2, 3)


def test_a_missing_plate_lists_the_plates():
    with pytest.raises(PlateCopiesError, match=r"no plate 7 in this file \(plates: 1, 2\)"):
        repeat_plate(_two_plates(), 7, 2)


def test_an_empty_plate_has_nothing_to_copy():
    source = make_project_3mf([{"id": 2, "name": "Body.stl", "items": [(100, 100)]}], [[(2, 0)], []])
    with pytest.raises(PlateCopiesError, match="plate 2 is empty"):
        repeat_plate(source, 2, 2)


def test_more_objects_than_a_plate_takes_are_refused():
    source = make_project_3mf(
        [{"id": 2, "name": "Pin.stl", "items": [(10 * i, 0) for i in range(9)]}], [[(2, i) for i in range(9)]]
    )
    with pytest.raises(PlateCopiesError, match=rf"are 450 objects on one plate, at most {MAX_PLATE_ITEMS}"):
        repeat_plate(source, 1, 50)


@pytest.mark.parametrize("copies", [0, -1, 101])
def test_copies_out_of_range_are_refused(copies):
    with pytest.raises(PlateCopiesError, match="between 1 and 100"):
        repeat_plate(_two_plates(), 1, copies)


def test_not_a_3mf_is_refused():
    with pytest.raises(PlateCopiesError, match="need a 3MF file"):
        repeat_plate(b"solid cube\nendsolid\n", 1, 2)
