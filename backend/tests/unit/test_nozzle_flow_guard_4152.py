"""Nozzle-flow compatibility guard (#4152).

Slicers write the nozzle flow into the sliced 3MF and P2S/H2 printers report
the fitted flow in MQTT. The dispatch guard must compare both diameter and
flow, while remaining fail-safe when either side is unknown.
"""

import io
import json
import zipfile

import pytest

from backend.app.utils.threemf_tools import (
    NozzleRequirement,
    extract_extruder_nozzle_requirements_from_3mf,
    extract_extruder_nozzles_from_3mf,
    extract_slice_nozzle_flow_from_3mf,
)

pytestmark = pytest.mark.unit


def _3mf(
    *,
    filaments,
    plate_flow=None,
    project_flow=None,
    legacy_extruder_flow=None,
    nozzle_diameter=("0.4",),
    physical=("0",),
    plate=1,
) -> bytes:
    elems = "".join(
        f'<filament id="{slot}" type="PLA" color="#FFFFFF"'
        + (f' group_id="{group}"' if group is not None else "")
        + (f' nozzle_diameter="{size}"' if size is not None else "")
        + (f' volume_type="{flow}"' if flow is not None else "")
        + "/>"
        for slot, group, size, flow in filaments
    )
    plate_meta = f'<metadata key="index" value="{plate}"/>'
    if plate_flow is not None:
        plate_meta += f'<metadata key="nozzle_volume_type" value="{plate_flow}"/>'
    slice_info = f"<config><plate>{plate_meta}{elems}</plate></config>"
    project = {
        "nozzle_diameter": list(nozzle_diameter),
        "physical_extruder_map": list(physical),
    }
    if project_flow is not None:
        project["nozzle_volume_type"] = list(project_flow)
    if legacy_extruder_flow is not None:
        project["extruder_nozzle_volume_type"] = list(legacy_extruder_flow)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/slice_info.config", slice_info)
        zf.writestr("Metadata/project_settings.config", json.dumps(project))
    return buf.getvalue()


def _multi_plate_3mf(plate_flows: list[str]) -> bytes:
    plates = "".join(
        f'<plate><metadata key="index" value="{index}"/>'
        f'<metadata key="nozzle_volume_type" value="{flow}"/>'
        f'<filament id="1" type="PLA" color="#FFFFFF" nozzle_diameter="0.4"/></plate>'
        for index, flow in enumerate(plate_flows, start=1)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/slice_info.config", f"<config>{plates}</config>")
    return buf.getvalue()


class TestSliceFlowFrom3mf:
    def test_reads_high_flow_from_the_authoritative_fields(self, tmp_path):
        path = tmp_path / "hf.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.40", "High Flow")],
                plate_flow="1",
                project_flow=["High Flow"],
            )
        )
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) == "High Flow"

    def test_reads_e3d_high_flow_from_the_plate_number(self, tmp_path):
        path = tmp_path / "e3d.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "E3D High Flow")],
                plate_flow="5",
                project_flow=["E3D High Flow"],
            )
        )
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) == "E3D High Flow"

    def test_a_standard_slice_is_standard(self, tmp_path):
        path = tmp_path / "std.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "Standard")],
                plate_flow="0",
                project_flow=["Standard"],
            )
        )
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) == "Standard"

    def test_project_settings_are_a_fallback(self, tmp_path):
        path = tmp_path / "project.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", None)],
                project_flow=["High Flow"],
            )
        )
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) == "High Flow"

    def test_legacy_extruder_flow_is_ignored(self, tmp_path):
        path = tmp_path / "legacy.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", None)],
                legacy_extruder_flow=["Standard"],
            )
        )
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) is None

    def test_a_file_without_flow_is_unknown(self, tmp_path):
        path = tmp_path / "unknown.3mf"
        path.write_bytes(_3mf(filaments=[(1, None, "0.4", None)]))
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) is None

    def test_conflicting_sources_are_unknown(self, tmp_path):
        path = tmp_path / "conflict.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "High Flow")],
                plate_flow="0",
                project_flow=["High Flow"],
            )
        )
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) is None

    def test_an_unreadable_file_is_unknown(self, tmp_path):
        path = tmp_path / "bad.3mf"
        path.write_bytes(b"not a zip")
        assert extract_slice_nozzle_flow_from_3mf(path, plate_id=1) is None


class TestExtruderNozzleRequirementsFrom3mf:
    def test_reads_flow_per_extruder(self, tmp_path):
        path = tmp_path / "dual.3mf"
        path.write_bytes(
            _3mf(
                filaments=[
                    (1, 0, "0.4", "Standard"),
                    (2, 1, "0.4", "High Flow"),
                ],
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        assert extract_extruder_nozzle_requirements_from_3mf(path, plate_id=1) == {
            1: NozzleRequirement(0.4, "Standard"),
            0: NozzleRequirement(0.4, "High Flow"),
        }

    def test_project_flow_is_aligned_by_extruder_map(self, tmp_path):
        path = tmp_path / "dual-project.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", None), (2, 1, "0.4", None)],
                project_flow=["High Flow", "Standard"],
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        assert extract_extruder_nozzle_requirements_from_3mf(path, plate_id=1) == {
            1: NozzleRequirement(0.4, "High Flow"),
            0: NozzleRequirement(0.4, "Standard"),
        }

    def test_plate_metadata_flow_is_a_fallback_per_extruder(self, tmp_path):
        path = tmp_path / "dual-plate.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", None), (2, 1, "0.4", None)],
                plate_flow="1",
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        assert extract_extruder_nozzle_requirements_from_3mf(path, plate_id=1) == {
            1: NozzleRequirement(0.4, "High Flow"),
            0: NozzleRequirement(0.4, "High Flow"),
        }

    def test_unknown_flow_keeps_the_diameter(self, tmp_path):
        path = tmp_path / "dual-unknown.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", None)],
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        assert extract_extruder_nozzle_requirements_from_3mf(path, plate_id=1) == {
            1: NozzleRequirement(0.4, None),
        }

    def test_conflicting_flow_on_one_extruder_is_unknown(self, tmp_path):
        path = tmp_path / "dual-conflict.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", "Standard"), (2, 0, "0.4", "High Flow")],
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        assert extract_extruder_nozzle_requirements_from_3mf(path, plate_id=1) == {
            1: NozzleRequirement(0.4, None),
        }

    def test_the_old_extractor_still_returns_diameters(self, tmp_path):
        path = tmp_path / "dual-old.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", "Standard"), (2, 1, "0.6", "High Flow")],
                nozzle_diameter=("0.4", "0.6"),
                physical=("1", "0"),
            )
        )
        assert extract_extruder_nozzles_from_3mf(path, plate_id=1) == {1: 0.4, 0: 0.6}


from types import SimpleNamespace  # noqa: E402

from backend.app.services.print_scheduler import (  # noqa: E402
    _extruder_mismatch_message,
    _nozzle_mismatch_message,
    _wrong_nozzle_label,
)
from backend.app.utils.threemf_tools import NozzleRequirement, SliceNozzleRequirements  # noqa: E402


def _state(*nozzles, rack=None):
    """Printer state: each nozzle is (nozzle_type, diameter)."""
    return SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_type=flow, nozzle_diameter=diameter) for flow, diameter in nozzles],
        nozzle_rack=rack or [],
    )


class TestGlobalFlowGuard:
    def test_same_diameter_wrong_flow_blocks(self):
        msg = _nozzle_mismatch_message(0.4, [(0.4, "Standard")], sliced_flow="High Flow")
        assert msg is not None
        assert "0.4mm High Flow" in msg
        assert "0.4mm Standard" in msg
        assert "nozzle" in msg

    def test_same_diameter_matching_flow_passes(self):
        assert _nozzle_mismatch_message(0.4, [(0.4, "High Flow")], sliced_flow="High Flow") is None

    def test_e3d_high_flow_blocks_plain_high_flow(self):
        msg = _nozzle_mismatch_message(0.4, [(0.4, "High Flow")], sliced_flow="E3D High Flow")
        assert msg is not None
        assert "E3D High Flow" in msg
        assert "High Flow" in msg

    def test_unknown_file_flow_passes(self):
        assert _nozzle_mismatch_message(0.4, [(0.4, "Standard")]) is None

    def test_unknown_printer_flow_passes(self):
        assert _nozzle_mismatch_message(0.4, [(0.4, None)], sliced_flow="High Flow") is None

    def test_unknown_printer_flow_among_matching_nozzles_passes(self):
        # Fail-safe: one 0.4 nozzle did not report flow, so the file may still fit.
        assert _nozzle_mismatch_message(0.4, [(0.4, "Standard"), (0.4, None)], sliced_flow="High Flow") is None

    def test_another_matching_nozzle_flow_passes(self):
        assert _nozzle_mismatch_message(0.4, [(0.4, "Standard"), (0.4, "High Flow")], sliced_flow="High Flow") is None

    def test_rack_flow_matches(self):
        assert (
            _nozzle_mismatch_message(
                0.4,
                [(0.4, "Standard")],
                [(0.4, "High Flow")],
                sliced_flow="High Flow",
            )
            is None
        )

    def test_rack_flow_mismatch_names_rack(self):
        msg = _nozzle_mismatch_message(
            0.4,
            [(0.4, "Standard")],
            [(0.4, "High Flow")],
            sliced_flow="E3D High Flow",
        )
        assert msg is not None
        assert "E3D High Flow" in msg
        assert "0.4mm High Flow in the nozzle rack" in msg


class TestPerSideFlowGuard:
    def test_same_diameter_wrong_flow_on_used_side_blocks(self):
        msg = _extruder_mismatch_message(
            _state(("HS01", "0.4"), ("HS01", "0.4")),
            {1: NozzleRequirement(0.4, "High Flow")},
        )
        assert msg is not None
        assert "left nozzle for 0.4mm High Flow" in msg
        assert "0.4mm Standard on the left" in msg

    def test_matching_flow_on_used_side_passes(self):
        assert (
            _extruder_mismatch_message(
                _state(("HS01", "0.4"), ("HH01", "0.4")),
                {1: NozzleRequirement(0.4, "High Flow")},
            )
            is None
        )

    def test_unknown_printer_flow_passes(self):
        assert (
            _extruder_mismatch_message(
                _state(("", "0.4"), ("", "0.4")),
                {1: NozzleRequirement(0.4, "High Flow")},
            )
            is None
        )

    def test_unknown_file_flow_passes(self):
        assert (
            _extruder_mismatch_message(
                _state(("HS01", "0.4"), ("HS01", "0.4")),
                {1: NozzleRequirement(0.4, None)},
            )
            is None
        )

    def test_e3d_mismatch_blocks(self):
        msg = _extruder_mismatch_message(
            _state(("HH01", "0.4"), ("HH01", "0.4")),
            {1: NozzleRequirement(0.4, "E3D High Flow")},
        )
        assert msg is not None and "E3D High Flow" in msg

    def test_diameter_mismatch_still_reports_diameter(self):
        # nozzles[0] is the right hotend (0.4); nozzles[1] is the left (0.2).
        msg = _extruder_mismatch_message(
            _state(("HS01", "0.4"), ("HS01", "0.2")),
            {1: NozzleRequirement(0.4, "High Flow")},
        )
        assert msg is not None
        assert "the left nozzle for 0.4mm" in msg
        assert "0.2mm on the left" in msg

    def test_rack_machine_is_left_to_its_rack_guard(self):
        rack = [{"id": 16, "diameter": "0.4", "type": "HS01", "serial_number": "SN16", "max_temp": 300}]
        assert (
            _extruder_mismatch_message(
                _state(("HH01", "0.4"), ("HH01", "0.4"), rack=rack),
                {1: NozzleRequirement(0.4, "High Flow")},
            )
            is None
        )


class TestWrongNozzleLabelFlow:
    def test_global_flow_mismatch_is_labelled(self):
        label = _wrong_nozzle_label(
            "P2S-1",
            _state(("HS01", "0.4")),
            0.4,
            SliceNozzleRequirements(flow="High Flow"),
        )
        assert label is not None
        assert "P2S-1" in label
        assert "Standard" in label

    def test_global_matching_flow_is_allowed(self):
        assert (
            _wrong_nozzle_label(
                "P2S-1",
                _state(("HH01", "0.4")),
                0.4,
                SliceNozzleRequirements(flow="High Flow"),
            )
            is None
        )

    def test_per_side_flow_mismatch_is_labelled(self):
        # The right side has High Flow, so the global check passes; the file
        # prints on the left Standard side, which the per-side check rejects.
        label = _wrong_nozzle_label(
            "H2D-1",
            _state(("HH01", "0.4"), ("HS01", "0.4")),
            0.4,
            SliceNozzleRequirements(
                flow="High Flow",
                extruders={1: NozzleRequirement(0.4, "High Flow")},
            ),
        )
        assert label is not None
        assert "left 0.4mm Standard" in label


from backend.app.services.archive import ThreeMFParser  # noqa: E402
from backend.app.services.print_scheduler import _candidates_for  # noqa: E402
from backend.tests.unit.test_scheduler_nozzle_mismatch import (  # noqa: E402
    _run_start_print,
    archive_case,  # noqa: F401
)


class TestStoredSliceFlowMetadata:
    def test_parser_stores_the_project_flow(self, tmp_path):
        path = tmp_path / "hf.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "High Flow")],
                plate_flow="1",
                project_flow=["High Flow"],
            )
        )
        assert ThreeMFParser(path).parse().get("nozzle_volume_type") == "High Flow"

    def test_parser_stores_e3d_high_flow(self, tmp_path):
        path = tmp_path / "e3d.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "E3D High Flow")],
                plate_flow="5",
                project_flow=["E3D High Flow"],
            )
        )
        assert ThreeMFParser(path).parse().get("nozzle_volume_type") == "E3D High Flow"

    def test_parser_does_not_store_a_mixed_dual_flow_as_one_value(self, tmp_path):
        path = tmp_path / "mixed.3mf"
        path.write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", "Standard"), (2, 1, "0.4", "High Flow")],
                project_flow=["Standard", "High Flow"],
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        assert ThreeMFParser(path).parse().get("nozzle_volume_type") is None

    def test_parser_scopes_flow_to_the_requested_plate(self, tmp_path):
        path = tmp_path / "two-plates.3mf"
        path.write_bytes(_multi_plate_3mf(["0", "1"]))
        assert ThreeMFParser(path, plate_number=2).parse().get("nozzle_volume_type") == "High Flow"
        assert ThreeMFParser(path, plate_number=1).parse().get("nozzle_volume_type") == "Standard"

    def test_parser_reads_flow_from_the_plate_nozzle_element(self, tmp_path):
        path = tmp_path / "nozzle.3mf"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                '<config><plate><metadata key="index" value="1"/>'
                '<nozzle id="1" volume_type="High Flow"/></plate></config>',
            )
        path.write_bytes(buf.getvalue())
        assert ThreeMFParser(path).parse().get("nozzle_volume_type") == "High Flow"


class TestCandidatesCarryFlow:
    def _item(self, tmp_path, *, metadata=None):
        item = SimpleNamespace(
            variants=[],
            archive=None,
            archive_id=None,
            library_file=SimpleNamespace(file_path=str(tmp_path / "job.3mf"), file_metadata=metadata or {}),
            library_file_id=2,
            target_model="P2S",
            extra_models=[],
            required_filament_types=None,
            filament_overrides=None,
            plate_id=None,
        )
        return item

    def test_single_nozzle_file_flow_is_read_when_metadata_lacks_it(self, tmp_path):
        (tmp_path / "job.3mf").write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "High Flow")],
                plate_flow="1",
                project_flow=["High Flow"],
            )
        )
        candidate = _candidates_for(self._item(tmp_path, metadata={"nozzle_diameter": 0.4}))[0]
        assert candidate.sliced_nozzle == 0.4
        assert candidate.requirements.flow == "High Flow"

    def test_dual_nozzle_file_carries_per_extruder_flows(self, tmp_path):
        (tmp_path / "job.3mf").write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", "Standard"), (2, 1, "0.4", "High Flow")],
                project_flow=["Standard", "High Flow"],
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        candidate = _candidates_for(self._item(tmp_path, metadata={"nozzle_diameter": 0.4}))[0]
        assert candidate.requirements.extruders == {
            1: NozzleRequirement(0.4, "Standard"),
            0: NozzleRequirement(0.4, "High Flow"),
        }

    def test_file_flow_takes_precedence_over_stored_metadata(self, tmp_path):
        (tmp_path / "job.3mf").write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "High Flow")],
                plate_flow="1",
                project_flow=["High Flow"],
            )
        )
        candidate = _candidates_for(
            self._item(
                tmp_path,
                metadata={"nozzle_diameter": 0.4, "nozzle_volume_type": "Standard"},
            )
        )[0]
        assert candidate.requirements.flow == "High Flow"


class TestStartPrintFlowGuard:
    @pytest.mark.asyncio
    async def test_same_diameter_high_flow_slice_on_standard_nozzle_blocks(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4, sliced_flow="High Flow")
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HS01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status == "failed"
        assert "High Flow" in item.error_message and "Standard" in item.error_message
        ctx.upload.assert_not_called()
        ctx.start_print.assert_not_called()

    @pytest.mark.asyncio
    async def test_matching_flow_proceeds(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4, sliced_flow="High Flow")
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HH01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status != "failed"
        ctx.start_print.assert_called_once()

    @pytest.mark.asyncio
    async def test_reverse_standard_slice_on_high_flow_nozzle_blocks(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4, sliced_flow="Standard")
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HH01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status == "failed"
        assert "Standard" in item.error_message and "High Flow" in item.error_message
        ctx.upload.assert_not_called()

    @pytest.mark.asyncio
    async def test_e3d_flow_blocks_plain_high_flow(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4, sliced_flow="E3D High Flow")
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HH01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status == "failed"
        assert "E3D High Flow" in item.error_message

    @pytest.mark.asyncio
    async def test_e3d_flow_matches_hb_code(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4, sliced_flow="E3D High Flow")
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HB01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status != "failed"
        ctx.start_print.assert_called_once()

    @pytest.mark.asyncio
    async def test_unknown_file_flow_is_fail_safe(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4)
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HS01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status != "failed"
        ctx.start_print.assert_called_once()

    @pytest.mark.asyncio
    async def test_unknown_printer_flow_is_fail_safe(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4, sliced_flow="High Flow")
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=[""])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status != "failed"
        ctx.start_print.assert_called_once()

    @pytest.mark.asyncio
    async def test_file_flow_is_read_when_archive_metadata_lacks_it(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4)
        ctx.archive_abs.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "High Flow")],
                plate_flow="1",
                project_flow=["High Flow"],
            )
        )
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HS01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status == "failed"
        assert "High Flow" in item.error_message
        ctx.upload.assert_not_called()

    @pytest.mark.asyncio
    async def test_file_flow_takes_precedence_over_stale_archive_metadata(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4, sliced_flow="Standard")
        ctx.archive_abs.write_bytes(
            _3mf(
                filaments=[(1, None, "0.4", "High Flow")],
                plate_flow="1",
                project_flow=["High Flow"],
            )
        )
        await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HS01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status == "failed"
        assert "High Flow" in item.error_message
        ctx.upload.assert_not_called()


class TestAnyPrinterFlowPick:
    @pytest.fixture
    async def farm(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        import backend.app.models  # noqa: F401 - populate Base.metadata
        from backend.app.core.database import Base
        from backend.app.models.printer import Printer

        engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(engine, expire_on_commit=False)
        async with session_maker() as db:
            db.add_all(
                [
                    Printer(
                        id=pid,
                        name=f"P2S-{pid}",
                        serial_number=f"P2S000{pid}",
                        ip_address=f"192.0.2.{pid}",
                        access_code="x",
                        model="P2S",
                        is_active=True,
                        runtime_seconds=pid * 3600,
                    )
                    for pid in (1, 2)
                ]
            )
            await db.commit()
        try:
            yield SimpleNamespace(session_maker=session_maker, patch=patch)
        finally:
            await engine.dispose()

    async def _pick(self, farm, states, **kwargs):
        from backend.app.services.print_scheduler import PrintScheduler

        scheduler = PrintScheduler()
        with (
            farm.patch("backend.app.services.print_scheduler.printer_manager.get_status", lambda pid: states.get(pid)),
            farm.patch("backend.app.services.print_scheduler.printer_manager.is_connected", lambda pid: True),
            farm.patch.object(scheduler, "_is_printer_idle", lambda pid, *_a, **_k: True),
        ):
            async with farm.session_maker() as db:
                return await scheduler._find_idle_printer_for_model(db, "P2S", set(), **kwargs)

    @pytest.mark.asyncio
    async def test_picks_the_printer_with_the_required_flow(self, farm):
        from types import SimpleNamespace

        states = {
            1: SimpleNamespace(
                nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01")],
                nozzle_rack=[],
            ),
            2: SimpleNamespace(
                nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HH01")],
                nozzle_rack=[],
            ),
        }
        assert await self._pick(
            farm,
            states,
            sliced_nozzle=0.4,
            requirements=SliceNozzleRequirements(flow="High Flow"),
        ) == (2, None)

    @pytest.mark.asyncio
    async def test_none_fitting_names_the_flow(self, farm):
        from types import SimpleNamespace

        states = {
            1: SimpleNamespace(
                nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01")],
                nozzle_rack=[],
            ),
            2: SimpleNamespace(
                nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01")],
                nozzle_rack=[],
            ),
        }
        printer_id, reason = await self._pick(
            farm,
            states,
            sliced_nozzle=0.4,
            requirements=SliceNozzleRequirements(flow="High Flow"),
        )
        assert printer_id is None
        assert "High Flow" in reason
        assert "Standard" in reason

    @pytest.mark.asyncio
    async def test_dual_file_per_side_flow_mismatch_blocks(self, archive_case):
        from backend.app.models.print_queue import PrintQueueItem

        ctx = await archive_case(sliced_nozzle=0.4)
        ctx.archive_abs.write_bytes(
            _3mf(
                filaments=[(1, 0, "0.4", "Standard"), (2, 1, "0.4", "High Flow")],
                nozzle_diameter=("0.4", "0.4"),
                physical=("1", "0"),
            )
        )
        await _run_start_print(ctx, installed_nozzles=["0.4", "0.4"], nozzle_types=["HH01", "HH01"])
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, ctx.queue_item_id)
        assert item.status == "failed"
        assert "left nozzle for 0.4mm Standard" in item.error_message
        ctx.upload.assert_not_called()
