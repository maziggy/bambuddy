"""The QR code of a black-and-white spool label is made of whole printer dots (#4056).

A 203 dpi label printer has 8 dots a millimetre. Where a module of the code is
about 2.9 of them, it prints two or three dots wide by turns, and phones fail
to read the print. PDF and PNG are made for such a printer; direct printing
passes its printer's 300 dpi.
"""

from __future__ import annotations

import io
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas

from backend.app.services import label_renderer
from backend.app.services.label_renderer import (
    LabelData,
    RollLayout,
    SheetLayout,
    _draw_label,
    _make_qr,
    _roomy_qr_size,
    _whole_dot_qr,
    iter_pdf_images,
    label_size_mm,
    render_label_preview_pdf,
    render_labels,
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
    RollLayout("29", 60),
    RollLayout("62", 40),
    RollLayout("62x29", 29),
)
URL = "https://bambuddy.example.com/inventory?spool=128"
LONG_URL = "https://bambuddy.workshop.some-longer-domain.example.com/inventory?spool=128"
# What direct printing takes.
ROLLS = (
    RollLayout("29", 26),
    RollLayout("29", 30),
    RollLayout("29", 35),
    RollLayout("29", 60),
    RollLayout("38", 40),
    RollLayout("50", 40),
    RollLayout("62", 30),
    RollLayout("62", 40),
    RollLayout("62", 90),
    RollLayout("62x29", 29),
    RollLayout("29x90", 90),
)
DOT = 72 / 203
QR_ONLY = frozenset({"qr"})


def _label(url: str = URL) -> LabelData:
    return LabelData(spool_id=128, name="Jade White", material="PLA", rgba="E8F0E0FF", deeplink_url=url)


def _render(template, dpi: int, url: str = URL, printer_dpi: int = 203) -> np.ndarray:
    """One label; of a sheet, its cell."""
    if isinstance(template, RollLayout):
        pdf = render_labels(template, [_label(url)], monochrome=True, fields=QR_ONLY, dpi=printer_dpi)
    else:
        pdf = render_label_preview_pdf(template, _label(url), monochrome=True, fields=QR_ONLY)
    return np.array(next(iter_pdf_images(pdf, dpi, grayscale=True)))


def _decode(image: np.ndarray) -> str:
    return cv2.QRCodeDetector().detectAndDecode(image)[0]


def _record_codes(render) -> list[tuple[float, float, float]]:
    """(x, y, edge length) in points, from the bottom left of its page, of
    every code ``render`` draws."""
    placed: list[tuple[float, float, float]] = []

    def record(_c, x, y, size, _code):
        placed.append((x, y, size))

    with (
        patch.object(label_renderer, "_draw_qr", record),
        patch.object(label_renderer, "_draw_whole_dot_qr", record),
    ):
        render()
    return placed


def _placed(template, url: str = URL, monochrome: bool = True, printer_dpi: int = 203) -> tuple[float, float, float]:
    """The code of a label on a page of its own size."""
    w, h = (side * mm for side in label_size_mm(template))
    c = rl_canvas.Canvas(io.BytesIO(), pagesize=(w, h))
    [code] = _record_codes(lambda: _draw_label(c, 0, 0, w, h, _label(url), monochrome, QR_ONLY, printer_dpi))
    return code


def _inner(template) -> tuple[float, float]:
    w_mm, h_mm = label_size_mm(template)
    return (w_mm - 2.4) * mm, (h_mm - 2.4) * mm


@pytest.mark.parametrize("url", [URL, LONG_URL])
@pytest.mark.parametrize("dpi", [203, 300, 600])
@pytest.mark.parametrize("template", TEMPLATES)
def test_the_printed_code_reads(template, dpi, url):
    assert _decode(_render(template, dpi, url)) == url


@pytest.mark.parametrize("url", [URL, LONG_URL])
@pytest.mark.parametrize("roll", ROLLS)
def test_the_directly_printed_code_reads(roll, url):
    assert _decode(_render(roll, 300, url, printer_dpi=300)) == url


@pytest.mark.parametrize("url", ["http://10.0.0.2/inventory?spool=1", URL, LONG_URL])
@pytest.mark.parametrize(
    ("template", "dpi"), [*((template, 203) for template in TEMPLATES), *((roll, 300) for roll in ROLLS[2:])]
)
def test_every_module_is_whole_dots_on_the_printers_grid(template, dpi, url):
    whole = _whole_dot_qr(url, *_inner(template), dpi)
    assert whole is not None
    bitmap, size = whole
    qr = _make_qr(url)
    modules = qr.modules_count + 2 * qr.border
    assert bitmap.width % modules == 0
    assert bitmap.width // modules >= 3

    dot = 72 / dpi
    x, y, placed = _placed(template, url, printer_dpi=dpi)
    assert placed == pytest.approx(size) == pytest.approx(bitmap.width * dot)
    for dots in (x / dot, (label_size_mm(template)[1] * mm - y - placed) / dot):
        assert dots == pytest.approx(round(dots), abs=1e-6)


def test_direct_printing_gets_modules_of_its_printers_dots():
    """About the same size at both resolutions, 0.5 mm a module: four dots at
    203 dpi are 5.9 at 300, where the code has six."""
    roll = RollLayout("62", 33)  # a whole number of dots long, or nearly
    modules = _make_qr(URL).modules_count + 2 * _make_qr(URL).border
    assert _whole_dot_qr(URL, *_inner(roll), 203)[0].width == 4 * modules
    bitmap = np.array(_whole_dot_qr(URL, *_inner(roll), 300)[0])
    assert len(bitmap) == 6 * modules

    x, y, size = _placed(roll, printer_dpi=300)
    dot = 72 / 300
    left, top = round(x / dot), round((label_size_mm(roll)[1] * mm - y - size) / dot)
    dots = _render(roll, 300, printer_dpi=300)[top : top + len(bitmap), left : left + len(bitmap)]
    assert np.array_equal(dots, bitmap)


# The PNG is a whole number of dots, so a page that isn't one is stretched to
# it by up to a dot. On the sizes left out one row or column comes out a dot
# wider, see _draw_whole_dot_qr.
@pytest.mark.parametrize("template", ["box_40x30", "dymo_11352", "avery_5160", RollLayout("62", 40)])
def test_the_png_has_the_code_dot_for_dot(template):
    bitmap = np.array(_whole_dot_qr(URL, *_inner(template), 203)[0])
    x, y, size = _placed(template)
    left, top = round(x / DOT), round((label_size_mm(template)[1] * mm - y - size) / DOT)
    dots = _render(template, 203)[top : top + bitmap.shape[0], left : left + bitmap.shape[1]]
    assert np.array_equal(dots, bitmap)


def test_the_code_itself_is_unchanged():
    """Same content, same error correction: the same modules, only drawn larger."""
    bitmap, _size = _whole_dot_qr(URL, *_inner("box_40x30"), 203)
    matrix = np.array(_make_qr(URL).get_matrix())
    dots = bitmap.width // len(matrix)
    # The top left dot of each module.
    assert np.array_equal(np.array(bitmap)[::dots, ::dots] == 0, matrix)


def test_four_dots_where_they_fit_else_three():
    """A long address makes a denser code, for which 40 mm are too narrow at four."""

    def dots(template, url: str) -> float:
        qr = _make_qr(url)
        return _placed(template, url)[2] / DOT / (qr.modules_count + 2 * qr.border)

    assert dots("box_40x30", URL) == pytest.approx(4)
    assert dots("box_40x30", LONG_URL) == pytest.approx(3)
    assert dots("box_62x29", LONG_URL) == pytest.approx(4)


@pytest.mark.parametrize("url", ["http://x/inventory?spool=1", URL, LONG_URL, "https://example.com/" + "a" * 160])
@pytest.mark.parametrize(
    "template",
    [*TEMPLATES, SheetLayout("a4", 40, 20, 1, 1, 5, 5), SheetLayout("a4", 200, 20, 1, 1, 5, 5), RollLayout("29", 25)],
)
@pytest.mark.parametrize("dpi", [203, 300])
def test_the_code_is_never_smaller_than_before_and_stays_on_the_label(dpi, template, url):
    inner_w, inner_h = _inner(template)
    x, y, size = _placed(template, url, printer_dpi=dpi)
    w, h = (side * mm for side in label_size_mm(template))
    assert size >= _roomy_qr_size(inner_w, inner_h) - 0.001
    # Onto the grid it moves by less than a dot.
    assert x >= w / 2 and x + size <= w - 1.2 * mm + 0.001
    assert y >= 1.2 * mm - 0.001 and y + size <= h - 1.2 * mm + DOT


def test_every_label_of_a_sheet_is_on_the_grid():
    codes = _record_codes(lambda: render_labels("avery_5160", [_label()] * 30, monochrome=True, fields=QR_ONLY))
    assert len(codes) == 30
    for x, y, size in codes:
        for dots in (x / DOT, (letter[1] - y - size) / DOT, size / DOT):
            assert dots == pytest.approx(round(dots), abs=1e-6)


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_colour_label_keeps_its_code(template):
    inner_w, inner_h = _inner(template)
    x, y, size = _placed(template, monochrome=False)
    w, h = (side * mm for side in label_size_mm(template))
    assert (x, y, size) == pytest.approx(
        (w - 1.2 * mm - size, (h - size) / 2, _roomy_qr_size(inner_w, inner_h)), abs=0.001
    )


def test_a_label_without_an_address_still_prints():
    pdf = render_labels("box_40x30", [_label("")], monochrome=True)
    assert isinstance(next(iter_pdf_images(pdf, 203)), Image.Image)
