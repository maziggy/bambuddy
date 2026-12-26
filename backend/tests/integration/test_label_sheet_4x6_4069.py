"""4 × 6 inch thermal label stock as a custom sheet page (#4069).

The page is portrait 101.6 × 152.4 mm, a PDF page of exactly 288 × 432
points, and works like A4 and Letter: the fit check, saved templates, and
PDF and PNG output.
"""

from __future__ import annotations

import io

import pypdfium2 as pdfium
import pytest
from httpx import AsyncClient
from PIL import Image
from reportlab.lib.units import mm

from backend.app.services.label_renderer import LabelData, SheetLayout, render_labels
from backend.tests.integration.test_labels import spool_factory  # noqa: F401 -- fixture

# The reporter's four-up layout: 1 × 4 labels of 94 × 34 mm.
FOUR_UP = {
    "page": "4x6",
    "label_w_mm": 94.0,
    "label_h_mm": 34.0,
    "cols": 1,
    "rows": 4,
    "top_mm": 5.2,
    "left_mm": 3.8,
    "col_gap_mm": 0.0,
    "row_gap_mm": 2.0,
}


def _sample(spool_id: int) -> LabelData:
    return LabelData(
        spool_id=spool_id,
        name="Polymaker Ivory",
        material="PLA",
        brand="Polymaker",
        subtype="Matte",
        rgba="F5E6D3FF",
    )


def _page_sizes(pdf: bytes) -> list[tuple[float, float]]:
    doc = pdfium.PdfDocument(pdf)
    try:
        return [tuple(round(v, 3) for v in doc[i].get_size()) for i in range(len(doc))]
    finally:
        doc.close()


def test_four_up_layout_fits_the_page():
    assert SheetLayout(**FOUR_UP).problem() is None


def test_pdf_pages_are_exactly_4_by_6_inches():
    pdf = render_labels(SheetLayout(**FOUR_UP), [_sample(i) for i in range(1, 6)])
    # Five labels at four per page: two pages, 4 × 72 by 6 × 72 points.
    assert _page_sizes(pdf) == [(288.0, 432.0), (288.0, 432.0)]


def test_labels_are_placed_from_the_top_of_the_4x6_page():
    from unittest.mock import patch

    with patch("backend.app.services.label_renderer._draw_label") as draw_label:
        render_labels(SheetLayout(**FOUR_UP), [_sample(i) for i in range(1, 5)])
    calls = [call.args for call in draw_label.call_args_list]
    assert len(calls) == 4
    first, last = calls[0], calls[3]
    assert first[1] == pytest.approx(3.8 * mm)
    assert first[2] == pytest.approx(432.0 - 5.2 * mm - 34.0 * mm)
    # The fourth label sits below three labels and three row gaps.
    assert last[2] == pytest.approx(432.0 - 5.2 * mm - 4 * 34.0 * mm - 3 * 2.0 * mm)
    assert first[3:5] == (pytest.approx(94.0 * mm), pytest.approx(34.0 * mm))


def test_a_grid_taller_than_the_page_is_refused():
    problem = SheetLayout(**{**FOUR_UP, "rows": 5}).problem()
    assert problem is not None
    assert "152.4 mm" in problem


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_4x6_template_is_saved_and_returned(async_client: AsyncClient):
    created = await async_client.post("/api/v1/label-templates", json={"name": "Thermal four-up", "layout": FOUR_UP})
    assert created.status_code == 201, created.text
    assert created.json()["layout"] == FOUR_UP
    listed = (await async_client.get("/api/v1/label-templates")).json()
    assert [t["layout"]["page"] for t in listed] == ["4x6"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_png_export_at_203_dpi_is_one_4x6_page(async_client: AsyncClient, spool_factory):  # noqa: F811
    spools = [await spool_factory() for _ in range(4)]
    response = await async_client.post(
        "/api/v1/inventory/labels",
        json={
            "spool_ids": [s.id for s in spools],
            "template": "custom",
            "layout": FOUR_UP,
            "format": "png",
            "dpi": 203,
        },
    )
    assert response.status_code == 200, response.text
    # Four labels fill one page, which comes back as a single PNG.
    assert response.headers["content-type"] == "image/png"
    image = Image.open(io.BytesIO(response.content))
    # 4 × 203 by 6 × 203 pixels, give or take rounding.
    assert abs(image.width - 812) <= 1
    assert abs(image.height - 1218) <= 1
