"""A project title the printer reports entity-encoded (#4024).

A title with "&" reached the report as "HP &amp;amp; MP": the archive kept
without its file was titled that way, and the file names tried for it carried
the entities, which no file on the card has.
"""

import logging

import pytest

from backend.app.utils.filename import unescape_markup
from backend.tests.unit.test_fallback_name_keeps_project_3126 import (  # noqa: F401 - fixture
    _clear_dicts,
    _run_print_start,
)

pytestmark = pytest.mark.unit

REPORTED = "Health and Mana potion lamps (HP &amp;amp; MP lamps)"
TITLE = "Health and Mana potion lamps (HP & MP lamps)"


@pytest.mark.parametrize(
    ("raw", "plain"),
    [(REPORTED, TITLE), ("A &amp; B", "A & B"), ("A &amp;amp;amp; B", "A & B"), (TITLE, TITLE), ("", "")],
)
def test_entities_are_decoded_however_often_encoded(raw, plain):
    assert unescape_markup(raw) == plain


@pytest.mark.asyncio
async def test_the_archive_without_its_file_reads_the_plain_title(caplog):
    with caplog.at_level(logging.INFO, logger="backend.app.main"):
        row, _keys = await _run_print_start(REPORTED)

    assert row is not None
    assert row.print_name == TITLE
    tried = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Trying filenames"))
    assert f"{TITLE}.gcode.3mf" in tried
    assert f"{REPORTED}.gcode.3mf" in tried
