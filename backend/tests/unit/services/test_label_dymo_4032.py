"""DYMO LabelWriter templates (#4032).

The DYMO driver prints a PDF page onto the label selected in the print
dialog, so each page must be exactly one label of that size.
"""

import pypdfium2 as pdfium
import pytest
from reportlab.lib.units import mm

from backend.app.services.label_renderer import (
    LabelData,
    get_sheet_capacity,
    label_size_mm,
    render_labels,
)


def _sample(spool_id: int) -> LabelData:
    return LabelData(
        spool_id=spool_id,
        name="Jade White",
        material="PLA",
        brand="Bambu Lab",
        rgba="FFFFFFFF",
        deeplink_url=f"https://example.test/inventory?spool={spool_id}",
    )


@pytest.mark.parametrize(
    ("template", "size_mm"),
    [
        ("dymo_11352", (54.0, 25.0)),  # return address labels
        ("dymo_99012", (89.0, 36.0)),  # large address labels, also the transparent 99013
    ],
)
def test_each_page_is_one_dymo_label(template, size_mm):
    assert label_size_mm(template) == size_mm
    assert get_sheet_capacity(template) is None

    doc = pdfium.PdfDocument(render_labels(template, [_sample(41), _sample(42)]))
    try:
        assert len(doc) == 2
        for i in range(len(doc)):
            width, height = doc[i].get_size()
            assert width == pytest.approx(size_mm[0] * mm, abs=0.01)
            assert height == pytest.approx(size_mm[1] * mm, abs=0.01)
        text = doc[0].get_textpage().get_text_range()
    finally:
        doc.close()
    assert "#41" in text
    assert "Bambu Lab" in text


@pytest.mark.parametrize("template", ["dymo_11352", "dymo_99012"])
def test_dymo_labels_print_one_per_page_without_a_starting_position(template):
    with pytest.raises(ValueError, match="Starting position"):
        render_labels(template, [_sample(1)], starting_position=2)
