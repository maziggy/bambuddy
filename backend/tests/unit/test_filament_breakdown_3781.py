"""Where a print's filament goes, read from its G-code (#3781).

``parse_gcode_filament_breakdown`` splits every length fed into the part,
support, prime tower, purges, brim and skirt, and prime line, per filament slot, on the same
G-code walk as the per-layer usage (``parse_gcode_layer_filament_usage``).

The fixtures in ``_fixtures/gcode_3781`` are real slices of two small boxes,
one per filament: Bambu Studio for a P1S with an AMS and for an H2D (each box
on its own nozzle, and both on one), and OrcaSlicer for a P1S.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest

from backend.app.utils.threemf_tools import (
    FILAMENT_PARTS,
    UNNUMBERED_PLATE,
    extract_filament_breakdowns,
    mm_to_grams,
    parse_gcode_filament_breakdown,
    parse_gcode_layer_filament_usage,
)

FIXTURES = Path(__file__).parent.parent / "_fixtures" / "gcode_3781"


def _grams(mm: float, density: float = 1.24) -> float:
    return round(mm_to_grams(mm, 1.75, density), 2)


def _split(gcode: str) -> dict:
    result = parse_gcode_filament_breakdown(gcode.splitlines())
    assert result is not None
    return result


def _fixture(name: str) -> dict:
    """The breakdown of a fixture, a plain G-code file: its only one."""
    breakdowns = extract_filament_breakdowns(FIXTURES / name)
    assert list(breakdowns) == [UNNUMBERED_PLATE]
    return breakdowns[UNNUMBERED_PLATE]


def _slicer_total(path: Path) -> float:
    """The slicer's own total weight, from the G-code's header or footer."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(("; total filament weight [g]", "; filament used [g]")):
            return sum(float(value) for value in re.split(r"[:=]", line, maxsplit=1)[1].split(","))
    raise AssertionError(f"no slicer total in {path.name}")


class TestParts:
    def test_each_feature_goes_to_its_part(self):
        result = _split(
            """
M620 S0A
M83
G1 E5
; FEATURE: Outer wall
G1 E10
; FEATURE: Sparse infill
G1 E20
; FEATURE: Support
G1 E3
; FEATURE: Support interface
G1 E2
; FEATURE: Prime tower
G1 E4
; FEATURE: Custom
G1 E1
"""
        )

        assert result["parts"] == {
            "model": _grams(30),
            "support": _grams(5),
            "prime_tower": _grams(4),
            "purges": 0.0,
            "brim_skirt": 0.0,
            "prime_line": _grams(6),
        }

    def test_brim_and_skirt_are_not_the_part_and_a_raft_is_support(self):
        result = _split(
            """
M620 S0A
M83
; FEATURE: Skirt
G1 E2
; FEATURE: Brim
G1 E3
; FEATURE: Raft
G1 E6
; FEATURE: Outer wall
G1 E10
"""
        )

        assert result["parts"]["brim_skirt"] == _grams(5)
        assert result["parts"]["support"] == _grams(6)
        assert result["parts"]["model"] == _grams(10)
        assert result["parts"]["prime_line"] == 0.0

    def test_a_purge_is_a_purge_whatever_feature_it_follows(self):
        result = _split(
            """
M620 S0A
M83
; FEATURE: Outer wall
G1 E10
M620 S1A
; FLUSH_START
G1 E40
; FLUSH_END
G1 E2
"""
        )

        assert result["filaments"]["2"]["purges"] == _grams(40)
        assert result["filaments"]["2"]["model"] == _grams(2)

    def test_a_nozzle_change_purges(self):
        """Dual-nozzle printers print a purge on the prime tower before they
        change nozzles."""
        result = _split(
            """
M620 S0A
M83
; FEATURE: Prime tower
G1 E1
; NOZZLE_CHANGE_START OF0 NF1 ON0 NN1
G1 E1.5
G1 E1.5
; NOZZLE_CHANGE_END OF0 NF1 ON0 NN1
G1 E1
"""
        )

        assert result["parts"]["purges"] == _grams(3)
        assert result["parts"]["prime_tower"] == _grams(2)

    def test_a_flush_the_firmware_runs_counts_for_the_new_filament(self):
        """The H2D flushes on its own (M620.10 L<mm>); the G-code only keeps
        the moves it stands for, commented out."""
        result = _split(
            """
M620 S0A
M83
; FEATURE: Outer wall
G1 E10
M620 S1A
M620.10 A1 F498.898 L249.451 H0.4 T240 P220 S1
;VG1 E4 F623
; VFLUSH_START
;VG1 E41.5 F623
;VG1 E207.951 F623
; VFLUSH_END
"""
        )

        assert result["filaments"]["2"]["purges"] == _grams(249.451)
        # A commented-out move outside the flush is no purge.
        assert result["filaments"]["2"]["model"] == 0.0

    def test_the_reload_after_the_cut_nets_to_nothing(self):
        result = _split(
            """
M620 S0A
M83
; FEATURE: Outer wall
G1 E10
M620 S1A
M620.11 S1 I0 E-18 F523
M628 S1
G92 E0
G1 E18 F523
M400
M629 S1
G1 E5
"""
        )

        assert result["filaments"] == {
            "1": {**dict.fromkeys(FILAMENT_PARTS, 0.0), "model": _grams(10)},
            "2": {**dict.fromkeys(FILAMENT_PARTS, 0.0), "model": _grams(5)},
        }

    def test_absolute_extrusion(self):
        result = _split(
            """
M620 S0A
M82
G92 E0
; FEATURE: Outer wall
G1 X1 E10
G1 X2 E25
G92 E0
G1 E5
"""
        )

        assert result["parts"]["model"] == _grams(30)

    def test_grams_use_each_filaments_own_density(self):
        result = _split(
            """
; filament_density: 1.24,1.04
; filament_diameter: 1.75,1.75
M620 S0A
M83
; FEATURE: Outer wall
G1 E100
M620 S1A
G1 E100
"""
        )

        assert result["filaments"]["1"]["model"] == _grams(100, 1.24)
        assert result["filaments"]["2"]["model"] == _grams(100, 1.04)

    def test_no_part_reads_below_zero(self):
        result = _split(
            """
M620 S0A
M83
; FEATURE: Outer wall
G1 E10
; FEATURE: Custom
G1 E-0.8
"""
        )

        assert result["parts"]["prime_line"] == 0.0

    @pytest.mark.parametrize("gcode", ["", "G28\nG1 X10 Y10\n", "M620 S0A\nG1 E-1\n"])
    def test_gcode_that_feeds_nothing_has_no_breakdown(self, gcode):
        assert parse_gcode_filament_breakdown(gcode.splitlines()) is None


class TestSameWalkAsLayerUsage:
    def test_layer_usage_is_unchanged_by_the_markers(self):
        """The per-layer reader keeps counting what the moves feed, the reload
        included, and nothing a virtual flush stands for."""
        gcode = """
M620 S0A
M83
M73 L1
; FEATURE: Outer wall
G1 E10
M628 S1
G1 E5
M629
M73 L2
; VFLUSH_START
;VG1 E100
; VFLUSH_END
; FLUSH_START
G1 E7
; FLUSH_END
"""
        assert parse_gcode_layer_filament_usage(gcode) == {1: {0: 15.0}, 2: {0: 22.0}}


class TestRealSlices:
    @pytest.mark.parametrize(
        ("fixture", "parts"),
        [
            # Bambu Studio, P1S with an AMS: purges into the chute.
            (
                "p1s_bambu_studio.gcode",
                {
                    "model": 0.1,
                    "support": 0.0,
                    "prime_tower": 0.49,
                    "purges": 3.22,
                    "brim_skirt": 0.0,
                    "prime_line": 0.41,
                },
            ),
            # OrcaSlicer, the same print: its own flush volumes, the same markers.
            (
                "p1s_orcaslicer.gcode",
                {
                    "model": 0.1,
                    "support": 0.0,
                    "prime_tower": 0.49,
                    "purges": 0.93,
                    "brim_skirt": 0.0,
                    "prime_line": 0.41,
                },
            ),
            # H2D, a box on each nozzle: no filament flush, but each nozzle
            # change purges on the prime tower.
            (
                "h2d_two_nozzles.gcode",
                {
                    "model": 0.1,
                    "support": 0.0,
                    "prime_tower": 0.31,
                    "purges": 0.08,
                    "brim_skirt": 0.0,
                    "prime_line": 0.17,
                },
            ),
            # H2D, both boxes on one nozzle: the firmware flushes each change.
            (
                "h2d_one_nozzle.gcode",
                {
                    "model": 0.1,
                    "support": 0.0,
                    "prime_tower": 0.31,
                    "purges": 3.69,
                    "brim_skirt": 0.0,
                    "prime_line": 0.17,
                },
            ),
        ],
    )
    def test_parts(self, fixture, parts):
        assert _fixture(fixture)["parts"] == parts

    @pytest.mark.parametrize(
        "fixture", ["p1s_bambu_studio.gcode", "p1s_orcaslicer.gcode", "h2d_two_nozzles.gcode", "h2d_one_nozzle.gcode"]
    )
    def test_it_adds_up_to_about_the_slicers_own_total(self, fixture):
        """The slicers leave the start-of-print purge out of their figure; the
        rest comes within a few percent of it (more on a print this small,
        where the retractions are a larger share)."""
        result = _fixture(fixture)
        without_prime_line = sum(result["parts"].values()) - result["parts"]["prime_line"]

        assert without_prime_line == pytest.approx(_slicer_total(FIXTURES / fixture), rel=0.1)

    def test_each_filament_has_its_own_split(self):
        result = _fixture("h2d_one_nozzle.gcode")

        assert set(result["filaments"]) == {"1", "2"}
        for part in FILAMENT_PARTS:
            by_slot = sum(slot[part] for slot in result["filaments"].values())
            assert by_slot == pytest.approx(result["parts"][part], abs=0.02)


def _three_mf(path: Path, members: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        for name, gcode in members.items():
            zf.writestr(name, gcode)
    return path


def _walls(mm: float) -> str:
    return f"M620 S0A\nM83\n; FEATURE: Outer wall\nG1 E{mm}\n"


class TestFromAFile:
    def test_every_plate_has_its_own(self, tmp_path):
        path = _three_mf(
            tmp_path / "two.gcode.3mf",
            {"Metadata/plate_2.gcode": _walls(20), "Metadata/plate_1.gcode": _walls(10)},
        )

        breakdowns = extract_filament_breakdowns(path)

        assert {plate: b["parts"]["model"] for plate, b in breakdowns.items()} == {"1": _grams(10), "2": _grams(20)}

    def test_a_plate_that_feeds_nothing_still_counts_as_a_plate(self, tmp_path):
        """Left out, it would leave plate 2 as the file's only plate, which
        then stands for a print of any."""
        path = _three_mf(
            tmp_path / "two.gcode.3mf",
            {"Metadata/plate_1.gcode": "G28\n", "Metadata/plate_2.gcode": _walls(20)},
        )

        breakdowns = extract_filament_breakdowns(path)

        assert set(breakdowns) == {"1", "2"}
        assert breakdowns["1"] == {}

    @pytest.mark.parametrize("members", [{}, {"Metadata/plate_1.gcode": "G28\n"}])
    def test_a_file_without_a_print_has_none(self, tmp_path, members):
        assert extract_filament_breakdowns(_three_mf(tmp_path / "project.3mf", members)) == {}

    def test_gcode_without_a_plate_number_is_the_files_only_one(self, tmp_path):
        path = _three_mf(tmp_path / "other.gcode.3mf", {"Metadata/model.gcode": _walls(10)})

        assert extract_filament_breakdowns(path)[UNNUMBERED_PLATE]["parts"]["model"] == _grams(10)

    def test_a_plain_gcode_file(self):
        assert _fixture("p1s_orcaslicer.gcode")["parts"]["purges"] > 0
