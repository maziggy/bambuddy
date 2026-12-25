"""The QR code of a black-and-white spool label is made of whole printer dots (#4056).

A 203 dpi label printer has 8 dots a millimetre. Where a module of the code is
about 2.9 of them, it prints two or three dots wide by turns, and phones fail
to read the print. A PDF is made for such a printer, a PNG for the resolution it
is exported at, and direct printing for its printer's 300 dpi.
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

from backend.app.api.routes.labels import PRINT_DPI, print_pages
from backend.app.services import label_renderer
from backend.app.services.label_printers.brother_ql import fit_to_tape
from backend.app.services.label_printers.brother_ql_media import TAPES
from backend.app.services.label_renderer import (
    LabelData,
    RollLayout,
    SheetLayout,
    _draw_label,
    _label_page_size,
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
# One label a page.
SINGLE_LABELS = ("ams_holder_74x33", "ams_holder_75x55", "box_40x30", "box_62x29", "dymo_11352", "dymo_99012")
DOT = 72 / 203
QR_ONLY = frozenset({"qr"})


def _label(url: str = URL) -> LabelData:
    return LabelData(spool_id=128, name="Jade White", material="PLA", rgba="E8F0E0FF", deeplink_url=url)


def _render(template, dpi: int, url: str = URL, printer_dpi: int = 203) -> np.ndarray:
    """One label; of a sheet, its cell."""
    pdf = render_label_preview_pdf(template, _label(url), monochrome=True, fields=QR_ONLY, dpi=printer_dpi)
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
    w, h = _label_page_size(template, monochrome, printer_dpi)
    c = rl_canvas.Canvas(io.BytesIO(), pagesize=(w, h))
    [code] = _record_codes(lambda: _draw_label(c, 0, 0, w, h, _label(url), monochrome, QR_ONLY, printer_dpi))
    return code


def _inner(template, dpi: int = 203) -> tuple[float, float]:
    w, h = _label_page_size(template, True, dpi)
    return w - 2.4 * mm, h - 2.4 * mm


def _assert_dot_for_dot(template, dpi: int, image: np.ndarray, url: str = URL) -> None:
    """``image`` has the code's own bitmap at its place."""
    bitmap = np.array(_whole_dot_qr(url, *_inner(template, dpi), dpi)[0])
    x, y, size = _placed(template, url, printer_dpi=dpi)
    dot = 72 / dpi
    page_h = _label_page_size(template, True, dpi)[1]
    left, top = round(x / dot), round((page_h - y - size) / dot)
    assert np.array_equal(image[top : top + len(bitmap), left : left + len(bitmap)], bitmap)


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
    whole = _whole_dot_qr(url, *_inner(template, dpi), dpi)
    assert whole is not None
    bitmap, size = whole
    qr = _make_qr(url)
    modules = qr.modules_count + 2 * qr.border
    assert bitmap.width % modules == 0
    assert bitmap.width // modules >= 3

    dot = 72 / dpi
    x, y, placed = _placed(template, url, printer_dpi=dpi)
    assert placed == pytest.approx(size) == pytest.approx(bitmap.width * dot)
    for dots in (x / dot, (_label_page_size(template, True, dpi)[1] - y - placed) / dot):
        assert dots == pytest.approx(round(dots), abs=1e-6)


def test_direct_printing_gets_modules_of_its_printers_dots():
    """About the same size at both resolutions, 0.5 mm a module: four dots at
    203 dpi are 5.9 at 300, where the code has six."""
    roll = RollLayout("62", 33)
    modules = _make_qr(URL).modules_count + 2 * _make_qr(URL).border
    assert _whole_dot_qr(URL, *_inner(roll), 203)[0].width == 4 * modules
    assert _whole_dot_qr(URL, *_inner(roll, 300), 300)[0].width == 6 * modules


@pytest.mark.parametrize(
    "roll",
    [
        RollLayout("29", 40),
        RollLayout("29", 60),
        RollLayout("29", 80),
        RollLayout("38", 50),
        RollLayout("50", 33),
        RollLayout("50", 40),
        RollLayout("54", 70),
        RollLayout("62", 33),
        RollLayout("62", 40),
        RollLayout("62", 100),
        RollLayout("29x90", 90),
        RollLayout("62x29", 29),
    ],
)
def test_the_printer_gets_the_code_dot_for_dot(roll):
    """The pages of a direct print, as the driver takes them: exactly as wide as
    the tape prints, so that ``fit_to_tape`` has nothing to cut or pad."""
    pdf = render_labels(roll, [_label()] * 2, monochrome=True, fields=QR_ONLY, dpi=PRINT_DPI)
    pages = list(print_pages(pdf, roll))
    assert len(pages) == 2
    spec = TAPES[roll.tape]
    for page in pages:
        assert page.width == spec.printable_dots
        assert spec.printable_length_dots in (None, page.height)
        assert fit_to_tape(page, roll.tape) is page
        label = page if roll.across_tape else page.transpose(Image.Transpose.ROTATE_270)
        _assert_dot_for_dot(roll, PRINT_DPI, np.array(label))


@pytest.mark.parametrize("url", [URL, LONG_URL])
@pytest.mark.parametrize("dpi", [203, 300, 600])
@pytest.mark.parametrize("template", [*SINGLE_LABELS, RollLayout("29", 60), RollLayout("62", 40)])
def test_the_png_has_the_code_dot_for_dot(template, dpi, url):
    pdf = render_labels(template, [_label(url)], monochrome=True, fields=QR_ONLY, dpi=dpi)
    _assert_dot_for_dot(template, dpi, np.array(next(iter_pdf_images(pdf, dpi, grayscale=True))), url)


@pytest.mark.parametrize("dpi", [203, 300, 600])
def test_a_page_of_whole_dots_has_as_many_pixels(dpi):
    """PDFium's float32 page size made one pixel more of some, 306 dots at 300 dpi for one."""
    for dots in range(100, 1200, 7):
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=(dots * 72 / dpi, (dots + 1) * 72 / dpi))
        c.showPage()
        c.save()
        assert next(iter_pdf_images(buf.getvalue(), dpi)).size == (dots, dots + 1)


@pytest.mark.parametrize("dpi", [203, 300, 600])
@pytest.mark.parametrize("template", TEMPLATES)
def test_the_page_grows_by_less_than_a_dot(template, dpi):
    """Never smaller than the label, whose size decides on its layout."""
    nominal = [side * mm for side in label_size_mm(template)]
    for side, page in zip(nominal, _label_page_size(template, True, dpi), strict=True):
        assert side - 1e-5 <= page < side + 72 / dpi
    assert _label_page_size(template, False, dpi) == pytest.approx(nominal)


@pytest.mark.parametrize("url", ["http://10.0.0.2/inventory?spool=1", URL])
@pytest.mark.parametrize(("dpi", "dots"), [(203, 4), (300, 6), (600, 12)])
def test_a_code_that_is_exactly_whole_dots_is_not_made_larger(dpi, dots, url):
    """A label just wide enough for the smallest size to be a whole number of
    dots a module, which floating point puts a hair above or below."""
    qr = _make_qr(url)
    modules = qr.modules_count + 2 * qr.border
    size = dots * modules * 72 / dpi
    whole = _whole_dot_qr(url, size / 0.2, 60 * mm, dpi)
    assert whole is not None
    assert whole[0].width == dots * modules
    assert whole[1] == pytest.approx(size)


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
    inner_w, inner_h = _inner(template, dpi)
    x, y, size = _placed(template, url, printer_dpi=dpi)
    w, h = _label_page_size(template, True, dpi)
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
    x, y, size = _placed(template, monochrome=False)
    w, h = (side * mm for side in label_size_mm(template))
    inner_w, inner_h = w - 2.4 * mm, h - 2.4 * mm
    assert (x, y, size) == pytest.approx(
        (w - 1.2 * mm - size, (h - size) / 2, _roomy_qr_size(inner_w, inner_h)), abs=0.001
    )


def test_a_label_without_an_address_still_prints():
    pdf = render_labels("box_40x30", [_label("")], monochrome=True)
    assert isinstance(next(iter_pdf_images(pdf, 203)), Image.Image)


@pytest.mark.parametrize("template", ["avery_5160", "avery_l7160"])
@pytest.mark.parametrize("dpi", [203, 300])
def test_a_sheet_cell_keeps_its_size(template, dpi):
    """A sheet prints its cells at the paper's size, so the preview's one cell
    is not rounded to whole dots (#4056)."""
    w_mm, h_mm = label_size_mm(template)
    assert _label_page_size(template, True, dpi) == (w_mm * mm, h_mm * mm)
