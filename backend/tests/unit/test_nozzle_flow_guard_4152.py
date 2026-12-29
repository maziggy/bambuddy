"""The start guard compares the nozzle's flow, not only its size (#4152).

A 0.4 High Flow file passed the diameter check onto a 0.4 Standard nozzle, and
the printer then warned that the nozzle does not match the file (HMS
0500-803C). Printers report the flow as the first two letters of the nozzle
type (P2S fw 01.03.00.00, measured by the reporter): ``HH`` High Flow, ``HS``
Standard, ``HB`` E3D High Flow; the digits after it are the material. Both
slicers write the flow to ``nozzle_volume_type`` in project_settings.config.
"""

import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import ValidationError

from backend.app.core.printer_scope import ALL_PRINTERS
from backend.app.models.library import LibraryFile
from backend.app.schemas.slicer import PresetRef, SliceRequest
from backend.app.services.nozzle_volume_type import E3D_HIGH_FLOW, fitted_nozzles, flow_of
from backend.app.services.print_scheduler import (
    PrintScheduler,
    _candidates_for,
    _extruder_flow_misses,
    _file_extruder_flows,
    _flow_mismatch_message,
    _ModelCandidate,
    _wrong_nozzle_label,
)
from backend.app.services.slicer_api import SlicerApiService, SlicerInputError
from backend.app.utils.threemf_tools import extract_extruder_flows_from_3mf
from backend.tests.unit.test_scheduler_nozzle_mismatch import (  # noqa: F401 - fixture
    PrintQueueItem,
    _run_start_print,
    archive_case,
)
from backend.tests.unit.test_scheduler_nozzle_pick_3536 import (  # noqa: F401 - fixture
    TestQueuePassNozzle,
    _find,
    _get_item,
    _item,
    _load,
    a1_farm,
)


def _3mf(*, flows, physical=None, filaments=None, sizes=None) -> bytes:
    """A sliced 3MF whose project names ``flows``; ``filaments`` are (slot, group_id)."""
    project: dict = {"nozzle_volume_type": flows}
    if physical is not None:
        project["physical_extruder_map"] = physical
    if sizes is not None:
        project["nozzle_diameter"] = sizes
    elems = "".join(
        f'<filament id="{slot}" type="PLA" color="#FFFFFF" group_id="{group}"/>' for slot, group in filaments or []
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config", f'<config><plate><metadata key="index" value="1"/>{elems}</plate></config>'
        )
        zf.writestr("Metadata/project_settings.config", json.dumps(project))
    return buf.getvalue()


def _p2s(nozzle_type, diameter="0.4"):
    return SimpleNamespace(
        nozzles=[
            SimpleNamespace(nozzle_diameter=diameter, nozzle_type=nozzle_type),
            SimpleNamespace(nozzle_diameter="", nozzle_type=""),
        ],
        nozzle_rack=[],
    )


def _h2d(left_type, right_type):
    return SimpleNamespace(
        nozzles=[
            SimpleNamespace(nozzle_diameter="0.4", nozzle_type=right_type),
            SimpleNamespace(nozzle_diameter="0.4", nozzle_type=left_type),
        ],
        nozzle_rack=[],
    )


def _h2c(rack):
    """An H2C: the carriage (id 0) mounted, the fixed left hotend, ``rack`` docked."""
    return SimpleNamespace(
        nozzles=[
            SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01"),
            SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01"),
        ],
        nozzle_rack=[
            {"id": 0, "diameter": "0.4", "type": "HS01", "max_temp": 350, "serial_number": "A"},
            {"id": 1, "diameter": "0.4", "type": "HS01", "max_temp": 0, "serial_number": "N/A"},
            *rack,
        ],
    )


class TestFlowsFrom3mf:
    def test_a_single_extruder_file(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_3mf(flows=["High Flow"], physical=["0"]))
        assert extract_extruder_flows_from_3mf(path) == {0: "High Flow"}

    def test_e3d_high_flow_and_a_plain_string(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_3mf(flows="E3D High Flow"))
        assert extract_extruder_flows_from_3mf(path) == {0: "E3D High Flow"}

    def test_a_dual_file_gives_the_extruders_its_plate_prints_from(self, tmp_path):
        path = tmp_path / "job.3mf"
        # Slicer extruder 1 is MQTT 1 (left), 2 is MQTT 0 (right); the plate's
        # one filament is on group 0, the left.
        path.write_bytes(
            _3mf(flows=["High Flow", "Standard"], physical=["1", "0"], sizes=["0.4", "0.4"], filaments=[(1, 0)])
        )
        assert extract_extruder_flows_from_3mf(path, plate_id=1) == {1: "High Flow"}

    def test_a_dual_file_without_the_placement_is_unknown(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_3mf(flows=["High Flow", "Standard"], physical=["1", "0"], sizes=["0.4", "0.4"]))
        assert extract_extruder_flows_from_3mf(path, plate_id=1) is None

    def test_no_flow_or_no_file_is_unknown(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_3mf(flows=[]))
        assert extract_extruder_flows_from_3mf(path) is None
        path.write_bytes(_3mf(flows=[""]))
        assert extract_extruder_flows_from_3mf(path) is None
        path.write_bytes(_3mf(flows=["Standard", "High Flow"], physical=["0"]))
        assert extract_extruder_flows_from_3mf(path) is None
        # Two extruders and no map: which is which is unknown.
        path.write_bytes(_3mf(flows=["Standard", "High Flow"], sizes=["0.4", "0.4"], filaments=[(1, 0)]))
        assert extract_extruder_flows_from_3mf(path) is None
        path.write_bytes(b"not a zip")
        assert extract_extruder_flows_from_3mf(path) is None

    def test_the_queue_reads_it_from_the_library_file(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_3mf(flows=["High Flow"]))
        assert _file_extruder_flows(None, SimpleNamespace(file_path=str(path)), None) == {0: "High Flow"}
        assert _file_extruder_flows(None, None, None) is None


class TestFlowMisses:
    def test_a_high_flow_file_on_a_standard_nozzle(self):
        assert _extruder_flow_misses(_p2s("HS01"), {0: "High Flow"}) == [(0, "HH", ("HS",), False)]
        message = _flow_mismatch_message(_p2s("HS01"), {0: "High Flow"}, 0.4)
        assert message == (
            "File sliced for a 0.4mm High Flow nozzle, but the printer has a Standard nozzle. "
            "Re-slice it for the fitted nozzle, or fit the matching nozzle before printing."
        )

    def test_the_reverse_and_e3d(self):
        assert _extruder_flow_misses(_p2s("HH01"), {0: "Standard"}) == [(0, "HS", ("HH",), False)]
        assert _extruder_flow_misses(_p2s("HH05"), {0: "E3D High Flow"}) == [(0, "HB", ("HH",), False)]
        assert _extruder_flow_misses(_p2s("HB01"), {0: "High Flow"}) == [(0, "HH", ("HB",), False)]

    def test_the_same_flow_whatever_the_material(self):
        for nozzle_type, flow in (
            ("HH01", "High Flow"),
            ("HH05", "High Flow"),
            ("HS00", "Standard"),
            ("HB01", "E3D High Flow"),
        ):
            assert _extruder_flow_misses(_p2s(nozzle_type), {0: flow}) == []
        assert _flow_mismatch_message(_p2s("HH01"), {0: "High Flow"}) is None

    def test_unknown_on_either_side_never_blocks(self):
        # X1 / P1 report the material, not the flow.
        assert _extruder_flow_misses(_p2s("hardened_steel"), {0: "High Flow"}) == []
        assert _extruder_flow_misses(_p2s(""), {0: "High Flow"}) == []
        assert _extruder_flow_misses(_p2s("HS01"), {0: "Hybrid"}) == []
        assert _extruder_flow_misses(_p2s("HH01"), {0: "Hybrid"}) == []
        assert _extruder_flow_misses(_p2s("HS01"), None) == []
        assert _extruder_flow_misses(None, {0: "High Flow"}) == []
        assert _extruder_flow_misses(_p2s("HS01"), {5: "High Flow"}) == []
        # A malformed file's extruder id doesn't wrap round to the last nozzle.
        assert _extruder_flow_misses(_h2d(left_type="HS01", right_type="HH01"), {-1: "High Flow"}) == []

    def test_a_dual_nozzle_printer_per_side(self):
        state = _h2d(left_type="HS01", right_type="HH01")
        assert _extruder_flow_misses(state, {1: "High Flow", 0: "High Flow"}) == [(1, "HH", ("HS",), False)]
        assert _extruder_flow_misses(state, {0: "High Flow"}) == []
        message = _flow_mismatch_message(state, {1: "High Flow"}, 0.4, {1: 0.4})
        assert "a 0.4mm High Flow nozzle on the left" in message
        assert "a Standard nozzle on the left" in message


class TestRackFlows:
    def test_a_docked_nozzle_of_the_size_and_flow_fits(self):
        state = _h2c([{"id": 16, "diameter": "0.4", "type": "HH01", "max_temp": 350, "serial_number": "B"}])
        assert _extruder_flow_misses(state, {0: "High Flow"}, 0.4) == []

    def test_only_other_flows_of_the_size_block(self):
        state = _h2c(
            [
                {"id": 16, "diameter": "0.4", "type": "HS05", "max_temp": 350, "serial_number": "B"},
                # High Flow, but another size: the slice can't print with it.
                {"id": 17, "diameter": "0.6", "type": "HH01", "max_temp": 350, "serial_number": "C"},
            ]
        )
        assert _extruder_flow_misses(state, {0: "High Flow"}, 0.4) == [(0, "HH", ("HS",), True)]
        assert "only Standard nozzles of that size in the nozzle rack" in _flow_mismatch_message(
            state, {0: "High Flow"}, 0.4
        )

    def test_the_carriage_size_is_its_own(self):
        # The file's one size is the left hotend's; the carriage prints 0.6.
        state = _h2c(
            [
                {"id": 16, "diameter": "0.4", "type": "HS01", "max_temp": 350, "serial_number": "B"},
                {"id": 17, "diameter": "0.6", "type": "HH01", "max_temp": 350, "serial_number": "C"},
            ]
        )
        assert _extruder_flow_misses(state, {0: "High Flow"}, 0.4, {0: 0.6, 1: 0.4}) == []

    def test_a_parked_carriage_does_not_count(self):
        # The carriage keeps the last nozzle's details after parking it.
        state = _h2c([{"id": 16, "diameter": "0.4", "type": "HS01", "max_temp": 350, "serial_number": "B"}])
        state.nozzle_rack[0] = {"id": 0, "diameter": "0.4", "type": "HH01", "max_temp": 0, "serial_number": "N/A"}
        assert _extruder_flow_misses(state, {0: "High Flow"}, 0.4) == [(0, "HH", ("HS",), True)]

    def test_a_rack_nozzle_without_a_flow_fits(self):
        state = _h2c([{"id": 16, "diameter": "0.4", "type": "", "max_temp": 350, "serial_number": "B"}])
        assert _extruder_flow_misses(state, {0: "High Flow"}, 0.4) == []


class TestAnyModelPick:
    def test_a_printer_with_another_flow_is_passed_over(self):
        assert _wrong_nozzle_label("P2S-1", _p2s("HS01"), 0.4, None, {0: "High Flow"}) == "P2S-1 (Standard)"
        assert _wrong_nozzle_label("P2S-1", _p2s("HH01"), 0.4, None, {0: "High Flow"}) is None
        assert _wrong_nozzle_label("P2S-1", _p2s("HS01"), 0.4, None, None) is None

    def test_a_dual_nozzle_printer_names_the_side(self):
        state = _h2d(left_type="HS01", right_type="HH01")
        assert _wrong_nozzle_label("H2D-1", state, 0.4, {1: 0.4}, {1: "High Flow"}) == "H2D-1 (left Standard)"

    def test_the_size_still_comes_first(self):
        assert _wrong_nozzle_label("P2S-1", _p2s("HS01", "0.6"), 0.4, None, {0: "High Flow"}) == "P2S-1 (0.6mm)"


@pytest.mark.asyncio
async def test_start_print_blocks_a_flow_mismatch_before_upload(archive_case):  # noqa: F811
    ctx = await archive_case(sliced_nozzle=0.4)
    ctx.archive_abs.write_bytes(_3mf(flows=["High Flow"], physical=["0"]))
    await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HS01"])

    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, ctx.queue_item_id)
    assert item.status == "failed"
    assert "High Flow" in item.error_message and "Standard" in item.error_message
    ctx.upload.assert_not_called()
    ctx.start_print.assert_not_called()


@pytest.mark.asyncio
async def test_start_print_proceeds_on_the_same_flow(archive_case):  # noqa: F811
    ctx = await archive_case(sliced_nozzle=0.4)
    ctx.archive_abs.write_bytes(_3mf(flows=["High Flow"], physical=["0"]))
    await _run_start_print(ctx, installed_nozzles=["0.4"], nozzle_types=["HH01"])

    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, ctx.queue_item_id)
    assert item.status != "failed"
    ctx.start_print.assert_called_once()


class TestE3dHighFlowSlicing:
    def test_the_printer_code_names_it(self):
        assert flow_of("HB01") == E3D_HIGH_FLOW
        nozzles = fitted_nozzles(_p2s("HB01"), 1)
        assert [n.flow for n in nozzles] == ["E3D High Flow"]

    def test_the_slice_request_takes_it(self):
        def request(flows):
            return SliceRequest(
                printer_preset=PresetRef(source="local", id="p"),
                process_preset=PresetRef(source="local", id="q"),
                filament_presets=[PresetRef(source="local", id="f")],
                nozzle_volume_type=flows,
            )

        assert request(["E3D High Flow"]).nozzle_volume_type == ["E3D High Flow"]
        with pytest.raises(ValidationError):
            request(["Turbo"])


@pytest.mark.asyncio
async def test_an_old_sidecar_says_it_is_too_old_for_e3d():
    """A sidecar from before E3D High Flow answers 400. Slicing that nozzle for
    Standard instead would give a file the start check refuses, so the slice
    fails and says what to do."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("latin-1")
        sent.append(body.split('name="nozzleVolumeType"\r\n\r\n', 1)[1].split("\r\n", 1)[0])
        return httpx.Response(400, json={"message": 'Invalid nozzleVolumeType "E3D High Flow,High Flow"'})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
    service = SlicerApiService("http://sidecar:3000", client=client)
    try:
        with pytest.raises(SlicerInputError, match="too old for E3D High Flow"):
            await service.slice_with_profiles(
                model_bytes=b"solid x\nendsolid x\n",
                model_filename="m.stl",
                printer_profile_json="{}",
                process_profile_json="{}",
                filament_profile_jsons=["{}"],
                nozzle_volume_type=["E3D High Flow", "High Flow"],
            )
    finally:
        await client.aclose()
    assert sent == ["E3D High Flow,High Flow"]


@pytest.mark.asyncio
async def test_another_refusal_keeps_the_sidecar_message():
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(400, json={"message": "Invalid bedType"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
    service = SlicerApiService("http://sidecar:3000", client=client)
    try:
        with pytest.raises(SlicerInputError, match="Invalid bedType"):
            await service.slice_with_profiles(
                model_bytes=b"solid x\nendsolid x\n",
                model_filename="m.stl",
                printer_profile_json="{}",
                process_profile_json="{}",
                filament_profile_jsons=["{}"],
                nozzle_volume_type=["E3D High Flow"],
            )
    finally:
        await client.aclose()
    assert len(sent) == 1


# --- "Any <model>" pick and its wait reason ---------------------------------


def test_candidates_carry_the_file_flows(tmp_path):
    path = tmp_path / "job.3mf"
    path.write_bytes(_3mf(flows=["High Flow"]))
    item = _item(library_file=SimpleNamespace(file_path=str(path), file_metadata={"nozzle_diameter": 0.4}))
    assert [c.extruder_flows for c in _candidates_for(item)] == [{0: "High Flow"}]
    variant = SimpleNamespace(
        id=1,
        position=1,
        attempt_count=0,
        target_model="A1",
        required_filament_types=None,
        filament_overrides=None,
        plate_id=None,
        library_file=SimpleNamespace(deleted_at=None, file_path=str(path), file_metadata={"nozzle_diameter": 0.4}),
    )
    assert [c.extruder_flows for c in _candidates_for(_item(variants=[variant]))] == [{0: "High Flow"}]


class TestMatcherFlow:
    @pytest.mark.asyncio
    async def test_skips_the_printer_with_the_wrong_flow(self, a1_farm):  # noqa: F811
        states = {1: _p2s("HS01"), 2: _p2s("HH01")}
        found = await _find(a1_farm, PrintScheduler(), states, sliced_nozzle=0.4, extruder_flows={0: "High Flow"})
        assert found == (2, None)

    @pytest.mark.asyncio
    async def test_no_printer_fits_names_size_and_flow(self, a1_farm):  # noqa: F811
        states = {1: _p2s("HS01"), 2: _p2s("HS05")}
        found = await _find(a1_farm, PrintScheduler(), states, sliced_nozzle=0.4, extruder_flows={0: "High Flow"})
        assert found == (
            None,
            "No A1 has the nozzle the file is sliced for (0.4mm High Flow): A1-1 (Standard), A1-2 (Standard)",
        )

    @pytest.mark.asyncio
    async def test_a_size_mismatch_keeps_the_size_wording(self, a1_farm):  # noqa: F811
        # Every slicer writes a flow; only a printer held back for it changes the text.
        states = {1: _p2s("HS01", "0.6"), 2: _p2s("HH01", "0.6")}
        _, reason = await _find(a1_farm, PrintScheduler(), states, sliced_nozzle=0.4, extruder_flows={0: "Standard"})
        assert reason == "No A1 has a 0.4mm nozzle: A1-1 (0.6mm), A1-2 (0.6mm)"

    @pytest.mark.asyncio
    async def test_a_one_sided_file_keeps_its_side(self, a1_farm):  # noqa: F811
        states = {1: _h2d(left_type="HS01", right_type="HH01"), 2: _h2d(left_type="HS01", right_type="HH01")}
        _, reason = await _find(
            a1_farm,
            PrintScheduler(),
            states,
            sliced_nozzle=0.4,
            extruder_nozzles={1: 0.4},
            extruder_flows={1: "High Flow"},
        )
        assert reason == (
            "No A1 has the nozzle the file is sliced for (left 0.4mm High Flow): "
            "A1-1 (left Standard), A1-2 (left Standard)"
        )

    @pytest.mark.asyncio
    async def test_an_unknown_flow_keeps_the_size_wording(self, a1_farm):  # noqa: F811
        states = {1: _p2s("HS01", "0.6"), 2: _p2s("HS01", "0.6")}
        _, reason = await _find(a1_farm, PrintScheduler(), states, sliced_nozzle=0.4, extruder_flows={0: "Hybrid"})
        assert reason.startswith("No A1 has a 0.4mm nozzle: ")


# --- The queue paths pass the flows on ---------------------------------------


async def _add_any_a1_high_flow(ctx, tmp_path, **fields):
    path = tmp_path / "part-a.gcode.3mf"
    path.write_bytes(_3mf(flows=["High Flow"], physical=["0"]))
    async with ctx.session_maker() as db:
        lib = LibraryFile(
            filename="part-a.gcode.3mf",
            file_path=str(path),
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"nozzle_diameter": 0.4},
        )
        db.add(lib)
        await db.flush()
        values = {"status": "pending", "position": 1, "target_model": "A1", "library_file_id": lib.id}
        values.update(fields)
        item = PrintQueueItem(**values)
        db.add(item)
        await db.commit()
        return item.id


class TestQueuePaths:
    @pytest.mark.asyncio
    async def test_the_queue_pass_goes_to_the_printer_with_the_flow(self, a1_farm, tmp_path):  # noqa: F811
        item_id = await _add_any_a1_high_flow(a1_farm, tmp_path)
        launched, _ = await TestQueuePassNozzle()._pass(a1_farm, {1: _p2s("HS01"), 2: _p2s("HH01")})
        assert launched.call_args[0][1] == {item_id: 2}

    @pytest.mark.asyncio
    async def test_the_queue_pass_waits_with_the_flow_reason(self, a1_farm, tmp_path):  # noqa: F811
        item_id = await _add_any_a1_high_flow(a1_farm, tmp_path)
        await TestQueuePassNozzle()._pass(a1_farm, {1: _p2s("HS01"), 2: _p2s("HS01")})
        item = await _get_item(a1_farm, item_id)
        assert item.waiting_reason == (
            "No A1 has the nozzle the file is sliced for (0.4mm High Flow): A1-1 (Standard), A1-2 (Standard)"
        )

    @pytest.mark.asyncio
    async def test_a_short_hold_moves_only_to_the_flow(self, a1_farm, tmp_path):  # noqa: F811
        item_id = await _add_any_a1_high_flow(a1_farm, tmp_path, printer_id=1, manual_start=True, filament_short=True)
        scheduler = PrintScheduler()
        states = {1: _p2s("HH01"), 2: _p2s("HS01")}

        async def short_on(db, item, printer_id, *, require_known=False):
            return printer_id == 1

        with (
            patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
            patch("backend.app.services.print_scheduler.printer_manager.get_status", lambda pid: states.get(pid)),
            patch.object(scheduler, "_filament_short_on", AsyncMock(side_effect=short_on)),
            patch.object(scheduler, "_unmatched_on", AsyncMock(return_value=[])),
            patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
        ):
            async with a1_farm.session_maker() as db:
                item = await _load(db, item_id)
                moved = await scheduler._release_short_model_hold(db, item, set(), False, ALL_PRINTERS)
        assert (moved, item.printer_id) == (False, 1)

    @pytest.mark.asyncio
    async def test_drying_counts_only_printers_with_the_flow(self, a1_farm, tmp_path):  # noqa: F811
        item_id = await _add_any_a1_high_flow(a1_farm, tmp_path)
        states = {1: _p2s("HS01"), 2: _p2s("HH01")}
        with patch("backend.app.services.print_scheduler.printer_manager.get_status", lambda pid: states.get(pid)):
            async with a1_farm.session_maker() as db:
                item = await _load(db, item_id)
                assert await PrintScheduler()._model_job_printer_ids(db, item, ALL_PRINTERS, {}) == {2}

    @pytest.mark.asyncio
    async def test_waking_skips_the_printer_with_another_flow(self, a1_farm):  # noqa: F811
        scheduler = PrintScheduler()
        plug = SimpleNamespace(id=1, auto_on=True, enabled=True, controls_printer_power=True)
        states = {1: _p2s("HS01"), 2: _p2s("HH01")}
        with (
            patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=False)),
            patch(
                "backend.app.services.print_scheduler.printer_manager.is_awaiting_plate_clear",
                MagicMock(return_value=False),
            ),
            patch("backend.app.services.print_scheduler.printer_manager.get_status", lambda pid: states.get(pid)),
            patch.object(scheduler, "_cached_filament_shortfall", MagicMock(return_value=[])),
            patch.object(scheduler, "_get_smart_plugs", AsyncMock(return_value=[plug])),
            patch.object(scheduler, "_power_on_and_wait", AsyncMock(return_value=True)),
        ):
            async with a1_farm.session_maker() as db:
                woken = await scheduler._wake_printer_for_model(
                    db,
                    [
                        _ModelCandidate(
                            target_model="A1",
                            sliced_for=None,
                            required_filament_types=None,
                            filament_overrides=None,
                            sliced_nozzle=0.4,
                            extruder_flows={0: "High Flow"},
                        )
                    ],
                    None,
                    set(),
                    {1, 2},
                    require_plate_clear=False,
                )
        assert woken == (2, 2)


@pytest.mark.asyncio
async def test_the_printer_kept_free_has_the_flow():
    """The printer a waiting "any model" job keeps free (#3587) must be one it can print on."""
    scheduler = PrintScheduler()
    printers = [SimpleNamespace(id=pid, name=f"P2S-{pid}", model="P2S") for pid in (1, 2)]
    states = {1: _p2s("HS01"), 2: _p2s("HH01")}
    with (
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.printer_manager.get_status", lambda pid: states.get(pid)),
        patch.object(scheduler, "_printers_for_model", AsyncMock(return_value=printers)),
        patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
    ):
        reserved = await scheduler._reservable_printer_for_model(
            None,
            [
                _ModelCandidate(
                    target_model="P2S",
                    sliced_for=None,
                    required_filament_types=None,
                    filament_overrides=None,
                    sliced_nozzle=0.4,
                    extruder_flows={0: "High Flow"},
                )
            ],
            set(),
            SimpleNamespace(target_location=None, require_previous_success=False),
            None,
            False,
        )
    assert reserved.id == 2
