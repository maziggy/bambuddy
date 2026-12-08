"""Auto-mapping falls back to the nearest colour, after every slot's good match (#3917).

With no tray within the per-channel tolerance, a slot took the first unused
tray of its type, and that could be the tray a later slot matched exactly. A
file in Bambu PLA Palette colours on an AMS with a CMYK kit (Black and Red
ahead of Magenta and Yellow) got Magenta -> Black, Yellow -> Red and
Black -> Magenta; Bambu Studio maps all of them right.
"""

import pytest

from backend.app.services.print_scheduler import PrintScheduler


@pytest.fixture
def scheduler():
    return PrintScheduler.__new__(PrintScheduler)


def tray(global_tray_id, color, tray_info_idx=""):
    return {
        "global_tray_id": global_tray_id,
        "type": "PLA",
        "color": color,
        "tray_info_idx": tray_info_idx,
        "extruder_id": 0,
        "remain": 100,
    }


def req(slot_id, color, tray_info_idx="", **extra):
    return {"slot_id": slot_id, "type": "PLA", "color": color, "tray_info_idx": tray_info_idx, **extra}


CMYK = [
    tray(0, "000000FF"),  # Black
    tray(1, "FFFFFFFF"),  # White
    tray(2, "0086D6FF"),  # Cyan
    tray(3, "C12E1FFF"),  # Red
    tray(4, "EC008CFF"),  # Magenta
    tray(5, "F4EE2AFF"),  # Yellow
]


def test_bambu_palette_colours_get_their_nearest_trays(scheduler):
    required = [req(1, "#E24585"), req(2, "#FCE300"), req(3, "#000000")]
    assert scheduler._match_filaments_to_slots(required, CMYK) == [4, 5, 0]


def test_a_fallback_never_takes_a_tray_a_later_slot_matches_exactly(scheduler):
    # Black is the grey slot's nearest tray, but the black slot has it exactly.
    mapping = scheduler._match_filaments_to_slots([req(1, "#333333"), req(2, "#000000")], CMYK)
    assert mapping[1] == 0
    assert mapping[0] != 0


def test_the_nearest_of_several_trays_of_the_right_variant(scheduler):
    trays = [tray(0, "00FF00FF", "GFA01"), tray(1, "C12E1FFF", "GFA01"), tray(2, "E24585FF", "GFA00")]
    assert scheduler._match_filaments_to_slots([req(1, "#7A1010", "GFA01")], trays) == [1]


def test_a_type_only_fallback_takes_the_nearest_colour(scheduler):
    assert scheduler._match_filaments_to_slots([req(1, "#E24585")], CMYK) == [4]


def test_a_slot_without_a_tray_of_its_type_stays_unmapped(scheduler):
    petg = {"slot_id": 1, "type": "PETG", "color": "#000000", "tray_info_idx": ""}
    assert scheduler._match_filaments_to_slots([petg, req(2, "#000000")], CMYK) == [-1, 0]
