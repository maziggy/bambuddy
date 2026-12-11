"""Abrasive wear: a second wear rate for the abrasive share of a run (#3911).

A printer can carry a wear rate for abrasive filaments next to its normal one.
A run pays the abrasive rate for the share of its grams that are abrasive and
the normal rate for the rest. A filament is abrasive when Bambu Studio wants a
hardened nozzle for its filament_id, or when its type ends in -CF or -GF.
"""

import zipfile
from pathlib import Path

import pytest

from backend.app.services.abrasive_wear import abrasive_share, is_abrasive_filament
from backend.app.services.print_log import wear_cost_for_run
from backend.app.utils.filament_abrasive import ABRASIVE_FILAMENT_IDS
from scripts.generate_filament_tables import abrasive_ids


class TestWhichFilamentsAreAbrasive:
    @pytest.mark.parametrize(
        ("filament_id", "kind"),
        [
            ("GFN04", "PAHT-CF"),  # Bambu PAHT-CF, by its Studio profile
            ("GFA12", "PLA"),  # Bambu PLA Glow: Studio wants a hardened nozzle, the type does not say so
            ("GFG50", "PETG-CF"),
            (None, "ABS-GF"),  # Studio does not mark ABS-GF or ASA-CF; the type does
            (None, "asa-cf"),
            ("XYZ01", "PA6-GF"),  # a third-party filament with no Studio profile
        ],
    )
    def test_abrasive(self, filament_id, kind):
        assert is_abrasive_filament(filament_id, kind)

    @pytest.mark.parametrize(
        ("filament_id", "kind"),
        [("GFA00", "PLA"), ("GFN99", "PA"), (None, "PETG"), (None, "CF"), (None, None), ("", "")],
    )
    def test_not_abrasive(self, filament_id, kind):
        assert not is_abrasive_filament(filament_id, kind)

    def test_the_generated_table_is_studios_hardened_nozzle_list(self):
        assert {"GFN03", "GFN04", "GFG50", "GFA50", "GFA12", "GFT01"} <= ABRASIVE_FILAMENT_IDS
        # Plain PA and PLA ask for no more than a brass nozzle.
        assert not {"GFN99", "GFA00", "GFG00"} & ABRASIVE_FILAMENT_IDS


class TestGenerator:
    DOCS = {
        "base": {"filament_id": "GFX00", "required_nozzle_HRC": ["3"]},
        "Fibre @base": {"inherits": "base", "filament_id": "GFX01", "required_nozzle_HRC": ["40"]},
        "Fibre @A1": {"inherits": "Fibre @base"},
        "Plain @base": {"inherits": "base", "filament_id": "GFX02"},
        "Edge @base": {"inherits": "base", "filament_id": "GFX03", "required_nozzle_HRC": ["20"]},
    }
    PRESETS = [
        ("Fibre @A1", "GFSX01", "GFX01"),
        ("Plain @base", "GFSX02", "GFX02"),
        ("Edge @base", "GFSX03", "GFX03"),
    ]

    def test_above_stainless_steel_through_the_inherits_chain(self):
        # 20 is a stainless steel nozzle's own hardness: it prints that, so not abrasive.
        assert abrasive_ids(self.DOCS, self.PRESETS, 20) == ["GFX01"]

    def test_presets_of_one_filament_that_disagree_stop_the_script(self):
        docs = {**self.DOCS, "Fibre @X1": {"inherits": "Fibre @base", "required_nozzle_HRC": ["3"]}}
        with pytest.raises(SystemExit, match="required_nozzle_HRC"):
            abrasive_ids(docs, [*self.PRESETS, ("Fibre @X1", "GFSX01_1", "GFX01")], 20)


class TestWearCost:
    def test_without_an_abrasive_rate_the_normal_rate_covers_everything(self):
        assert wear_cost_for_run(7200, 0.25, None, 1.0) == 0.5

    def test_the_abrasive_share_pays_the_abrasive_rate(self):
        # Two hours, a quarter of the grams abrasive: 0.25 * 0.75 + 1.00 * 0.25 = 0.4375 an hour.
        assert wear_cost_for_run(7200, 0.25, 1.0, 0.25) == 0.875

    def test_no_abrasive_filament_pays_the_normal_rate(self):
        assert wear_cost_for_run(7200, 0.25, 1.0, 0.0) == 0.5

    def test_an_abrasive_rate_alone_charges_only_abrasive_filament(self):
        assert wear_cost_for_run(3600, None, 1.0, 0.5) == 0.5
        assert wear_cost_for_run(3600, None, 1.0, 0.0) is None

    @pytest.mark.parametrize(("share", "cost"), [(-1.0, 0.25), (2.0, 1.0)])
    def test_the_share_is_held_between_none_and_all(self, share, cost):
        assert wear_cost_for_run(3600, 0.25, 1.0, share) == cost

    @pytest.mark.parametrize("rate", [None, 0, -1.0, "1.0", True])
    def test_an_unusable_abrasive_rate_falls_back_to_the_normal_one(self, rate):
        assert wear_cost_for_run(3600, 0.25, rate, 1.0) == 0.25


def _three_mf(path: Path, plates: dict[int, list[tuple[str, str, float]]]) -> Path:
    """A sliced 3MF whose slice_info lists each plate's (tray_info_idx, type, grams)."""
    body = "".join(
        f'<plate><metadata key="index" value="{index}"/>'
        + "".join(
            f'<filament id="{n}" tray_info_idx="{fid}" type="{kind}" used_g="{grams}"/>'
            for n, (fid, kind, grams) in enumerate(filaments, start=1)
        )
        + "</plate>"
        for index, filaments in plates.items()
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", f'<?xml version="1.0"?><config>{body}</config>')
    return path


class TestAbrasiveShare:
    def test_split_by_weight_on_the_plate_that_ran(self, tmp_path):
        path = _three_mf(
            tmp_path / "mixed.gcode.3mf",
            {1: [("GFA00", "PLA", 90.0)], 2: [("GFA00", "PLA", 75.0), ("GFN03", "PA-CF", 25.0)]},
        )
        assert abrasive_share(path, 2) == 0.25
        assert abrasive_share(path, 1) == 0.0
        # No plate given: the first one.
        assert abrasive_share(path, None) == 0.0

    def test_the_type_counts_where_studio_has_no_profile(self, tmp_path):
        path = _three_mf(tmp_path / "abs.gcode.3mf", {1: [("", "ABS-GF", 40.0), ("GFB00", "ABS", 60.0)]})
        assert abrasive_share(path, 1) == 0.4

    def test_without_the_file_every_abrasive_type_means_all(self, tmp_path):
        assert abrasive_share(tmp_path / "gone.3mf", 1, "PETG-CF") == 1.0
        assert abrasive_share(None, 1, "PA-CF, PETG-CF") == 1.0

    @pytest.mark.parametrize("types", ["PLA, PA-CF", "PLA", "", None])
    def test_without_the_file_a_mix_or_nothing_abrasive_pays_the_normal_rate(self, tmp_path, types):
        assert abrasive_share(tmp_path / "gone.3mf", 1, types) == 0.0

    def test_a_plate_the_file_does_not_have_takes_the_whole_file(self, tmp_path):
        """As the run's estimate does: a single-plate file re-sliced as plate 1 of a job queued for plate 2."""
        path = _three_mf(tmp_path / "one.gcode.3mf", {1: [("GFA00", "PLA", 75.0), ("GFN03", "PA-CF", 25.0)]})
        assert abrasive_share(path, 2, "PLA") == 0.25

    def test_a_file_whose_plates_list_no_grams_falls_back_to_the_types(self, tmp_path):
        path = _three_mf(tmp_path / "empty.gcode.3mf", {1: [("GFN03", "PA-CF", 0.0)]})
        assert abrasive_share(path, 1, "PA-CF") == 1.0

    def test_a_file_without_slice_info_falls_back_to_the_types(self, tmp_path):
        path = tmp_path / "model.3mf"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", "<model/>")
        assert abrasive_share(path, 1, "PLA") == 0.0

    def test_a_slice_info_that_declares_an_entity_falls_back_to_the_types(self, tmp_path):
        """The 3MF is a user upload: XML with an entity (a billion-laughs bomb) is refused, never expanded or raised."""
        path = tmp_path / "bomb.gcode.3mf"
        bomb = (
            '<?xml version="1.0"?><!DOCTYPE config [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
            '<config><plate><metadata key="index" value="1"/>'
            '<filament id="1" tray_info_idx="GFN03" type="&lol2;" used_g="25"/></plate></config>'
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("Metadata/slice_info.config", bomb)
        assert abrasive_share(path, 1, "PETG-CF") == 1.0
        assert abrasive_share(path, 1, "PLA") == 0.0

    def test_a_corrupt_member_falls_back_to_the_types(self, tmp_path):
        """A deflate stream that fails to inflate raises zlib.error, which must not reach the end-of-print code."""
        path = tmp_path / "corrupt.gcode.3mf"
        xml = '<?xml version="1.0"?><config>' + '<plate><metadata key="index" value="1"/></plate>' * 50 + "</config>"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Metadata/slice_info.config", xml)
        data = bytearray(path.read_bytes())
        with zipfile.ZipFile(path) as zf:
            info = zf.getinfo("Metadata/slice_info.config")
        start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
        for i in range(start, start + info.compress_size):
            data[i] ^= 0xFF
        path.write_bytes(bytes(data))
        assert abrasive_share(path, 1, "PLA") == 0.0
