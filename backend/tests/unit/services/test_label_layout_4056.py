"""Black-and-white spool labels from 25 mm: the QR code at the bottom right,
the spool ID at the top right, and every chosen line on the label (#4056).

Colour labels, project labels and labels under 20 mm are pinned to what they
drew before.
"""

from __future__ import annotations

import hashlib
import io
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
    _draw_label,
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


@pytest.mark.parametrize("template", TEMPLATES)
def test_every_chosen_field_is_in_the_pdf_text(template):
    """All fields on and long values. Values that mean nothing without their
    end are whole; the others show at least how they start."""
    pdf = pdfium.PdfDocument(render_labels(template, [_long()], monochrome=True, fields=ALL))
    text = pdf[0].get_textpage().get_text_range()
    for whole in ("#12345", "#E8F0E0", "10045-GF-2026/17", "240–280 °C", "1000 g", "2026-09-30"):
        assert whole in text
    for start in ("A Rather", "PETG · Carbon", "Matte Char", "Workshop", "Keep for"):
        assert start in text


@pytest.mark.parametrize("template", TEMPLATES)
def test_short_values_are_all_printed_in_full(template):
    text, _ = _drawn(*label_size_mm(template), _short())
    joined = " · ".join(_lines(text))
    for value in ("Bambu Lab", "PLA · Matte", "#E8F0E0", "Jade White", "Shelf 2", "MN-15", "190–230 °C", "1000 g"):
        assert value in joined
    assert "Dry first" in joined and "2026-09-30" in joined and "#128" in joined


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
@pytest.mark.parametrize(
    "size_mm", [*(label_size_mm(t) for t in TEMPLATES), (40, 25), (100, 50), label_size_mm(RollLayout("29", 26))]
)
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


def test_short_values_share_a_line_only_where_it_is_tight():
    assert "PLA · Matte" in _lines(_drawn(75, 55, _short())[0])
    assert "PLA · Matte · #E8F0E0" in _lines(_drawn(54, 25, _short())[0])


def test_a_long_chinese_name_is_printed_in_full():
    name = "【快打】亚光PETG 哑光黑色 高速"
    text, _ = _drawn(40, 30, _short(name=name))
    assert name.replace(" ", "") in "".join(_lines(text)).replace(" ", "")


def test_a_label_without_an_address_uses_the_whole_width():
    text, codes = _drawn(40, 30, _short(deeplink_url=""))
    assert not codes
    assert _lines(text) == _lines(_drawn(40, 30, _short(), ALL - {"qr"})[0])


def test_lower_labels_keep_the_spool_id_at_the_bottom():
    text, _ = _drawn(62, 24.9, _short(), DEFAULT_LABEL_FIELDS)
    assert _lines(text)[-1] == "#128"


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
TIGHT_LABELS = {False: "64115d72d8bc1aaf", True: "413c5a9996e9389f"}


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
