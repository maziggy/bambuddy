"""A file that never names an extrusion mode is ambiguous, and now says so (#627, case 3).

Marlin powers up in absolute extrusion, so a G-code file without ``M82``/``M83`` may
be absolute — and the parser reads it as relative, which is what the slicers emit.
The two readings are not close: ``E30 E42 E40 E42`` is 12 mm as positions and
124 mm as increments, and that figure goes through ``mm_to_grams`` into the spool
and into the cost of the order.

There is no way to tell the two apart from the file alone, so the reading stays as
it is — every slicer writes the mode, and reinterpreting the ones that do not would
break the relative files that simply left it out. What was missing is the trace:
the run is now logged as a warning, so a wrong spool weight can be traced to the
file instead of looking like a slicer number.

``test_threemf_tools.py:68`` pins the absolute reading and its mode switch; the
shapes below pin which reading a file gets and that the ambiguity is reported.
"""

import logging

from backend.app.utils.threemf_tools import parse_gcode_layer_filament_usage


def test_absolute_positions_declared_as_such_are_exact():
    usage = parse_gcode_layer_filament_usage("M82\nG1 E30\nM620 S0\nG1 E42\nG1 E40\nG1 E42")

    assert usage == {0: {0: 12.0}}


def test_relative_increments_declared_as_such_are_exact():
    usage = parse_gcode_layer_filament_usage("M83\nM620 S0\nG1 E12\nG1 E-2\nG1 E2")

    assert usage == {0: {0: 12.0}}


def test_a_file_without_a_mode_is_read_as_relative_and_reported(caplog):
    """The documented reading, plus the warning that makes a wrong value traceable."""
    with caplog.at_level(logging.WARNING, logger="backend.app.utils.threemf_tools"):
        usage = parse_gcode_layer_filament_usage("G1 E30\nM620 S0\nG1 E42\nG1 E40\nG1 E42")

    # Increments: 42 + 40 + 42. The 30 mm before the tool was loaded is not charged.
    assert usage == {0: {0: 124.0}}
    assert any("never declares an extrusion mode" in record.message for record in caplog.records)


def test_a_file_that_declares_its_mode_is_not_reported(caplog):
    with caplog.at_level(logging.WARNING, logger="backend.app.utils.threemf_tools"):
        parse_gcode_layer_filament_usage("M83\nM620 S0\nG1 E12")

    assert not [record for record in caplog.records if "extrusion mode" in record.message]
