"""The QR code of a black-and-white spool label is made of whole printer dots (#4056).

A 203 dpi label printer has 8 dots a millimetre. Where a module of the code is
about 2.9 of them, it prints two or three dots wide by turns, and phones fail
to read the print.
"""

from __future__ import annotations

from unittest.mock import patch

import cv2
import numpy as np
import pytest
from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import mm

from backend.app.services import label_renderer
from backend.app.services.label_renderer import (
    LabelData,
    RollLayout,
    SheetLayout,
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
DOT = 72 / 203
QR_ONLY = frozenset({"qr"})


def _label(url: str = URL) -> LabelData:
    return LabelData(spool_id=128, name="Jade White", material="PLA", rgba="E8F0E0FF", deeplink_url=url)


def _render(template, dpi: int, url: str = URL) -> np.ndarray:
    pdf = render_label_preview_pdf(template, _label(url), monochrome=True, fields=QR_ONLY)
    return np.array(next(iter_pdf_images(pdf, dpi, grayscale=True)))


def _decode(image: np.ndarray, dpi: int) -> str:
    """What OpenCV reads, from the render softened a little as a camera sees a
    print: its detector is tuned for photos, not for one-pixel edges."""
    zoom = {203: 3, 300: 2, 600: 1}[dpi]
    image = cv2.resize(image, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_NEAREST)
    return cv2.QRCodeDetector().detectAndDecode(cv2.GaussianBlur(image, (0, 0), 0.75 * zoom))[0]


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


def _placed(template, url: str = URL, monochrome: bool = True) -> tuple[float, float, float]:
    [code] = _record_codes(
        lambda: render_label_preview_pdf(template, _label(url), monochrome=monochrome, fields=QR_ONLY)
    )
    return code


def _inner(template) -> tuple[float, float]:
    w_mm, h_mm = label_size_mm(template)
    return (w_mm - 2.4) * mm, (h_mm - 2.4) * mm


@pytest.mark.parametrize("dpi", [203, 300, 600])
@pytest.mark.parametrize("template", TEMPLATES)
def test_the_printed_code_reads(template, dpi):
    assert _decode(_render(template, dpi), dpi) == URL


@pytest.mark.parametrize("url", ["http://10.0.0.2/inventory?spool=1", URL, LONG_URL])
@pytest.mark.parametrize("template", TEMPLATES)
def test_every_module_is_whole_dots_on_the_grid_of_a_203_dpi_printer(template, url):
    whole = _whole_dot_qr(url, *_inner(template))
    assert whole is not None
    bitmap, size = whole
    qr = _make_qr(url)
    modules = qr.modules_count + 2 * qr.border
    assert bitmap.width % modules == 0
    assert bitmap.width // modules >= 3

    x, y, placed = _placed(template, url)
    assert placed == pytest.approx(size) == pytest.approx(bitmap.width * DOT)
    for dots in (x / DOT, (label_size_mm(template)[1] * mm - y - placed) / DOT):
        assert dots == pytest.approx(round(dots), abs=1e-6)


# The PNG is a whole number of dots, so a page that isn't one is stretched to
# it by up to a dot. On the sizes left out that doubles one row or column.
@pytest.mark.parametrize("template", ["box_40x30", "dymo_11352", "avery_5160", RollLayout("62", 40)])
def test_the_png_has_the_code_dot_for_dot(template):
    bitmap = np.array(_whole_dot_qr(URL, *_inner(template))[0])
    x, y, size = _placed(template)
    left, top = round(x / DOT), round((label_size_mm(template)[1] * mm - y - size) / DOT)
    dots = _render(template, 203)[top : top + bitmap.shape[0], left : left + bitmap.shape[1]]
    assert np.array_equal(dots, bitmap)


def test_the_code_itself_is_unchanged():
    """Same content, same error correction: the same modules, only drawn larger."""
    bitmap, _size = _whole_dot_qr(URL, *_inner("box_40x30"))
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
def test_the_code_is_never_smaller_than_before_and_stays_on_the_label(template, url):
    inner_w, inner_h = _inner(template)
    x, y, size = _placed(template, url)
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


@pytest.mark.parametrize("template", TEMPLATES)
def test_the_code_reads_when_black_prints_a_dot_wider(template):
    """What thermal paper does to it, here on every side."""
    grown = cv2.erode(_render(template, 203), np.ones((3, 3), np.uint8))
    assert _decode(grown, 203) == URL


def test_black_areas_are_one_dot_narrower():
    bitmap = np.array(_whole_dot_qr(URL, *_inner("box_40x30"))[0]) == 0
    matrix = np.array(_make_qr(URL).get_matrix())
    full = np.kron(matrix, np.ones((4, 4), dtype=bool))
    # The top of a finder pattern: seven modules of black, two from the edge.
    assert full[8, 8:36].all() and not full[8, 36]
    assert bitmap[8, 8:35].all() and not bitmap[8, 35]
    assert bitmap[8:35, 8].all() and not bitmap[35, 8]
    # Grown back by that dot it is the full code again.
    grown = bitmap | np.roll(bitmap, 1, 0)
    assert np.array_equal(grown | np.roll(grown, 1, 1), full)


def test_a_label_without_an_address_still_prints():
    pdf = render_labels("box_40x30", [_label("")], monochrome=True)
    assert isinstance(next(iter_pdf_images(pdf, 203)), Image.Image)
