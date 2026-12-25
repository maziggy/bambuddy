"""Black-and-white spool labels from 38 x 25 mm: the QR code at the bottom right,
the spool ID at the top right, and every chosen line on the label (#4056).

Colour labels, project labels and smaller labels are pinned to what they drew
before.
"""

from __future__ import annotations

import hashlib
import io
import math
from datetime import date
from unittest.mock import patch

import pypdfium2 as pdfium
import pytest
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas

from backend.app.services import label_renderer, project_label_renderer
from backend.app.services.label_renderer import (
    ALL_LABEL_FIELDS,
    DEFAULT_LABEL_FIELDS,
    LabelData,
    RollLayout,
    SheetLayout,
    _char_ends,
    _chars_that_fit,
    _draw_label,
    _label_rows,
    _text_width,
    label_size_mm,
    render_labels,
)
from backend.app.services.project_label_renderer import (
    ALL_PROJECT_LABEL_FIELDS,
    ProjectLabelData,
    draw_project_label,
)

TEMPLATES = (
    "ams_holder_74x33",
    "ams_holder_75x55",
    "box_40x30",
    "box_62x29",
    "dymo_11352",
    "dymo_99012",
    "avery_5160",
    "avery_l7160",
)
# The sizes with this layout: the templates, rolls for direct printing and
# custom sizes, down to the smallest.
SIZES = [
    *(label_size_mm(template) for template in TEMPLATES),
    *(label_size_mm(RollLayout(*roll)) for roll in (("29", 38), ("29", 60), ("38", 40), ("50", 40), ("62", 30))),
    (38, 25),
    (45, 25),
    (50, 50),
    (100, 50),
]
ALL = frozenset(ALL_LABEL_FIELDS)
PAD = 1.2 * mm
URL = "https://bambuddy.example.com/inventory?spool=12345"
LONG_URL = "https://" + "a" * 90 + ".example.com/inventory?spool=12345"


def _short(**overrides) -> LabelData:
    values = {
        "spool_id": 128,
        "name": "Jade White",
        "material": "PLA",
        "brand": "Bambu Lab",
        "subtype": "Matte",
        "rgba": "E8F0E0FF",
        "storage_location": "Shelf 2",
        "deeplink_url": URL,
        "material_number": "MN-15",
        "nozzle_temp_min": 190,
        "nozzle_temp_max": 230,
        "label_weight": 1000,
        "note": "Dry first",
        "added": date(2026, 9, 30),
    }
    return LabelData(**(values | overrides))


def _long(**overrides) -> LabelData:
    values = {
        "spool_id": 12345,
        "name": "Matte Charcoal Black Limited Edition Extra Tough Carbon Fibre Blend",
        "material": "PETG",
        "brand": "A Rather Long Brand Name Ltd",
        "subtype": "Carbon Fibre Reinforced",
        "storage_location": "Workshop, second shelf on the left, box B2",
        "material_number": "10045-GF-2026/17",
        "nozzle_temp_min": 240,
        "nozzle_temp_max": 280,
        "note": "Keep for the housings, dry for eight hours at 65 degrees before use",
    }
    return _short(**(values | overrides))


def _drawn(w_mm: float, h_mm: float, data: LabelData, fields=ALL) -> tuple[list[tuple], list[tuple]]:
    """The text as (x, baseline, text, font, size) and the codes as (x, y, edge
    length) of one black-and-white label."""
    text: list[tuple] = []
    codes: list[tuple] = []
    real = rl_canvas.Canvas.drawString

    def record(self, x, y, piece, *args, **kwargs):
        text.append((x, y, piece, self._fontname, self._fontsize))
        return real(self, x, y, piece, *args, **kwargs)

    def record_code(_c, x, y, size, _code):
        codes.append((x, y, size))

    c = rl_canvas.Canvas(io.BytesIO(), pagesize=(w_mm * mm, h_mm * mm))
    with (
        patch.object(rl_canvas.Canvas, "drawString", record),
        patch.object(label_renderer, "_draw_whole_dot_qr", record_code),
        patch.object(label_renderer, "_draw_qr", record_code),
    ):
        _draw_label(c, 0, 0, w_mm * mm, h_mm * mm, data, True, fields)
    return text, codes


def _lines(text: list[tuple]) -> list[str]:
    lines: dict[float, str] = {}
    for _x, y, piece, _font, _size in text:
        lines[round(y, 2)] = lines.get(round(y, 2), "") + piece
    return [lines[y] for y in sorted(lines, reverse=True)]


# ── Every chosen line is on the label ──


@pytest.mark.parametrize("template", [*TEMPLATES, RollLayout("29", 60), RollLayout("62", 40)])
def test_every_chosen_field_is_in_the_pdf_text(template):
    """All fields on and long values. Values that mean nothing without their
    end are whole; the others show at least how they start."""
    pdf = pdfium.PdfDocument(render_labels(template, [_long()], monochrome=True, fields=ALL))
    text = pdf[0].get_textpage().get_text_range()
    for whole in ("#12345", "#E8F0E0", "10045-GF-2026/17", "240–280 °C", "1000 g", "2026-09-30"):
        assert whole in text
    for start in ("A Rather", "PETG · Carbon", "Matte Char", "Workshop", "Keep for"):
        assert start in text


@pytest.mark.parametrize("size_mm", SIZES)
def test_short_values_are_all_printed_in_full(size_mm):
    text, _ = _drawn(*size_mm, _short())
    joined = " · ".join(_lines(text))
    for value in ("Bambu Lab", "PLA · Matte", "#E8F0E0", "Jade White", "Shelf 2", "MN-15", "190–230 °C", "1000 g"):
        assert value in joined
    assert "Dry first" in joined and "2026-09-30" in joined and "#128" in joined


def _drawn_before(w_mm: float, h_mm: float, data: LabelData, fields=ALL) -> tuple[list[tuple], list[tuple]]:
    """The label as it was before #4056: the roomy layout, with the smaller code."""
    with (
        patch.object(label_renderer, "_CORNER_MIN_H", math.inf),
        patch.object(label_renderer, "_whole_dot_qr", lambda *_args: None),
    ):
        return _drawn(w_mm, h_mm, data, fields)


def _shown(value: str, text: list[tuple]) -> int:
    """How many characters of ``value`` are on the label, from its start."""

    def bare(piece: str) -> str:
        # A hyphen may be added where a word breaks.
        return piece.replace(" ", "").replace("·", "").replace("-", "")

    value, drawn = bare(value), "".join(bare(piece[2]) for piece in text)
    return next((n for n in range(len(value), 0, -1) if value[:n] in drawn), 0)


@pytest.mark.parametrize("fields", [DEFAULT_LABEL_FIELDS, ALL, ALL - {"qr"}, ALL - {"spool_id"}])
@pytest.mark.parametrize(
    "data",
    [
        _short(),
        _long(),
        _long(name="Transparent", brand="Polymaker"),
        _long(spool_id=7, note=None),
        _short(name="Matte Charcoal Black Limited Edition Extra Tough", brand="A Rather Long Brand Name Ltd"),
        # Words longer than a line
        _short(note="https://makerworld.com/en/models/1234567-some-really-long-model-slug"),
        _short(storage_location="Workshop/ShelfB/Box12/Drawer3/Left"),
        _short(name="Hochtemperaturbeständigkeitsfilament Schwarz"),
        _short(name="Supercalifragilisticexpialidocious-Ultra-Matte-Black"),
    ],
    ids=["short", "long", "long-details", "long-no-note", "long-names", "url", "path", "compound", "hyphenated"],
)
@pytest.mark.parametrize("size_mm", SIZES)
def test_no_field_shows_less_than_before(size_mm, data, fields):
    text, _ = _drawn(*size_mm, data, fields)
    before, _ = _drawn_before(*size_mm, data, fields)
    values = {row[0]: row[1] for row in _label_rows(data, fields)}
    shown = {field: _shown(value, text) for field, value in values.items()}
    assert all(shown.values())
    shorter = {field: n for field, value in values.items() if shown[field] < (n := _shown(value, before))}
    assert not shorter


@pytest.mark.parametrize("template", TEMPLATES)
@pytest.mark.parametrize("data", [_short(), _long()], ids=["short", "long"])
def test_the_lines_keep_their_order(template, data):
    text, _ = _drawn(*label_size_mm(template), data)
    joined = "\n".join(line for line in _lines([piece for piece in text if piece[2] != f"#{data.spool_id}"]))
    starts = [
        data.brand[:8],
        data.material,
        "#E8F0E0",
        data.name[:8],
        data.storage_location[:5],
        data.material_number,
        f"{data.nozzle_temp_min}–",
        "1000 g",
        data.note[:3],
        "2026-09-30",
    ]
    positions = [joined.index(start) for start in starts]
    assert positions == sorted(positions)


# ── Where things are ──


@pytest.mark.parametrize("data", [_short(), _long(), _long(deeplink_url=LONG_URL)], ids=["short", "long", "long-url"])
@pytest.mark.parametrize("fields", [DEFAULT_LABEL_FIELDS, ALL, ALL - {"qr"}, ALL - {"spool_id"}])
@pytest.mark.parametrize("size_mm", [*SIZES, (40, 25), label_size_mm(RollLayout("29", 26)), (62, 24)])
def test_nothing_overlaps_or_leaves_the_label(size_mm, fields, data):
    text, codes = _drawn(*size_mm, data, fields)
    w, h = size_mm[0] * mm, size_mm[1] * mm
    boxes = []
    for x, y, piece, font, size in text:
        # From the baseline to the top of a capital letter.
        box = (x, y, x + _text_width(piece, font, size), y + 0.72 * size)
        assert box[0] >= PAD - 0.01 and box[1] >= PAD - 0.01
        assert box[2] <= w - PAD + 0.01 and box[3] <= h - PAD + 0.01
        boxes.append((box, piece))
    boxes += [((x, y, x + size, y + size), "QR") for x, y, size in codes]
    for i, (a, a_text) in enumerate(boxes):
        for b, b_text in boxes[i + 1 :]:
            # The code is moved onto the printer's grid by less than a dot.
            apart = a[2] <= b[0] + 0.36 or b[2] <= a[0] + 0.36 or a[3] <= b[1] + 0.36 or b[3] <= a[1] + 0.36
            assert apart, (a_text, b_text)


def test_the_code_is_bottom_right_and_the_id_top_right():
    text, [(x, y, size)] = _drawn(40, 30, _short())
    w, h = 40 * mm, 30 * mm
    assert x + size == pytest.approx(w - PAD, abs=72 / 203)
    assert y == pytest.approx(PAD, abs=72 / 203)
    [(id_x, id_y, _, font, id_size)] = [piece for piece in text if piece[2] == "#128"]
    assert id_x + _text_width("#128", font, id_size) == pytest.approx(w - PAD)
    assert id_y + 0.72 * id_size == pytest.approx(h - PAD)


def test_the_id_takes_the_corner_of_a_code_that_is_off():
    """Beside short values at the end, not beside the brand."""
    text, codes = _drawn(40, 30, _short(), ALL - {"qr"})
    assert not codes
    [(id_x, id_y, _, font, id_size)] = [piece for piece in text if piece[2] == "#128"]
    assert id_x + _text_width("#128", font, id_size) == pytest.approx(40 * mm - PAD)
    assert id_y == pytest.approx(PAD)


def test_lines_above_the_code_run_over_it():
    text, [(x, _y, _size)] = _drawn(
        40, 30, _short(subtype="Carbon Fibre Reinforced"), DEFAULT_LABEL_FIELDS - {"spool_id"}
    )
    [(left, _, piece, font, size)] = [piece for piece in text if piece[2].startswith("PLA")]
    assert piece == "PLA · Carbon Fibre Reinforced"
    assert left + _text_width(piece, font, size) > x


def test_text_grows_with_the_room_it_has():
    def brand_size(size_mm, fields) -> float:
        text, _ = _drawn(*size_mm, _short(), frozenset(fields))
        return next(size for _x, _y, piece, _font, size in text if piece == "Bambu Lab")

    few = {"brand", "material", "name", "qr", "spool_id"}
    assert brand_size((40, 30), few) > brand_size((40, 30), ALL) > 0
    assert brand_size((75, 55), few) == pytest.approx(8 * 1.8)


def _size_of(start: str, text: list[tuple]) -> float:
    return next(size for _x, _y, piece, _font, size in text if piece.startswith(start))


def test_short_values_share_a_line_where_it_is_tight():
    """So that the text keeps its size: on lines of their own they would not fit."""
    assert "PLA · Matte" in _lines(_drawn(75, 55, _short())[0])
    text, _ = _drawn(54, 25, _short())
    assert "PLA · Matte · #E8F0E0" in _lines(text)
    assert "MN-15 · 190–230 °C · 1000 g" in _lines(text)
    assert _size_of("Bambu", text) >= 8


def test_the_spool_id_gets_smaller_before_the_text_does():
    """Ten lines on 40 x 30 mm have the room they need only beside a smaller ID."""
    text, _ = _drawn(40, 30, _short())
    assert _size_of("#128", text) == 12.5
    assert _size_of("Bambu", text) >= 8
    assert _size_of("#128", _drawn(54, 25, _short())[0]) == 16


# ── What does not fit ──


def test_a_word_longer_than_a_line_breaks_inside_it_with_a_hyphen():
    """Where the row has lines left, nothing is lost to the ellipsis."""
    name = "Hochtemperaturbeständigkeitsfilament Schwarz"
    text, _ = _drawn(38, 50, _short(name=name), ALL - {"qr"})
    lines = _lines(text)
    first = next(i for i, line in enumerate(lines) if line.startswith("Hoch"))
    last = next(i for i, line in enumerate(lines) if line.endswith("Schwarz"))
    assert last > first and lines[first].endswith("-")
    name_lines = lines[first : last + 1]
    assert "".join(line.removesuffix("-") for line in name_lines) == name.replace(" ", "")


@pytest.mark.parametrize(
    ("value", "breaks"),
    [
        ("Workshop/ShelfB/Box12/Drawer3/Left", "/"),
        ("https://makerworld.com/en/models/1234567-some-really-long-model-slug", "/-."),
    ],
)
def test_a_path_or_web_address_breaks_after_a_slash_hyphen_or_dot(value, breaks):
    """And not inside a word, as these have places of their own to break."""
    text, _ = _drawn(40, 29, _short(storage_location=value), DEFAULT_LABEL_FIELDS | {"location"})
    lines = [line for line in _lines(text) if line and (line in value)]
    assert len(lines) > 1
    assert "".join(lines) == value
    assert all(line[-1] in breaks for line in lines[:-1])


def test_a_word_is_cut_only_on_the_last_line_of_its_row():
    """Without a line left, a word too long for one ends with an ellipsis."""
    word = "Donaudampfschifffahrtsgesellschaftskapitän"
    text, _ = _drawn(40, 25, _long(name=f"{word} {word} {word}"), DEFAULT_LABEL_FIELDS)
    name_lines = [line for line in _lines(text) if line[:3] in word or line.startswith(word[:4])]
    assert name_lines[-1].endswith("…")
    assert all(not line.endswith("…") for line in name_lines[:-1])


def test_a_number_does_not_break_at_its_dot():
    from backend.app.services.label_renderer import _line_may_break

    assert not _line_may_break("1.75", 2)
    assert _line_may_break("makerworld.com", 11)


@pytest.mark.parametrize(("size_mm", "fields"), [((38, 40), ALL), ((38, 33), DEFAULT_LABEL_FIELDS)])
def test_the_largest_text_that_shows_everything_is_found_from_the_top(size_mm, fields):
    """Here 95 % shows everything and 85 and 90 % do not, so halving would stop
    at 80 %."""
    data = _long()
    text, _ = _drawn(*size_mm, data, fields)
    assert _size_of(data.brand[:5], text) == 8 * 0.95


def test_a_value_shrunk_to_its_line_is_not_cut():
    """Shrunk to exactly the width it has, a text can measure a hair wider."""
    for tenths in range(380, 620):
        text, _ = _drawn(tenths / 10, 25, _long())
        joined = " · ".join(_lines(text))
        for value in ("#E8F0E0", "10045-GF-2026/17", "240–280 °C", "1000 g", "2026-09-30"):
            assert value in joined, tenths


@pytest.mark.parametrize(
    "font", [label_renderer.FONT_REGULAR, label_renderer.FONT_BOLD, label_renderer.FONT_ITALIC, label_renderer.FONT_CJK]
)
def test_a_text_as_wide_as_its_room_fits(font):
    """However the two are rounded. A hundredth of a point less does not."""
    for text in ("2026-09-30", "10045-GF-2026/17", "240–280 °C", "Jade White"):
        for tenths in range(45, 180):
            size = tenths / 10
            for start in range(4):
                width = (_char_ends(text, font)[-1] - _char_ends(text, font)[start]) * size
                assert _chars_that_fit(text, font, size, width, start) == len(text)
                assert _chars_that_fit(text, font, size, width - 0.01, start) == len(text) - 1


WORD_THAT_CANNOT_FIT = (
    "https://www.example.com/filaments/bambu-lab/pla-matte/jade-white/1000g?colour=11103&batch=2026-09-30&shelf=2"
)


@pytest.mark.parametrize("length", [80, 95, len(WORD_THAT_CANNOT_FIT)])
def test_a_long_web_address_leaves_the_rest_of_the_label_alone(length):
    """It breaks after its slashes and hyphens. A smaller spool ID or shared
    lines would not show more of it, and smaller text is not needed."""
    note = WORD_THAT_CANNOT_FIT[:length]
    text, _ = _drawn(89, 36, _short(note=note))
    lines = _lines(text)
    assert _size_of("#128", text) == 16
    assert "#E8F0E0" in lines and "PLA · Matte" in lines
    sizes = [_size_of(start, text) for start in ("Bambu Lab", "PLA", "#E8F0E0", "Jade White")]
    assert all(size >= full for size, full in zip(sizes, [8, 7, 6.5, 9], strict=True))
    first = next(i for i, line in enumerate(lines) if line.startswith("https"))
    assert "".join(lines[first : first + 2]) == note


@pytest.mark.parametrize("url", [URL, "http://10.0.0.2/inventory?spool=1"])
def test_smaller_text_that_shows_everything_comes_before_larger_text_that_is_cut(url):
    data = _short(
        name="Matte Charcoal Black Limited Edition",
        material="PETG-CF",
        subtype="Carbon Fibre Reinforced",
        deeplink_url=url,
    )
    text, _ = _drawn(40, 25, data, ALL - {"temps", "note", "spool_id"})
    joined = " ".join(_lines(text))
    assert "…" not in joined
    for value in (data.brand, "PETG-CF · Carbon Fibre Reinforced", "#E8F0E0", data.name, "Shelf 2", "MN-15", "1000 g"):
        assert value in joined
    assert "2026-09-30" in joined
    # But not smaller than the smallest size a row may have.
    assert min(size for *_, size in text) >= 4.5


@pytest.mark.parametrize("size_mm", SIZES)
def test_a_long_label_is_planned_in_a_few_passes(size_mm):
    """Labels are drawn in the one PDF worker, where previews wait for them."""
    with patch.object(label_renderer, "_plan_text", wraps=label_renderer._plan_text) as plan:
        _drawn(*size_mm, _long())
    assert plan.call_count <= 36


def test_a_long_chinese_name_is_printed_in_full():
    name = "【快打】亚光PETG 哑光黑色 高速"
    text, _ = _drawn(40, 30, _short(name=name))
    assert name.replace(" ", "") in "".join(_lines(text)).replace(" ", "")


def test_a_label_without_an_address_uses_the_whole_width():
    text, codes = _drawn(40, 30, _short(deeplink_url=""))
    assert not codes
    assert _lines(text) == _lines(_drawn(40, 30, _short(), ALL - {"qr"})[0])


@pytest.mark.parametrize("size_mm", [(62, 24.9), (37.9, 30), label_size_mm(RollLayout("29", 35))])
def test_smaller_labels_keep_the_spool_id_at_the_bottom(size_mm):
    text, _ = _drawn(*size_mm, _short(spool_id=7), DEFAULT_LABEL_FIELDS)
    assert _lines(text)[-1] == "#7"


def test_text_keeps_its_distance_from_a_code_of_the_old_size():
    """Where no whole number of dots fits, the code is drawn as before, and the
    text beside it ends where it did."""
    data = _short(name="Transparent Blue Extra Long Name For This Label")
    with patch.object(label_renderer, "_whole_dot_qr", lambda *_args: None):
        text, [(qr_x, _, _)] = _drawn(62, 24, data)
        assert max(x + _text_width(piece, font, size) for x, _y, piece, font, size in text) <= qr_x - 1.5 * mm + 0.01
    assert text == _drawn_before(62, 24, data)[0]


# ── What must not change ──


def _drawing(template, data, fields, monochrome: bool, draw=None) -> str:
    """A digest of everything drawn on a label: text with its font, shapes with
    their colours, and where the code is."""
    ops: list[tuple] = []
    real_string, real_rect = rl_canvas.Canvas.drawString, rl_canvas.Canvas.rect

    def number(value) -> str:
        # Adding 0 turns -0.00 into 0.00.
        return f"{round(value, 2) + 0:.2f}"

    def string(self, x, y, piece, *args, **kwargs):
        ops.append(("text", number(x), number(y), piece, self._fontname, number(self._fontsize)))
        return real_string(self, x, y, piece, *args, **kwargs)

    def rect(self, x, y, w, h, stroke=1, fill=0, **kwargs):
        colours = [self._fillColorObj.hexval() if fill else "", self._strokeColorObj.hexval() if stroke else ""]
        ops.append(("rect", *map(number, (x, y, w, h)), *colours))
        return real_rect(self, x, y, w, h, stroke=stroke, fill=fill, **kwargs)

    def code(_c, x, y, size, payload):
        ops.append(("qr", number(x), number(y), number(size), payload))

    with (
        patch.object(rl_canvas.Canvas, "drawString", string),
        patch.object(rl_canvas.Canvas, "rect", rect),
        patch.object(label_renderer, "_draw_qr", code),
        patch.object(label_renderer, "_draw_whole_dot_qr", lambda c, x, y, size, _image: code(c, x, y, size, "dots")),
        patch.object(project_label_renderer, "_draw_qr", code),
    ):
        render_labels(template, data, monochrome=monochrome, fields=fields, draw=draw)
    assert ops
    return hashlib.sha256(repr(ops).encode()).hexdigest()[:16]


_SPOOLS = [_short(), _long(), _short(extra_colors=["FF0000", "00FF00"], name="玉白 흰색", note=None)]
_PROJECT = ProjectLabelData(
    project_id=42,
    name="Banana Slugs for the Spring Fair, Second Batch",
    deeplink_url="https://bambuddy.example.com/projects/42",
    color="#FFD700",
    parent_name="Spring Fair",
    due_date=date(2026, 12, 5),
    printed=date(2026, 11, 20),
    completed_parts=6,
    target_parts=10,
    quantity=12,
    note="Order 1042",
)
_TIGHT = RollLayout("12", 60)

# Taken from the code before #4056. A change here means the label prints
# differently: update the value only if that is the intention.
COLOUR_LABELS = {
    "ams_holder_74x33": ("b65d977a6ae2efc6", "6f1a0246c246ca4b"),
    "ams_holder_75x55": ("a9b8caa4534f90c9", "1ecac12baadedda0"),
    "box_40x30": ("5a85184b9ee3ccec", "7eb79a598722b287"),
    "box_62x29": ("cde380592f14ac53", "c17ebf2d438a6060"),
    "dymo_11352": ("5b648f8e1edd4f0a", "5b648f8e1edd4f0a"),
    "dymo_99012": ("88a47d573ddd19ca", "6283f122c28f4792"),
    "avery_5160": ("3150b2db49a998f5", "3150b2db49a998f5"),
    "avery_l7160": ("d129fae090025af2", "dddae3ec6def007c"),
    "custom": ("d04cfdcd5a8a6673", "d04cfdcd5a8a6673"),
}
PROJECT_LABELS = {
    "ams_holder_74x33": ("6775bce72b376a4d", "e6880c538c3fcbfc"),
    "ams_holder_75x55": ("3af4ce7073f379b7", "54649cf1138e1a8a"),
    "box_40x30": ("4b9406e9295d5d6d", "e7c65e14b1158cba"),
    "box_62x29": ("4ceb88c16bfb21c6", "acf1a68b17332479"),
    "dymo_11352": ("8331eb42093d66b8", "b630bfae625d2fc1"),
    "dymo_99012": ("494c43058e436baf", "63ca6abd65b3a62d"),
    "avery_5160": ("96175e074dd69327", "fb80df6187e618e9"),
    "avery_l7160": ("17c0b92360e805c4", "9cfc6612ba4bd141"),
}
# The black-and-white one from after its page became whole dots, before the layout.
TIGHT_LABELS = {False: "64115d72d8bc1aaf", True: "0f2369875d89c44a"}


# The black-and-white labels too small for the new layout, with the code of
# whole dots: taken from before the layout came, with that code and the pages of
# whole dots already in.
SMALL_LAYOUTS = {
    "low": SheetLayout("a4", 60, 24, 1, 3, 5, 5),
    "lowest": SheetLayout("a4", 40, 20, 1, 3, 5, 5),
    "narrow": RollLayout("29", 35),
    "roll": RollLayout("29", 30),
    "die-cut": RollLayout("62x29", 29),
}
SMALL_MONOCHROME_LABELS = {
    "low": ("921f7e6563376423", "921f7e6563376423"),
    "lowest": ("9e0f87cd239489d1", "9e0f87cd239489d1"),
    "narrow": ("9bd98f4d95c6e0b6", "8c80b5f14c23447c"),
    "roll": ("68a043d0ca7ee6a6", "61f550083c69b17b"),
    "die-cut": ("798669594e9c1c7b", "798669594e9c1c7b"),
}


@pytest.mark.parametrize("template", [*TEMPLATES, "custom"])
def test_colour_labels_are_unchanged(template):
    layout = SheetLayout("a4", 60, 20, 1, 3, 5, 5) if template == "custom" else template
    drawings = tuple(_drawing(layout, _SPOOLS, f, False) for f in (DEFAULT_LABEL_FIELDS, ALL))
    assert drawings == COLOUR_LABELS[template]


@pytest.mark.parametrize("template", TEMPLATES)
def test_project_labels_are_unchanged(template):
    fields = frozenset(ALL_PROJECT_LABEL_FIELDS)
    drawings = tuple(_drawing(template, [_PROJECT], fields, mono, draw_project_label) for mono in (False, True))
    assert drawings == PROJECT_LABELS[template]


@pytest.mark.parametrize("monochrome", [False, True])
def test_tight_labels_are_unchanged(monochrome):
    assert _drawing(_TIGHT, _SPOOLS, ALL, monochrome) == TIGHT_LABELS[monochrome]


@pytest.mark.parametrize("name", SMALL_LAYOUTS)
def test_small_monochrome_labels_are_unchanged(name):
    drawings = tuple(_drawing(SMALL_LAYOUTS[name], _SPOOLS, f, True) for f in (DEFAULT_LABEL_FIELDS, ALL))
    assert drawings == SMALL_MONOCHROME_LABELS[name]
