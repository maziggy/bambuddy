"""PDF spool label rendering.

Eight fixed templates:

- ``ams_holder_74x33`` — 74×33 mm single label, matches the printable label
  STL bundled with the Makerworld AMS Filament Label Holder (model 752566).
  Smaller variant — the visible window in the holder. One label per page.
- ``ams_holder_75x55`` — 75×55 mm single label, fits the cardstock-insert
  variant of the same holder. Roomier — swatch + QR + full text column.
- ``box_40x30``  — 40×30 mm single label, common DK/Brother roll size and a
  good fit for filament-bag/storage-bin labels (#809 follow-up). Roomy
  layout — swatch, QR, full text column with hex code.
- ``box_62x29``  — 62×29 mm single label, the size of Brother's DK-11209.
  One label per page.
- ``dymo_11352`` — 54×25 mm single label, DYMO 11352 return address labels
  (#4032). One label per page, printed through the DYMO driver.
- ``dymo_99012`` — 89×36 mm single label, DYMO 99012 and the transparent
  99013 address labels (#4032).
- ``avery_5160`` — US Letter sheet, 25.4×66.7 mm × 30 per sheet.
- ``avery_l7160`` — A4 sheet, 38.1×63.5 mm × 21 per sheet.

Beyond these, a sheet of any grid can be described at run time as a
``SheetLayout`` (#3296): page size, label size, columns and rows, margins and
gaps. The built-in sheets are ``SheetLayout`` values too.

A ``RollLayout`` (#3612) is one label per page sized for a label printer's
continuous tape: the length along the tape, and the tape's printable width.

The legacy ``ams_30x15`` preset (#809) was incorrect — the original 30×15 mm
dimension didn't fit any documented variant of model 752566. Replaced by the
two ``ams_holder_*`` presets above (#1426).

The renderer is decoupled from the Spool model: callers build a ``LabelData``
list from whatever source (local DB, Spoolman, future) so the same code path
works in both modes.

Layout principle, taken from the issue's user need (`#809`): the **spool ID**
is the most-recognisable field at arm's length and dominates the layout. Other
fields (brand, material, name, storage location) fill remaining space; the QR
code provides the round-trip back to ``/inventory?spool=<id>``.

Which of those appear is the caller's choice (#2981): ``fields`` names the
lines to print, and ``DEFAULT_LABEL_FIELDS`` is the set every label carried
before the choice existed. The label text is data only (numbers, units,
dates), never words, because the PDF is not translated.

``render_labels`` returns a PDF; ``pdf_to_pngs`` rasterises it page by page
for label-printer software that takes images.
"""

from __future__ import annotations

import io
import math
import unicodedata
from bisect import bisect_right
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from functools import lru_cache, partial
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, TypeVar

import qrcode
from PIL import Image
from reportlab.lib.colors import Color, HexColor, black, white
from reportlab.lib.pagesizes import A4, letter
from reportlab.lib.units import inch, mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas

from backend.app.services.label_printers.brother_ql_media import TAPES, TapeId, printable_width_mm

# Label text is printed in Liberation Sans, embedded in the PDF (#3553). The
# PDF base fonts (Helvetica) only cover Western European characters, so names
# in Polish, Czech, Cyrillic or Greek lost letters. Liberation Sans has the
# same letter widths as Helvetica, so the layout and truncation are unchanged.
#
# Liberation Sans has no Chinese, Japanese or Korean, so a name written in one
# printed as empty boxes, in the PDF and in the preview rasterised from it
# (#3560). A character the label font lacks is drawn in a fallback font
# instead: Droid Sans Fallback for Chinese and Japanese, and Noto Sans KR --
# cut down to Hangul, which Droid lacks -- for Korean. Only the characters a
# label uses are embedded. Neither has a bold or italic face, so CJK text in a
# bold or italic line prints regular.
_FONT_DIR = Path(__file__).resolve().parent.parent / "data" / "fonts"
FONT_REGULAR = "LabelSans"
FONT_BOLD = "LabelSans-Bold"
FONT_ITALIC = "LabelSans-Italic"
FONT_CJK = "LabelCJK"
FONT_HANGUL = "LabelHangul"
# Tried in this order for a character the label font cannot draw.
_FALLBACK_FONTS = (FONT_CJK, FONT_HANGUL)


def _register_fonts() -> None:
    registered = set(pdfmetrics.getRegisteredFontNames())
    for name, filename in (
        (FONT_REGULAR, "LiberationSans-Regular.ttf"),
        (FONT_BOLD, "LiberationSans-Bold.ttf"),
        (FONT_ITALIC, "LiberationSans-Italic.ttf"),
        (FONT_CJK, "DroidSansFallbackFull.ttf"),
        (FONT_HANGUL, "NotoSansKR-Hangul.ttf"),
    ):
        if name not in registered:
            pdfmetrics.registerFont(TTFont(name, str(_FONT_DIR / filename)))


_register_fonts()


def _has_glyph(font: str, ch: str) -> bool:
    # A TrueType font's character map, as reportlab parsed it on registration.
    return ord(ch) in pdfmetrics.getFont(font).face.charToGlyph  # pyright: ignore[reportAttributeAccessIssue]


def _font_runs(text: str, font: str) -> list[tuple[str, str]]:
    """Split ``text`` into (font, piece) runs: ``font`` wherever it has the
    character, else the first fallback that does (#3560). A character no font
    has stays with ``font``, which draws its missing-glyph box as before."""
    runs: list[tuple[str, str]] = []
    for ch in text:
        use = font
        if not _has_glyph(font, ch):
            use = next((f for f in _FALLBACK_FONTS if _has_glyph(f, ch)), font)
        if runs and runs[-1][0] == use:
            runs[-1] = (use, runs[-1][1] + ch)
        else:
            runs.append((use, ch))
    return runs


def _text_width(text: str, font: str, size: float) -> float:
    return sum(pdfmetrics.stringWidth(piece, f, size) for f, piece in _font_runs(text, font))


def _draw_text(c: rl_canvas.Canvas, x: float, y: float, text: str, font: str, size: float) -> None:
    """``drawString`` that switches to a fallback font for the characters
    ``font`` cannot draw, and leaves ``font`` set afterwards."""
    for f, piece in _font_runs(text, font):
        c.setFont(f, size)
        c.drawString(x, y, piece)
        x += pdfmetrics.stringWidth(piece, f, size)
    c.setFont(font, size)


def _new_canvas(buf: io.BytesIO, pagesize: tuple[float, float]) -> rl_canvas.Canvas:
    """A canvas whose default font is the label font, so the PDF does not
    carry an unused Helvetica resource."""
    # types-reportlab declares initialFontName as a float; reportlab takes a font name.
    return rl_canvas.Canvas(
        buf,
        pagesize=pagesize,
        initialFontName=FONT_REGULAR,  # pyright: ignore[reportArgumentType]
    )


TemplateName = Literal[
    "ams_holder_74x33",
    "ams_holder_75x55",
    "box_40x30",
    "box_62x29",
    "dymo_11352",
    "dymo_99012",
    "avery_5160",
    "avery_l7160",
]


LabelField = Literal[
    "brand",
    "material",
    "hex",
    "name",
    "location",
    "material_number",
    "temps",
    "weight",
    "note",
    "added",
    "qr",
    "spool_id",
]

# Top-to-bottom order of the text lines, and the order the picker lists them.
ALL_LABEL_FIELDS: tuple[LabelField, ...] = (
    "brand",
    "material",
    "hex",
    "name",
    "location",
    "material_number",
    "temps",
    "weight",
    "note",
    "added",
    "qr",
    "spool_id",
)

# What a label carried before the fields were selectable, so a request that
# names none prints exactly what it always did.
DEFAULT_LABEL_FIELDS: frozenset[LabelField] = frozenset(
    {"brand", "material", "hex", "name", "location", "qr", "spool_id"}
)


@dataclass
class LabelData:
    """Per-spool data needed to render a label.

    Decoupled from the SQLAlchemy model so the same renderer serves the local
    inventory and the Spoolman-backed inventory.
    """

    spool_id: int
    name: str
    material: str
    brand: str | None = None
    subtype: str | None = None
    rgba: str | None = None  # "RRGGBB" or "RRGGBBAA"; None → neutral grey
    extra_colors: list[str] | None = None  # additional hex colours (no '#')
    storage_location: str | None = None
    deeplink_url: str = ""  # what the QR encodes; caller composes it
    material_number: str | None = None
    nozzle_temp_min: int | None = None
    nozzle_temp_max: int | None = None
    label_weight: int | None = None  # advertised net weight, grams
    note: str | None = None
    added: date | None = None


def _temps_text(data: LabelData) -> str:
    """``220–240 °C``, or the one bound that is set."""
    lo, hi = data.nozzle_temp_min, data.nozzle_temp_max
    if lo and hi and lo != hi:
        return f"{lo}–{hi} °C"
    if lo or hi:
        return f"{lo or hi} °C"
    return ""


def _weight_text(data: LabelData) -> str:
    return f"{data.label_weight} g" if data.label_weight else ""


# ── Colour helpers ───────────────────────────────────────────────────────────


def _color_from_hex(hex_str: str | None, fallback: Color = HexColor(0x808080)) -> Color:
    """Parse an RRGGBB or RRGGBBAA string (no '#') into a ReportLab Color.

    Alpha is honoured so multi-colour spools with translucent overlays render
    correctly. Falls back to ``fallback`` for None / malformed input rather
    than raising — labels should always print.
    """
    if not hex_str:
        return fallback
    h = hex_str.lstrip("#").strip()
    if len(h) not in (6, 8):
        return fallback
    try:
        r = int(h[0:2], 16) / 255.0
        g = int(h[2:4], 16) / 255.0
        b = int(h[4:6], 16) / 255.0
        a = int(h[6:8], 16) / 255.0 if len(h) == 8 else 1.0
        return Color(r, g, b, alpha=a)
    except ValueError:
        return fallback


def _hex_code_label(rgba: str | None) -> str:
    """Format ``data.rgba`` as a printable ``#RRGGBB`` string for the label.

    Drops the alpha channel (printed labels can't show transparency) and
    upper-cases the hex digits to match the colour-picker convention used in
    the inventory UI. Returns an empty string for None / malformed input so
    the caller can ``if hex_code:`` skip drawing without an exception.
    """
    if not rgba:
        return ""
    h = rgba.lstrip("#").strip()
    if len(h) not in (6, 8):
        return ""
    rgb = h[:6]
    if not all(c in "0123456789abcdefABCDEF" for c in rgb):
        return ""
    return f"#{rgb.upper()}"


# ── QR generation ────────────────────────────────────────────────────────────


def _make_qr(payload: str, *, box_size: int = 4, border: int = 2) -> qrcode.QRCode:
    qr = qrcode.QRCode(
        version=None,
        # ERROR_CORRECT_L (7% recovery) rather than M (15%): a label QR only
        # needs to survive being scanned off clean stock, not physical damage,
        # and L encodes the same payload in a lower version (fewer, chunkier
        # modules). That extra module size is what makes the code printable on
        # low-resolution 203 dpi thermal printers, where M-level density bled
        # the modules together on small labels (#1870).
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=box_size,
        border=border,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    return qr


def _qr_png_bytes(payload: str, *, box_size: int = 4, border: int = 2) -> bytes:
    """Render ``payload`` as a tight QR PNG. Empty payload returns empty bytes
    so callers can skip drawing without checking ahead of time.
    """
    if not payload:
        return b""
    img = _make_qr(payload, box_size=box_size, border=border).make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ── Single-label drawing ─────────────────────────────────────────────────────


def _draw_swatch(c: rl_canvas.Canvas, x: float, y: float, w: float, h: float, data: LabelData) -> None:
    """Draw the colour swatch. Multi-colour spools use vertical stripes
    (matching the FilamentSwatch convention in the frontend)."""
    c.saveState()
    try:
        primary = _color_from_hex(data.rgba)
        extras = [_color_from_hex(h) for h in (data.extra_colors or []) if h]
        colors = [primary, *extras]

        if not colors:
            c.setFillColor(HexColor(0x808080))
            c.rect(x, y, w, h, stroke=0, fill=1)
            return

        stripe_w = w / len(colors)
        for i, col in enumerate(colors):
            c.setFillColor(col)
            c.rect(x + i * stripe_w, y, stripe_w, h, stroke=0, fill=1)

        # Thin black border so light-colour swatches stay visible on white labels.
        c.setStrokeColor(black)
        c.setLineWidth(0.3)
        c.rect(x, y, w, h, stroke=1, fill=0)
    finally:
        c.restoreState()


def _roomy_qr_size(inner_w: float, inner_h: float) -> float:
    """QR edge length (points) for the roomy layout.

    Historically a flat 20% of inner width, which on the narrowest label
    (box_40x30, ~37.6 mm inner) rendered a ~7.5 mm QR — at 203 dpi each module
    fell below ~2 dots and the code bled into itself on thermal printers
    (#1870). A 12 mm floor keeps small labels scannable; the code is still
    capped by the inner height, an 18 mm absolute max, and ~45% of inner width
    so it can't crowd out the text column on an ultra-narrow label.
    """
    return min(max(inner_w * 0.20, 12 * mm), inner_h, 18 * mm, inner_w * 0.45)


def _draw_qr(c: rl_canvas.Canvas, x: float, y: float, size: float, payload: str) -> None:
    """Embed a square QR at (x, y) with edge length ``size`` (in points)."""
    png = _qr_png_bytes(payload)
    if not png:
        return
    img = ImageReader(io.BytesIO(png))
    c.drawImage(img, x, y, width=size, height=size, mask="auto")


# The resolution a PDF or PNG label is made for: that of common label printers.
# Direct printing knows its printer's and passes that instead.
LABEL_DPI = 203
# The module a QR on a black-and-white label should have: four dots at 203 dpi.
_QR_MODULE = 4 * 72 / LABEL_DPI


def _whole_dot_qr(payload: str, inner_w: float, inner_h: float, dpi: int) -> tuple[Image.Image, float] | None:
    """The QR for a black-and-white label as (bitmap, edge length in points),
    each module a whole number of ``dpi`` dots and the bitmap one pixel a dot.
    A module that isn't prints one dot wider or narrower by turns, and the black
    of a thermal print grows into the narrow gaps, so phones fail to read it
    (#4056).

    A module is ``_QR_MODULE`` where that fits, else fewer dots; more where the
    code would be smaller than ``_roomy_qr_size``, which it never is. ``None``
    when there is nothing to encode or no whole number of dots fits.
    """
    if not payload:
        return None
    qr = _make_qr(payload)
    modules = qr.modules_count + 2 * qr.border
    dot = 72 / dpi
    smallest = _roomy_qr_size(inner_w, inner_h)
    largest = min(inner_h, inner_w * 0.45)
    # The small subtractions keep a whole number of dots from being rounded up,
    # and a code of exactly the smallest size from being refused.
    dots = math.ceil(max(_QR_MODULE, smallest / modules) / dot - 1e-6)
    while dots * modules * dot > largest:
        dots -= 1
    size = dots * modules * dot
    if size < smallest - 1e-6:
        return None
    qr.box_size = dots
    return qr.make_image(fill_color="black", back_color="white").get_image().convert("L"), size


def _snap_to_dots(c: rl_canvas.Canvas, x: float, y: float, size: float, dpi: int) -> tuple[float, float]:
    """Move a square at (x, y) left and up by less than a dot, onto the ``dpi``
    grid, which starts at the top left corner of the page."""
    page_h: float = c._pagesize[1]  # pyright: ignore[reportAttributeAccessIssue]
    dot = 72 / dpi
    # The small addition keeps a square that is on the grid where it is.
    left = math.floor(x / dot + 1e-6)
    top = math.floor((page_h - y - size) / dot + 1e-6)
    return left * dot, page_h - top * dot - size


def _draw_whole_dot_qr(c: rl_canvas.Canvas, x: float, y: float, size: float, image: Image.Image) -> None:
    """Draw the bitmap of ``_whole_dot_qr`` at a place from ``_snap_to_dots``.

    Its edges are drawn a fraction of a dot inside the dots they belong to,
    because a renderer takes in every dot an edge touches. That keeps the code
    dot for dot where the page is a whole number of dots, as every page with one
    label is (``_label_page_size``). A sheet is as large as its paper, and
    ``iter_pdf_images`` stretches it to whole dots by up to one: there a row or
    column of a code can still come out a dot wider.
    """
    dot = size / image.width
    near, far = 0.1 * dot, 0.45 * dot
    c.drawImage(ImageReader(image), x + near, y + far, width=size - near - far, height=size - near - far)


def _truncate_to_width(c: rl_canvas.Canvas, text: str, font: str, size: float, max_w: float) -> str:
    """Truncate ``text`` with an ellipsis so it fits within ``max_w`` points,
    measured in the fonts it will be drawn in."""
    if _text_width(text, font, size) <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_width(text[:mid] + ell, font, size) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell


def _is_wide(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in ("W", "F")


# Punctuation that never starts a line, nor ends one, in Chinese and Japanese.
_NO_LINE_START = frozenset("、。，．,.：；！？）】」』〉》〕｝ー々")
_NO_LINE_END = frozenset("（【「『〈《〔｛")


def _breaks_before(text: str, p: int) -> bool:
    """Whether a line may break before ``text[p]``."""
    if text[p] == " ":
        return True
    if text[p] in _NO_LINE_START or text[p - 1] in _NO_LINE_END:
        return False
    return _is_wide(text[p - 1]) or _is_wide(text[p])


def _wrap_to_width(c: rl_canvas.Canvas, text: str, font: str, size: float, max_w: float, max_lines: int) -> list[str]:
    """Break ``text`` into at most ``max_lines`` lines of ``max_w`` points
    (#3621). A line breaks at its last space, or next to a Chinese, Japanese
    or Korean character, which run on without spaces; a word too long for a
    line breaks inside it. What is left after the last line is cut with an
    ellipsis."""
    lines: list[str] = []
    rest = text
    while len(lines) < max_lines - 1 and _text_width(rest, font, size) > max_w:
        cut = 1  # at least one character a line, however narrow the column
        while cut < len(rest) and _text_width(rest[: cut + 1], font, size) <= max_w:
            cut += 1
        at = next((p for p in range(cut, 0, -1) if _breaks_before(rest, p)), cut)
        lines.append(rest[:at].rstrip())
        rest = rest[at:].lstrip()
    if rest:
        lines.append(_truncate_to_width(c, rest, font, size, max_w))
    return lines


# The most lines one row of the roomy layout may take.
_ROW_MAX_LINES = 3


def _draw_label(
    c: rl_canvas.Canvas,
    x: float,
    y: float,
    w: float,
    h: float,
    data: LabelData,
    monochrome: bool = False,
    fields: frozenset[LabelField] = DEFAULT_LABEL_FIELDS,
    dpi: int = LABEL_DPI,
) -> None:
    """Render one label inside the box (x, y, w, h). Origin is bottom-left.
    ``dpi`` is the printer's, for the QR of a monochrome label.

    The layout is picked by the label's size:

    - **Tight** (h < 20 mm): swatch on the left, three lines of text on the
      right (brand, material+subtype, big spool ID). No QR — at very small
      heights there is not enough horizontal room for swatch + text + QR
      without truncating away the user-need fields. Kept as the safety
      branch for any future ultra-small preset; the shipped templates all
      land in the roomy layout below.

    - **Roomy** (h >= 20 mm — AMS holder, box label, Avery sheets): swatch
      on the left, QR on the right, multi-line text in the middle column.
      Large spool ID anchored at bottom-left under the swatch so it stays
      readable at arm's length.

    In monochrome there is no swatch, and from 38 x 25 mm a third one takes the
    roomy one's place (#4056):

    - **Corner**: QR at the bottom right, spool ID at the top right, and text
      as large as the label has room for.
    """
    pad = 1.2 * mm
    inner_x, inner_y = x + pad, y + pad
    inner_w = w - 2 * pad
    inner_h = h - 2 * pad

    # Outer hairline border so labels are easy to cut out from blank stock.
    c.setStrokeColor(HexColor(0xCCCCCC))
    c.setLineWidth(0.4)
    c.rect(x, y, w, h, stroke=1, fill=0)

    is_tight = h < 20 * mm

    if is_tight:
        _draw_label_tight(c, x, y, w, h, inner_x, inner_y, inner_w, inner_h, pad, data, monochrome, fields)
    elif monochrome and w >= _CORNER_MIN_W and h >= _CORNER_MIN_H:
        _draw_label_corner(c, inner_x, inner_y, inner_w, inner_h, data, fields, dpi)
    else:
        _draw_label_roomy(c, x, y, w, h, inner_x, inner_y, inner_w, inner_h, pad, data, monochrome, fields, dpi)


def _draw_label_tight(
    c: rl_canvas.Canvas,
    x: float,
    y: float,
    w: float,
    h: float,
    inner_x: float,
    inner_y: float,
    inner_w: float,
    inner_h: float,
    pad: float,
    data: LabelData,
    monochrome: bool = False,
    fields: frozenset[LabelField] = DEFAULT_LABEL_FIELDS,
) -> None:
    """Tight layout (h < 20 mm). Swatch + brand/material/hex/ID, no QR.

    Only those four lines fit, so they are the only ``fields`` it honours;
    12 mm tape, too low for the ID under them, also prints the name (#3612).
    """
    # Monochrome: drop the colour swatch (see _draw_label_roomy) and give the
    # width to the text column (#1870).
    if monochrome:
        swatch_w = 0.0
    else:
        swatch_w = min(inner_h, inner_w * 0.35)
        swatch_y = inner_y + (inner_h - swatch_w) / 2
        _draw_swatch(c, inner_x, swatch_y, swatch_w, swatch_w, data)

    text_x = inner_x + swatch_w + pad
    text_w = inner_w - swatch_w - pad
    if text_w < 5 * mm:
        return  # Pathological — even the swatch barely fits.

    c.setFillColor(black)

    brand_size, sub_size, id_size = 6.5, 5, 13
    # 12 mm tape prints 9 mm (#3612): too low for the spool ID under the brand
    # and material lines, which it would print over. There the ID stands at the
    # right-hand end, on at most 40 % of the width, and the line this frees
    # below the material takes the name.
    id_beside = "spool_id" in fields and inner_h < brand_size + 0.6 + sub_size + id_size
    if id_beside:
        id_text = f"#{data.spool_id}"
        id_w = min(_text_width(id_text, FONT_BOLD, id_size), text_w * 0.4)
        id_size = id_w / _text_width(id_text, FONT_BOLD, 1)
        c.setFont(FONT_BOLD, id_size)
        c.drawString(text_x + text_w - id_w, inner_y + (inner_h - 0.72 * id_size) / 2, id_text)
        text_w -= id_w + pad

    # Top: brand — bumped to bold + larger per the #809 follow-up so it's the
    # easiest thing to read on a small AMS holder at arm's length.
    if data.brand and "brand" in fields:
        c.setFont(FONT_BOLD, brand_size)
        brand = _truncate_to_width(c, data.brand, FONT_BOLD, brand_size, text_w)
        _draw_text(c, text_x, y + h - pad - brand_size, brand, FONT_BOLD, brand_size)

    # Second line: material + subtype, small
    sub_line = " ".join(filter(None, [data.material, data.subtype])) if "material" in fields else ""
    sub_y_baseline = y + h - pad - brand_size - 0.6 - sub_size
    if sub_line:
        c.setFont(FONT_REGULAR, sub_size)
        sub_line = _truncate_to_width(c, sub_line, FONT_REGULAR, sub_size, text_w)
        _draw_text(c, text_x, sub_y_baseline, sub_line, FONT_REGULAR, sub_size)

    # Third line (when there's room): hex code, tiny — useful when the user
    # has multiple near-identical colours in the same material family.
    hex_code = _hex_code_label(data.rgba) if "hex" in fields else ""
    if id_beside:
        # One line is left. The name takes it, cut where the line ends, unless
        # it only repeats a line above; the hex code has it otherwise.
        name = data.name if "name" in fields and data.name not in (data.brand, data.subtype) else ""
        third = _truncate_to_width(c, name or hex_code, FONT_REGULAR, sub_size, text_w)
        if third:
            _draw_text(c, text_x, sub_y_baseline - 0.6 - sub_size, third, FONT_REGULAR, sub_size)
        return
    if hex_code:
        hex_size = 4.5
        hex_y = sub_y_baseline - 0.4 - hex_size
        # Don't render if it'd collide with the spool ID at the bottom.
        if hex_y > inner_y + 13:
            c.setFont(FONT_REGULAR, hex_size)
            c.drawString(text_x, hex_y, hex_code)

    # Bottom: BIG spool ID — the killer field at-a-glance.
    if "spool_id" not in fields:
        return
    c.setFont(FONT_BOLD, id_size)
    id_text = _truncate_to_width(c, f"#{data.spool_id}", FONT_BOLD, id_size, text_w)
    c.drawString(text_x, inner_y + 0.5, id_text)


# One line of text a label may carry: (field, text, font, size, gap below).
_Row = tuple[LabelField, str, str, float, float]


def _label_rows(data: LabelData, fields: frozenset[LabelField]) -> list[_Row]:
    """The text lines of a roomy label, top to bottom: the chosen ``fields``
    the spool has a value for."""
    name = data.name or ""
    # The name line is dropped when it only repeats the brand, or the subtype
    # already printed beside the material (a Spoolman filament named after
    # its colour yields both).
    repeats = {data.brand or ""}
    if "material" in fields and data.subtype:
        repeats.add(data.subtype)
    # (field, text, font, size, gap below). Sizes and gaps of the first five
    # are what the label has always used; the rest share the location's.
    rows: list[_Row] = [
        # Brand — bumped to bold + larger per the #809 follow-up.
        ("brand", data.brand or "", FONT_BOLD, 8, 1.2),
        ("material", " · ".join(filter(None, [data.material, data.subtype])), FONT_REGULAR, 7, 1.5),
        # Hex colour code — useful for telling near-identical material+colour
        # spools apart when the swatch is small or the user is colour-blind.
        ("hex", _hex_code_label(data.rgba), FONT_REGULAR, 6.5, 1.2),
        ("name", name if name not in repeats else "", FONT_BOLD, 9, 1.2),
        ("location", data.storage_location or "", FONT_ITALIC, 6.5, 1.2),
        ("material_number", data.material_number or "", FONT_REGULAR, 6.5, 1.2),
        ("temps", _temps_text(data), FONT_REGULAR, 6.5, 1.2),
        ("weight", _weight_text(data), FONT_REGULAR, 6.5, 1.2),
        ("note", data.note or "", FONT_ITALIC, 6.5, 1.2),
        ("added", data.added.isoformat() if data.added else "", FONT_REGULAR, 6.5, 1.2),
    ]

    return [row for row in rows if row[0] in fields and row[1]]


def _draw_monochrome_qr(
    c: rl_canvas.Canvas,
    right: float,
    bottom: float,
    inner_w: float,
    inner_h: float,
    payload: str,
    dpi: int,
    *,
    centred: bool,
) -> tuple[float, float]:
    """Draw the QR of a black-and-white label against ``right``, on ``bottom``
    or centred in the height. Returns where the text beside it ends, and its top
    edge. The label comes from a label printer, so the code is made of whole
    printer dots where they fit (#4056)."""
    whole_dots = _whole_dot_qr(payload, inner_w, inner_h, dpi)
    size = whole_dots[1] if whole_dots else _roomy_qr_size(inner_w, inner_h)
    x, y = right - size, bottom + ((inner_h - size) / 2 if centred else 0)
    if whole_dots:
        x, y = _snap_to_dots(c, x, y, size, dpi)
        _draw_whole_dot_qr(c, x, y, size, whole_dots[0])
        # The code carries its own blank border, so beside a larger one less is left.
        return x - 0.5 * mm, y + size
    _draw_qr(c, x, y, size, payload)
    return x - 1.5 * mm, y + size


# ── Corner layout (#4056) ────────────────────────────────────────────────────

# Lower labels have no room for the spool ID above the QR, narrower ones none
# for it beside the first lines.
_CORNER_MIN_W, _CORNER_MIN_H = 38 * mm, 25 * mm

# How much all text may grow or shrink, in percent. It grows where the label has
# room for it, shrinks a little to show a text in full, and further only to give
# every row its line.
_LARGEST_TEXT, _SMALLEST_FULL_TEXT, _SMALLEST_TEXT = 180, 85, 60
# Where rows also shrink on their own, all text shrinks this far to show everything:
# below it the smallest rows would be under ``_MIN_VALUE_SIZE``.
_SMALLEST_UNCUT_TEXT = 70
# A long material shrinks to this size on its own rather than hold back the others.
_MIN_MATERIAL_SIZE = 6.0
# Where something has to be cut, each row first shrinks to this size on its own:
# a value that means nothing without its end, such as a date; the name; the rest.
_MIN_VALUE_SIZE, _MIN_NAME_SIZE, _MIN_ROW_SIZE = 4.5, 6.75, 5.0

# Short values that may share a line with the one before them.
_SHORT_FIELDS: frozenset[LabelField] = frozenset({"material", "hex", "material_number", "temps", "weight", "added"})
# Of those, the ones that shrink rather than lose their end.
_EXACT_FIELDS: frozenset[LabelField] = frozenset({"hex", "material_number", "temps", "weight", "added"})


@dataclass(frozen=True)
class _CornerSpace:
    """Where text may go on a corner label: from ``left`` to ``right``, short of
    what is in the top right corner and in the bottom right one."""

    left: float
    right: float
    top: float
    floor: float
    # Text beside the upper corner, down to its bottom, ends here.
    upper_text_right: float
    upper_bottom: float
    # Text beside the lower corner, up to its top, ends here.
    lower_text_right: float
    lower_top: float

    def width(self, baseline: float, size: float) -> float:
        right = self.right
        # From the top of a capital to the bottom of a "g".
        if baseline + 0.75 * size > self.upper_bottom - 1:
            right = min(right, self.upper_text_right)
        if baseline - 0.22 * size < self.lower_top:
            right = min(right, self.lower_text_right)
        return right - self.left


@dataclass(frozen=True)
class _TextPlan:
    lines: list[tuple[float, str, str, float]]  # (baseline, text, font, size)
    missing: float  # how much is cut: the missing part of each row, summed up
    placed: bool  # every row has a line

    @property
    def full(self) -> bool:
        """Every row is there, and nothing is cut."""
        return self.placed and not self.missing


# The size of the spool ID, the space beside it, and the text there.
_CornerPlan = tuple[float, _CornerSpace, _TextPlan]


@lru_cache(maxsize=1024)
def _char_ends(text: str, font: str) -> tuple[float, ...]:
    """Where each character of ``text`` ends at size 1, from 0. Widths grow with
    the size, so a text is measured once for all the sizes it is tried at."""
    ends = [0.0]
    for f, piece in _font_runs(text, font):
        for ch in piece:
            ends.append(ends[-1] + pdfmetrics.stringWidth(ch, f, 1))
    return tuple(ends)


def _chars_that_fit(text: str, font: str, size: float, width: float, start: int) -> int:
    """The end of the longest piece of ``text`` from ``start`` within ``width``."""
    ends = _char_ends(text, font)
    # The tolerance keeps a text of exactly this width from being cut by a rounding error.
    return bisect_right(ends, ends[start] + (width + 0.001) / size, lo=start + 1) - 1


# Inside a web address, a storage path or a joined word, a line may also break
# after one of these.
_BREAK_AFTER = frozenset("-/_.")


def _line_may_break(text: str, p: int) -> bool:
    """Whether a line of the corner layout may break before ``text[p]``: where
    ``_breaks_before`` allows it, and after a hyphen, slash, underscore or dot
    in a word, but not in a number such as 1.75."""
    if _breaks_before(text, p):
        return True
    if text[p - 1] not in _BREAK_AFTER or text[p] == " ":
        return False
    return not (text[p - 1] == "." and text[p].isdigit())


def _plan_row(
    text: str, font: str, size: float, gap: float, cursor: float, space: _CornerSpace, most: int
) -> tuple[list[tuple[float, str, str, float]], int]:
    """Break ``text`` into at most ``most`` lines below ``cursor``, each as wide
    as ``space`` is there. Returns them and how many characters are missing.
    A line breaks at a space or where ``_line_may_break`` allows it. A word too
    long for a whole line breaks inside it, with a hyphen between two letters,
    as long as the row has a line left. Only on its last line is the text cut,
    with an ellipsis."""
    lines: list[tuple[float, str, str, float]] = []
    start = 0
    for left in range(most - 1, -1, -1):
        baseline = cursor - size
        width = space.width(baseline, size)
        end = _chars_that_fit(text, font, size, width, start)
        if end == len(text):
            return [*lines, (baseline, text[start:], font, size)], 0
        at = next((p for p in range(end, start, -1) if _line_may_break(text, p)), None) if left else None
        piece = text[start:at].rstrip() if at is not None else ""
        if at is None and left and end > start:
            # No break in the line: the word is longer than it, so it breaks inside.
            at, piece = end, text[start:end]
            if text[end - 1].isalpha() and text[end].isalpha():
                hyphened = _chars_that_fit(text, font, size, width - _char_ends("-", font)[-1] * size, start)
                if hyphened > start:
                    at, piece = hyphened, text[start:hyphened] + ("-" if text[hyphened - 1].isalpha() else "")
        if at is None:
            end = _chars_that_fit(text, font, size, width - _char_ends("…", font)[-1] * size, start)
            return [*lines, (baseline, text[start:end].rstrip() + "…", font, size)], len(text) - end
        lines.append((baseline, piece, font, size))
        start = at + len(text[at:]) - len(text[at:].lstrip())
        cursor = baseline - gap
    return lines, len(text) - start


def _plan_text(rows: list[_Row], space: _CornerSpace, percent: int, *, share: bool, cut: bool) -> _TextPlan:
    """Lay ``rows`` out at ``percent`` of their size. With ``share``, short
    neighbouring values stand on one line where they fit it. With ``cut``, the
    caller takes a plan that cuts text, so a row shrinks before it is cut."""
    scale = percent / 100
    lines: list[tuple[float, str, str, float]] = []
    missing = 0.0
    cursor = space.top
    i = 0
    while i < len(rows):
        field, text, font, size, gap = rows[i]
        size, gap = size * scale, gap * scale
        i += 1
        if share and field in _SHORT_FIELDS:
            width = space.width(cursor - size, size)
            while i < len(rows) and rows[i][0] in _SHORT_FIELDS:
                joined = f"{text} · {rows[i][1]}"
                if _char_ends(joined, font)[-1] * size > width:
                    break
                text = joined
                i += 1

        smallest = size
        if cut:
            smallest = _smallest_cut_size(field)
        elif field == "material":
            smallest = _MIN_MATERIAL_SIZE
        smallest = min(size, smallest)

        # Enlarged text stays in one piece, but for a name on two lines.
        most = _ROW_MAX_LINES if percent <= 100 or field == "note" else 2 if field == "name" else 1
        below = sum((s + g) * scale for _f, _t, _fo, s, g in rows[i:])
        while True:
            if cursor - size < space.floor - 0.001:
                return _TextPlan(lines, missing, placed=False)
            room = 1
            while (
                room < most and field not in _EXACT_FIELDS and cursor - (room + 1) * (size + gap) - below >= space.floor
            ):
                room += 1
            row_lines, row_missing = _plan_row(text, font, size, gap, cursor, space, room)
            if not row_missing or size <= smallest:
                break
            size = max(smallest, size - 0.25)
        missing += row_missing / len(text)
        lines += row_lines
        cursor = row_lines[-1][0] - gap
    return _TextPlan(lines, missing, placed=True)


def _smallest_cut_size(field: LabelField) -> float:
    """The size a row shrinks to on its own before it is cut."""
    return _MIN_VALUE_SIZE if field in _EXACT_FIELDS else _MIN_NAME_SIZE if field == "name" else _MIN_ROW_SIZE


def _has_word_wider_than(width: float, text: str, font: str, size: float) -> bool:
    """Whether ``text`` has a piece no line may break in that is too long for a
    line of ``width``."""
    ends = _char_ends(text, font)
    breaks = [0, *(p for p in range(1, len(text)) if _line_may_break(text, p)), len(text)]
    return any((ends[b] - ends[a]) * size > width for a, b in pairwise(breaks))


_Plan = TypeVar("_Plan")


def _largest_text(smallest: int, largest: int, plan: Callable[[int], _Plan | None]) -> _Plan | None:
    """The plan for the largest text, in steps of 5 percent, that ``plan`` has
    one for, if it has one for the ``smallest``. Found by halving, as text that
    fits at one size nearly always fits at smaller ones."""
    best = plan(smallest)
    if best is None:
        return None
    low, high = 0, (largest - smallest) // 5
    while low < high:
        middle = (low + high + 1) // 2
        larger = plan(smallest + 5 * middle)
        if larger is None:
            high = middle - 1
        else:
            low, best = middle, larger
    return best


def _draw_label_corner(
    c: rl_canvas.Canvas,
    inner_x: float,
    inner_y: float,
    inner_w: float,
    inner_h: float,
    data: LabelData,
    fields: frozenset[LabelField],
    dpi: int,
) -> None:
    """Black-and-white layout from 38 x 25 mm: QR at the bottom right, spool ID
    at the top right, so the lines above the QR have the width of the label
    (#4056). Without a QR the spool ID takes its corner, beside the short values
    at the end.

    The text is as large as the label has room for. Only where it is tight do
    short neighbouring values share a line, and the spool ID is smaller. What
    still does not fit is cut, but every row keeps a line, and the ID and the
    shared lines give way only where that shows more."""
    left, right, top = inner_x + 1.5 * mm, inner_x + inner_w, inner_y + inner_h
    qr_text_right, qr_top = right, inner_y
    has_qr = "qr" in fields and bool(data.deeplink_url)
    if has_qr:
        qr_text_right, qr_top = _draw_monochrome_qr(
            c, right, inner_y, inner_w, inner_h, data.deeplink_url, dpi, centred=False
        )
    c.setFillColor(black)

    rows = _label_rows(data, fields)
    id_text = f"#{data.spool_id}" if "spool_id" in fields else ""

    def id_place(id_size: float) -> tuple[float, float]:
        id_w, id_h = _text_width(id_text, FONT_BOLD, id_size), 0.72 * id_size
        if not has_qr:
            return right - id_w, inner_y
        # Above the QR, or left of one that fills the height.
        return (right if top - id_h >= qr_top else qr_text_right) - id_w, top - id_h

    def space_beside(id_size: float) -> _CornerSpace:
        if not id_text:
            return _CornerSpace(left, right, top, inner_y, right, top + id_size, qr_text_right, qr_top)
        id_x, id_y = id_place(id_size)
        text_right = id_x - 1.5 * mm
        if not has_qr:
            return _CornerSpace(left, right, top, inner_y, right, top, text_right, inner_y + 0.72 * id_size)
        return _CornerSpace(left, right, top, inner_y, text_right, id_y, qr_text_right, qr_top)

    def plan() -> _CornerPlan:
        # In order: lines of their own, shared lines, a smaller ID, smaller text.
        for smallest, largest in ((100, _LARGEST_TEXT), (_SMALLEST_FULL_TEXT, 95)):
            for id_size in (16.0, 12.5):
                space = space_beside(id_size)
                for share in (False, True):

                    def in_full(percent: int, space: _CornerSpace = space, share: bool = share) -> _TextPlan | None:
                        text = _plan_text(rows, space, percent, share=share, cut=False)
                        return text if text.full else None

                    if text := _largest_text(smallest, largest, in_full):
                        return id_size, space, text

        # Something is too long for that, so each row may also shrink on its own.
        layouts = [(id_size, space_beside(id_size), share) for id_size in (16.0, 12.5) for share in (False, True)]

        def least_cut(percent: int) -> _CornerPlan | None:
            # Of equals the first, so the spool ID gets smaller and values share
            # a line only where that shows more.
            plans = [
                (id_size, space, _plan_text(rows, space, percent, share=share, cut=True))
                for id_size, space, share in layouts
            ]
            return min((p for p in plans if p[2].placed), key=lambda p: p[2].missing, default=None)

        def uncut(percent: int) -> _CornerPlan | None:
            for id_size, space, share in layouts:
                text = _plan_text(rows, space, percent, share=share, cut=True)
                if text.full:
                    return id_size, space, text
            return None

        # The largest text that shows everything, tried from the top: here a size
        # may show everything where a larger and a smaller one do not. A word too
        # long for a line beside the code, such as a web address, breaks inside
        # rather than make all the other text small.
        too_long = any(
            _has_word_wider_than(qr_text_right - left, text, font, _smallest_cut_size(field))
            for field, text, font, _size, _gap in rows
        )
        if not too_long and (found := uncut(_SMALLEST_UNCUT_TEXT)):
            for percent in range(100, _SMALLEST_UNCUT_TEXT, -5):
                if larger := uncut(percent):
                    return larger
            return found
        if found := least_cut(100):
            return found

        # Not even every row has a line, so give them all the room there is.
        id_size, space, share = layouts[-1]

        def placed(percent: int) -> _TextPlan | None:
            text = _plan_text(rows, space, percent, share=share, cut=True)
            return text if text.placed else None

        text = _largest_text(_SMALLEST_TEXT, 95, placed)
        return id_size, space, text or _plan_text(rows, space, _SMALLEST_TEXT, share=share, cut=True)

    id_size, space, text = plan()
    for baseline, line, font, size in text.lines:
        _draw_text(c, space.left, baseline, line, font, size)
    if id_text:
        c.setFont(FONT_BOLD, id_size)
        c.drawString(*id_place(id_size), id_text)


def _draw_label_roomy(
    c: rl_canvas.Canvas,
    x: float,
    y: float,
    w: float,
    h: float,
    inner_x: float,
    inner_y: float,
    inner_w: float,
    inner_h: float,
    pad: float,
    data: LabelData,
    monochrome: bool = False,
    fields: frozenset[LabelField] = DEFAULT_LABEL_FIELDS,
    dpi: int = LABEL_DPI,
) -> None:
    """Box-label / Avery layout. Swatch left, QR right, text middle."""
    # Swatch: full inner height, ~18% of inner width but capped so we never
    # eat the text column on extreme aspect ratios. Omitted entirely in
    # monochrome mode — on a B&W thermal printer a colour block prints as a
    # muddy grey that conveys nothing, so we reclaim the space for text and
    # rely on the hex-code line to carry the colour (#1870, requested by
    # @Geoff-S). The hex code already renders below whenever rgba is set.
    if monochrome:
        swatch_w = 0.0
    else:
        swatch_w = min(inner_w * 0.18, inner_h, 16 * mm)
        _draw_swatch(c, inner_x, inner_y, swatch_w, inner_h, data)

    # Without the QR the text column runs to the right-hand padding.
    if "qr" in fields:
        if monochrome:
            text_right, _ = _draw_monochrome_qr(
                c, x + w - pad, inner_y, inner_w, inner_h, data.deeplink_url, dpi, centred=True
            )
        else:
            qr_size = _roomy_qr_size(inner_w, inner_h)
            qr_x = x + w - pad - qr_size
            qr_y = inner_y + (inner_h - qr_size) / 2
            _draw_qr(c, qr_x, qr_y, qr_size, data.deeplink_url)
            text_right = qr_x - 1.5 * mm
    else:
        text_right = inner_x + inner_w

    text_x = inner_x + swatch_w + 1.5 * mm
    text_w = text_right - text_x
    if text_w < 8 * mm:
        return

    c.setFillColor(black)

    # Spool ID — anchored at the bottom of the text column, big and bold. The
    # lines above stop short of it rather than print over it.
    id_size = 16
    show_id = "spool_id" in fields
    floor_y = inner_y + 0.5 + id_size if show_id else inner_y

    active = _label_rows(data, fields)
    top_y = y + h - pad

    def name_gets_a_line(candidates: list[_Row]) -> bool:
        # A row continues on further lines only while every row below it keeps
        # its own (#3621), so where the lines run out each row above the name
        # takes exactly one.
        cursor = top_y
        for field, _text, _font, size, gap in candidates:
            if cursor - size < floor_y:
                return False
            if field == "name":
                return True
            cursor -= size + gap
        return False

    # On a short label the lines run out before the name. The name tells the
    # user more than the hex code above it, so the code gives way (#3612).
    # Only then: a name that has its first line is cut or continued as on
    # every other label, and the hex code stays.
    if any(row[0] == "name" for row in active) and not name_gets_a_line(active):
        without_hex = [row for row in active if row[0] != "hex"]
        if name_gets_a_line(without_hex):
            active = without_hex

    cursor_y = top_y
    for i, (_field, text, font, size, gap) in enumerate(active):
        if cursor_y - size < floor_y:
            break
        # A row too wide for the column continues on further lines, as long
        # as every row below it still gets a line of its own (#3621).
        below = sum(s + g for _f, _t, _fo, s, g in active[i + 1 :])
        room = 1
        while room < _ROW_MAX_LINES and cursor_y - (room + 1) * (size + gap) - below >= floor_y:
            room += 1
        for line in _wrap_to_width(c, text, font, size, text_w, room):
            c.setFont(font, size)
            cursor_y -= size
            _draw_text(c, text_x, cursor_y, line, font, size)
            cursor_y -= gap

    if show_id:
        c.setFont(FONT_BOLD, id_size)
        id_text = _truncate_to_width(c, f"#{data.spool_id}", FONT_BOLD, id_size, text_w)
        c.drawString(text_x, inner_y + 0.5, id_text)


# ── Template entry points ────────────────────────────────────────────────────

# Draws one label of any kind into the box (canvas, x, y, w, h, data,
# monochrome, fields). ``None`` draws a spool label (``_draw_label``, looked up
# when called); project labels (#3655) bring their own, and the templates,
# sheets and pages are shared.
DrawLabel = Callable[[rl_canvas.Canvas, float, float, float, float, Any, bool, frozenset[Any]], None]

PageSize = Literal["a4", "letter", "4x6"]

# "4x6" is portrait 4 × 6 inch thermal label stock (#4069).
_PAGE_SIZES: dict[str, tuple[float, float]] = {"a4": A4, "letter": letter, "4x6": (4 * inch, 6 * inch)}
# The same pages in millimetres, for the fit check. Written out rather than
# derived from the points above so the dialog (labelSheetLayout.ts) can use the
# very same numbers: letter[0] / mm is 215.8999…, not 215.9.
PAGE_SIZES_MM: dict[str, tuple[float, float]] = {
    "a4": (210.0, 297.0),
    "letter": (215.9, 279.4),
    "4x6": (101.6, 152.4),
}

# Bounds on a sheet layout (#3296). The minimum label is what the roomy layout
# can fill: from 20 mm tall a label leaves the tight layout (which drops the QR
# and most lines), and from 40 mm wide the text column beside the colour swatch
# and the QR holds a four-digit spool ID at full size, at any height — the same
# width as the smallest built-in label. The rest stops a typo asking for a
# 10 000-label page.
MIN_LABEL_W_MM = 40.0
MIN_LABEL_H_MM = 20.0
MAX_LENGTH_MM = 300.0
MAX_COLS = 20
MAX_ROWS = 40
# Rounding slack when checking that the grid fits the page: a sheet measured in
# inches converts to millimetres with a few hundredths to spare either way.
_FIT_TOLERANCE_MM = 0.01


@dataclass(frozen=True)
class SheetLayout:
    """A sheet of identical labels in a grid: the built-in Avery templates and
    any custom sheet a user describes (#3296). Lengths are in millimetres."""

    page: PageSize
    label_w_mm: float
    label_h_mm: float
    cols: int
    rows: int
    top_mm: float
    left_mm: float
    col_gap_mm: float = 0.0
    row_gap_mm: float = 0.0

    @property
    def capacity(self) -> int:
        return self.cols * self.rows

    @property
    def page_size(self) -> tuple[float, float]:
        """Page size in points, as ReportLab takes it."""
        return _PAGE_SIZES[self.page]

    def problem(self) -> str | None:
        """Why this layout can't be printed, or ``None`` when it can."""
        if self.page not in PAGE_SIZES_MM:
            return f"Unknown page size: {self.page!r}"
        if self.label_w_mm < MIN_LABEL_W_MM or self.label_h_mm < MIN_LABEL_H_MM:
            return f"Labels must be at least {MIN_LABEL_W_MM:g} mm wide and {MIN_LABEL_H_MM:g} mm tall"
        lengths = (self.label_w_mm, self.label_h_mm, self.top_mm, self.left_mm, self.col_gap_mm, self.row_gap_mm)
        if max(lengths) > MAX_LENGTH_MM:
            return f"Sizes, margins and gaps can be at most {MAX_LENGTH_MM:g} mm"
        if not 1 <= self.cols <= MAX_COLS:
            return f"Columns must be between 1 and {MAX_COLS}"
        if not 1 <= self.rows <= MAX_ROWS:
            return f"Rows must be between 1 and {MAX_ROWS}"
        if min(self.top_mm, self.left_mm, self.col_gap_mm, self.row_gap_mm) < 0:
            return "Margins and gaps must not be negative"
        page_w_mm, page_h_mm = PAGE_SIZES_MM[self.page]
        grid_w = self.left_mm + self.cols * self.label_w_mm + (self.cols - 1) * self.col_gap_mm
        grid_h = self.top_mm + self.rows * self.label_h_mm + (self.rows - 1) * self.row_gap_mm
        if grid_w > page_w_mm + _FIT_TOLERANCE_MM:
            return f"The labels are {grid_w:.2f} mm wide with the left margin, but the page is {page_w_mm:.1f} mm"
        if grid_h > page_h_mm + _FIT_TOLERANCE_MM:
            return f"The labels are {grid_h:.2f} mm tall with the top margin, but the page is {page_h_mm:.1f} mm"
        return None


# Label length along a roll's tape (#3612). From 20 mm the roomy layout's text
# column fits; 200 mm is far beyond any spool label.
ROLL_MIN_LENGTH_MM = 20.0
ROLL_MAX_LENGTH_MM = 200.0


@dataclass(frozen=True)
class RollLayout:
    """One label per page on a label printer's continuous or die-cut media (#3612).

    Always drawn landscape, so what is rendered is what the printer prints. A
    label at least as long as the tape is wide reads along the tape
    (``length_mm`` wide, the printable width tall). A shorter one reads across
    the tape (the printable width wide, ``length_mm`` tall): a 20 mm cut of
    50 mm tape is a 47 x 20 mm label, not a 20 x 47 mm strip."""

    tape: TapeId
    length_mm: float

    def __post_init__(self) -> None:
        spec = TAPES.get(self.tape)
        if spec is not None and spec.printable_length_mm is not None:
            object.__setattr__(self, "length_mm", spec.printable_length_mm)

    @property
    def across_tape(self) -> bool:
        """The text runs across the tape: the page is printed as drawn, not turned."""
        return self.length_mm < printable_width_mm(self.tape)

    @property
    def label_size_mm(self) -> tuple[float, float]:
        width = printable_width_mm(self.tape)
        return (width, self.length_mm) if self.across_tape else (self.length_mm, width)

    def problem(self) -> str | None:
        """Why this roll can't be printed, or ``None`` when it can."""
        if self.tape not in TAPES:
            return f"Unknown tape: {self.tape!r}"
        if not ROLL_MIN_LENGTH_MM <= self.length_mm <= ROLL_MAX_LENGTH_MM:
            return f"The label length must be between {ROLL_MIN_LENGTH_MM:g} and {ROLL_MAX_LENGTH_MM:g} mm"
        return None


@dataclass(frozen=True)
class IppLayout:
    """One exact-size PDF page per label. The queue handles margins and orientation."""

    label_size_mm: tuple[float, float]


# A built-in template name, or a sheet or roll layout supplied at run time.
Template = TemplateName | SheetLayout | RollLayout | IppLayout

# (label_w_mm, label_h_mm) for single-label-per-page templates.
_SINGLE_LABEL_SIZES_MM: dict[str, tuple[float, float]] = {
    "ams_holder_74x33": (74.0, 33.0),
    "ams_holder_75x55": (75.0, 55.0),
    "box_40x30": (40.0, 30.0),
    "box_62x29": (62.0, 29.0),
    "dymo_11352": (54.0, 25.0),
    "dymo_99012": (89.0, 36.0),
}

_SHEET_TEMPLATES: dict[str, SheetLayout] = {
    "avery_5160": SheetLayout("letter", 66.675, 25.4, 3, 10, top_mm=12.7, left_mm=4.76, col_gap_mm=3.175),
    "avery_l7160": SheetLayout("a4", 63.5, 38.1, 3, 7, top_mm=15.15, left_mm=7.0, col_gap_mm=2.5),
}


def _sheet_layout(template: Template) -> SheetLayout | None:
    if isinstance(template, (RollLayout, IppLayout)):
        return None
    if isinstance(template, SheetLayout):
        return template
    return _SHEET_TEMPLATES.get(template)


def _template_title(template: Template) -> str:
    if isinstance(template, IppLayout):
        w, h = template.label_size_mm
        return f"IPP {w:g} × {h:g} mm"
    if isinstance(template, RollLayout):
        spec = TAPES[template.tape]
        if spec.media_length_mm:
            return f"{spec.tape_mm} × {spec.media_length_mm} mm die-cut"
        return f"{template.tape} mm roll"
    return "custom sheet" if isinstance(template, SheetLayout) else template


def _label_page_size(template: Template, whole_dots: bool, dpi: int) -> tuple[float, float]:
    """Page size in points for one label of ``template`` on a page of its own.

    With ``whole_dots``, for a black-and-white spool label, that is a whole
    number of ``dpi`` dots, so that the page isn't stretched when it is
    rasterised and its QR stays dot for dot (#4056). Rounded up, as the raster
    always was, so a label is never lower or narrower than the size its layout
    is chosen by. A sheet's cell keeps its size, which is what the sheet prints."""
    w, h = (side_mm * mm for side_mm in label_size_mm(template))
    if isinstance(template, IppLayout) or not whole_dots or get_sheet_capacity(template) is not None:
        return w, h
    dot = 72 / dpi
    # The small subtraction keeps a whole number of dots from being rounded up.
    return math.ceil(w / dot - 1e-6) * dot, math.ceil(h / dot - 1e-6) * dot


def _render_single_label_pdf(
    template: TemplateName | RollLayout | IppLayout,
    data_list: Sequence[Any],
    monochrome: bool = False,
    fields: frozenset[Any] = DEFAULT_LABEL_FIELDS,
    *,
    draw: DrawLabel | None = None,
    subject: str = "spool",
    dpi: int = LABEL_DPI,
) -> bytes:
    page_w, page_h = _label_page_size(template, monochrome and draw is None, dpi)

    buf = io.BytesIO()
    c = _new_canvas(buf, (page_w, page_h))
    c.setTitle(f"Bambuddy {subject} labels ({_template_title(template)})")

    for data in data_list:
        (draw or partial(_draw_label, dpi=dpi))(c, 0, 0, page_w, page_h, data, monochrome, fields)
        c.showPage()

    c.save()
    return buf.getvalue()


def label_size_mm(template: Template) -> tuple[float, float]:
    """(width, height) of one label of ``template`` — a sheet's cell size, or a
    roll label's length and the tape's printable width."""
    if isinstance(template, (RollLayout, IppLayout)):
        return template.label_size_mm
    if isinstance(template, SheetLayout):
        return template.label_w_mm, template.label_h_mm
    if template in _SHEET_TEMPLATES:
        layout = _SHEET_TEMPLATES[template]
        return layout.label_w_mm, layout.label_h_mm
    if template in _SINGLE_LABEL_SIZES_MM:
        return _SINGLE_LABEL_SIZES_MM[template]
    raise ValueError(f"Unknown label template: {template!r}")


def get_sheet_capacity(template: Template) -> int | None:
    """Return the number of slots on a sheet template, or ``None`` for roll labels."""
    layout = _sheet_layout(template)
    return None if layout is None else layout.capacity


def sheet_page_count(template: Template, label_count: int, starting_position: int = 1) -> int | None:
    """Pages a sheet template prints ``label_count`` labels on, or ``None`` for
    roll labels (one label-sized page each)."""
    capacity = get_sheet_capacity(template)
    if capacity is None:
        return None
    return -(-(starting_position - 1 + label_count) // capacity)


def _render_sheet_pdf(
    layout: SheetLayout,
    title: str,
    data_list: Sequence[Any],
    monochrome: bool,
    starting_position: int,
    fields: frozenset[Any] = DEFAULT_LABEL_FIELDS,
    *,
    draw: DrawLabel | None = None,
    subject: str = "spool",
    dpi: int = LABEL_DPI,
) -> bytes:
    problem = layout.problem()
    if problem:
        raise ValueError(problem)
    page_size = layout.page_size
    page_w, page_h = page_size
    cols = layout.cols

    label_w = layout.label_w_mm * mm
    label_h = layout.label_h_mm * mm
    top_margin = layout.top_mm * mm
    left_margin = layout.left_mm * mm
    col_gap = layout.col_gap_mm * mm
    row_gap = layout.row_gap_mm * mm

    buf = io.BytesIO()
    c = _new_canvas(buf, page_size)
    c.setTitle(f"Bambuddy {subject} labels ({title})")

    per_page = layout.capacity
    if starting_position < 1 or starting_position > per_page:
        raise ValueError(f"Starting position must be between 1 and {per_page} for {title}")

    data_index = 0
    page_number = 0
    while data_index < len(data_list):
        slot_offset = starting_position - 1 if page_number == 0 else 0
        page_capacity = per_page - slot_offset
        chunk = data_list[data_index : data_index + page_capacity]
        for idx, data in enumerate(chunk):
            slot_index = slot_offset + idx
            row = slot_index // cols
            col = slot_index % cols
            x = left_margin + col * (label_w + col_gap)
            y = page_h - top_margin - (row + 1) * label_h - row * row_gap
            (draw or partial(_draw_label, dpi=dpi))(c, x, y, label_w, label_h, data, monochrome, fields)
        c.showPage()
        data_index += len(chunk)
        page_number += 1

    c.save()
    return buf.getvalue()


def render_labels(
    template: Template,
    data_list: Sequence[Any],
    *,
    monochrome: bool = False,
    starting_position: int = 1,
    fields: frozenset[Any] = DEFAULT_LABEL_FIELDS,
    draw: DrawLabel | None = None,
    subject: str = "spool",
    dpi: int = LABEL_DPI,
) -> bytes:
    """Render ``data_list`` to a PDF using ``template``: a built-in template
    name, or a ``SheetLayout`` for a custom sheet (#3296). Returns bytes.

    Empty ``data_list`` still produces a valid (empty) PDF — callers should
    short-circuit beforehand if that's not desired.

    ``monochrome`` drops the colour swatch (which prints as a useless grey block
    on black-and-white thermal printers) and reclaims the space for text; the
    hex-code line still carries the colour. See #1870.

    ``starting_position`` is one-based and applies only to the first page of a
    sheet template. Later pages always begin at the first slot.

    ``fields`` names the lines to print (#2981); see ``ALL_LABEL_FIELDS``.

    ``draw`` draws one label and ``subject`` names them in the PDF title: a
    spool label by default, a project label with the project renderer's
    (#3655).

    ``dpi`` is the resolution a monochrome spool label is printed at, so that
    its page and QR are made of whole dots (#4056). The default suits a PDF,
    which doesn't know its printer.
    """
    kind = {"draw": draw, "subject": subject, "dpi": dpi}
    if isinstance(template, (RollLayout, IppLayout)):
        problem = template.problem() if isinstance(template, RollLayout) else None
        if problem:
            raise ValueError(problem)
        if starting_position != 1:
            raise ValueError("Starting position is only supported for sheet label templates")
        return _render_single_label_pdf(template, data_list, monochrome, fields, **kind)
    if isinstance(template, SheetLayout):
        return _render_sheet_pdf(
            template, _template_title(template), data_list, monochrome, starting_position, fields, **kind
        )
    if template in _SHEET_TEMPLATES:
        return _render_sheet_pdf(
            _SHEET_TEMPLATES[template], template, data_list, monochrome, starting_position, fields, **kind
        )
    if template in _SINGLE_LABEL_SIZES_MM:
        if starting_position != 1:
            raise ValueError("Starting position is only supported for sheet label templates")
        return _render_single_label_pdf(template, data_list, monochrome, fields, **kind)
    raise ValueError(f"Unknown label template: {template!r}")


def render_label_preview_pdf(
    template: Template,
    data: Any,
    *,
    monochrome: bool = False,
    fields: frozenset[Any] = DEFAULT_LABEL_FIELDS,
    draw: DrawLabel | None = None,
    dpi: int = LABEL_DPI,
) -> bytes:
    """One label of ``template`` on a page of its own size.

    For a roll template that is the label as printed; for a sheet it is one
    cell, which is all the preview needs to show. ``dpi`` is the resolution the
    label will be printed at, as in ``render_labels``, not the preview's own.
    """
    if isinstance(template, RollLayout) and (problem := template.problem()):
        raise ValueError(problem)
    page_w, page_h = _label_page_size(template, monochrome and draw is None, dpi)
    buf = io.BytesIO()
    c = _new_canvas(buf, (page_w, page_h))
    (draw or partial(_draw_label, dpi=dpi))(c, 0, 0, page_w, page_h, data, monochrome, fields)
    c.showPage()
    c.save()
    return buf.getvalue()


def iter_pdf_images(pdf: bytes, dpi: int, *, grayscale: bool = False) -> Iterator[Image.Image]:
    """Rasterise the pages of ``pdf`` to PIL images at ``dpi``, one page at a
    time, without smoothing the embedded QR bitmap (see ``pdf_to_pngs``).

    Lazy, so a caller that drops each image before taking the next holds one
    page at a time. PDFium is only locked while it renders, not while the caller
    works on a page; ``grayscale`` yields "L" images instead of "RGB".
    """
    import pypdfium2 as pdfium

    from backend.app.services.pdf_thumbnail import _PDFIUM_LOCK

    # PDFium returns a page size as float32, which can be just above the exact
    # value, and the bitmap is rounded up: a page of exactly 306 dots came out as
    # 307, stretched (#4056). A millionth less is far below a dot and takes that up.
    scale = dpi / 72 * (1 - 1e-6)
    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(pdf)
        count = len(doc)
    try:
        for index in range(count):
            with _PDFIUM_LOCK:
                page = doc[index]
                try:
                    bitmap = page.render(scale=scale, no_smoothimage=True, grayscale=grayscale)  # pyright: ignore[reportArgumentType]
                    image = bitmap.to_pil().convert("L" if grayscale else "RGB")
                finally:
                    page.close()
            yield image
            del image  # not alive while the next page renders
    finally:
        with _PDFIUM_LOCK:
            doc.close()


def pdf_to_pngs(pdf: bytes, dpi: int) -> list[bytes]:
    """Rasterise every page of ``pdf`` to a PNG at ``dpi``.

    Images are drawn without smoothing: the QR is embedded as a bitmap, and
    resampling it with interpolation greys the module edges, which is what
    makes a small code unreadable on a 203 dpi thermal printer (#1870). The
    PNG carries its dpi so label software prints it at the right size.
    """
    pngs: list[bytes] = []
    # Each page is encoded before the next is rendered, so only one bitmap is alive.
    for image in iter_pdf_images(pdf, dpi):
        out = io.BytesIO()
        image.save(out, "PNG", dpi=(dpi, dpi), optimize=True)
        pngs.append(out.getvalue())
        del image
    return pngs


__all__ = [
    "ALL_LABEL_FIELDS",
    "DEFAULT_LABEL_FIELDS",
    "DrawLabel",
    "LabelData",
    "LabelField",
    "PageSize",
    "ROLL_MAX_LENGTH_MM",
    "ROLL_MIN_LENGTH_MM",
    "IppLayout",
    "RollLayout",
    "sheet_page_count",
    "SheetLayout",
    "Template",
    "TemplateName",
    "get_sheet_capacity",
    "label_size_mm",
    "iter_pdf_images",
    "pdf_to_pngs",
    "render_label_preview_pdf",
    "render_labels",
]
# white re-exported for completeness; future templates may need a paper-tone variant.
_ = white
