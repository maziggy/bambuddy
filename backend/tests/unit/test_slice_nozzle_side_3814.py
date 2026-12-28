"""Slicing and printing on a dual-nozzle printer with two nozzle sizes (#3814).

An H2D with a 0.2 mm nozzle on the left and a 0.4 mm one on the right, sliced
with "Bambu Lab H2D 0.4 nozzle": the slicer printed every filament from
extruder 1, the left nozzle, so the file was 0.4 mm G-code for the 0.2 mm
nozzle, and the start guard (#1899) let it through because the right nozzle
is 0.4. Now the slice puts each filament on a side of the profile's size,
the Slice dialog can pick the side, and the start guard checks each side.
"""

import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.app.models.printer import Printer
from backend.app.schemas.slicer import PresetRef, SliceRequest
from backend.app.services import nozzle_fit
from backend.app.services.nozzle_fit import fit_filament_map, fitted_nozzles_for, side_fits, used_extruders
from backend.app.services.nozzle_volume_type import FittedNozzle, plan_nozzle_volume_type, profile_extruders
from backend.app.services.print_scheduler import (
    _extruder_mismatch_message,
    _extruder_misses,
    _file_slice_requirements,
    _wrong_nozzle_label,
    describe_extruder_nozzles,
)
from backend.app.services.slicer_api import SlicerApiServerError
from backend.app.utils.threemf_tools import (
    NozzleRequirement,
    SliceNozzleRequirements,
    extract_extruder_nozzles_from_3mf,
    extract_nozzle_mapping_from_3mf,
)
from backend.tests.unit.test_slice_filament_map import TestSliceRouteWiring as FilamentMapRouteWiring

pytestmark = pytest.mark.unit

H2D_04 = json.dumps(
    {
        "name": "Bambu Lab H2D 0.4 nozzle",
        "printer_model": "Bambu Lab H2D",
        "nozzle_diameter": ["0.4", "0.4"],
        "physical_extruder_map": ["1", "0"],
    }
)
# A stock preset reaches the slice route as a stub the sidecar expands.
H2D_04_STUB = json.dumps({"name": "Bambu Lab H2D 0.4 nozzle", "inherits": "Bambu Lab H2D 0.4 nozzle", "from": "system"})

# MQTT id 1 is the left nozzle, slicer extruder 1; id 0 the right, extruder 2.
LEFT_02_RIGHT_04 = [FittedNozzle(0, "0.4", "Standard"), FittedNozzle(1, "0.2", "High Flow")]
LEFT_04_RIGHT_02 = [FittedNozzle(0, "0.2", "Standard"), FittedNozzle(1, "0.4", "High Flow")]
BOTH_04 = [FittedNozzle(0, "0.4", "Standard"), FittedNozzle(1, "0.4", "High Flow")]
# #4054: an X2D with 0.6 mm on the left and 0.4 mm on the right, sliced for 0.6.
X2D_06 = json.dumps(
    {
        "name": "Bambu Lab X2D 0.6 nozzle",
        "printer_model": "Bambu Lab X2D",
        "nozzle_diameter": ["0.6", "0.6"],
        "physical_extruder_map": ["1", "0"],
    }
)
LEFT_06_RIGHT_04 = [FittedNozzle(0, "0.4", "Standard"), FittedNozzle(1, "0.6", "Standard")]
BOTH_06 = [FittedNozzle(0, "0.6", "Standard"), FittedNozzle(1, "0.6", "Standard")]


class TestProfileExtruders:
    def test_a_full_profile_states_its_sizes(self):
        assert profile_extruders(H2D_04) == [("0.4", 1), ("0.4", 0)]

    def test_a_stock_stub_takes_the_size_from_its_name(self):
        assert profile_extruders(H2D_04_STUB, "H2D") == [("0.4", 1), ("0.4", 0)]

    def test_a_single_nozzle_stub(self):
        stub = json.dumps({"name": "Bambu Lab P2S 0.8 nozzle", "inherits": "Bambu Lab P2S 0.8 nozzle"})
        assert profile_extruders(stub, "P2S") == [("0.8", 0)]

    @pytest.mark.parametrize("profile", ["not json", "[]", json.dumps({"name": "My printer"})])
    def test_nothing_to_go_on(self, profile):
        assert profile_extruders(profile, "H2D") is None


class TestNozzleFlowOnTheUsedSide:
    def test_the_side_the_slice_prints_from_decides(self):
        # The right nozzle is the 0.4; the left's flow is taken as it is.
        assert plan_nozzle_volume_type(H2D_04, LEFT_02_RIGHT_04, {2}) == ["High Flow", "Standard"]

    def test_a_used_side_of_another_size_says_nothing(self):
        assert plan_nozzle_volume_type(H2D_04, LEFT_02_RIGHT_04, {1}) is None

    def test_every_side_counts_when_the_map_is_unknown(self):
        assert plan_nozzle_volume_type(H2D_04, LEFT_02_RIGHT_04) is None
        assert plan_nozzle_volume_type(H2D_04, BOTH_04) == ["High Flow", "Standard"]

    def test_an_unused_side_without_a_flow_is_standard(self):
        nozzles = [FittedNozzle(0, "0.4", "High Flow"), FittedNozzle(1, "0.2", None)]
        assert plan_nozzle_volume_type(H2D_04, nozzles, {2}) == ["Standard", "High Flow"]

    def test_a_stock_stub_is_read_with_its_model(self):
        assert plan_nozzle_volume_type(H2D_04_STUB, BOTH_04, None, "H2D") == ["High Flow", "Standard"]


class TestFitFilamentMap:
    def test_the_report_one_filament_moves_to_the_right(self):
        assert fit_filament_map(H2D_04, None, 1, LEFT_02_RIGHT_04) == [2]

    def test_a_stock_stub_is_fitted_too(self):
        assert fit_filament_map(H2D_04_STUB, None, 1, LEFT_02_RIGHT_04, model="H2D") == [2]

    def test_both_sides_fit_leaves_the_map_alone(self):
        planned = [1, 2]
        assert fit_filament_map(H2D_04, planned, 2, BOTH_04) is planned
        assert fit_filament_map(H2D_04, None, 2, BOTH_04) is None

    def test_a_spool_plan_onto_the_wrong_side_comes_back(self):
        assert fit_filament_map(H2D_04, [1, 2], 2, LEFT_04_RIGHT_02) == [1, 1]
        assert fit_filament_map(H2D_04, [1, 2], 2, LEFT_02_RIGHT_04) == [2, 2]

    def test_a_side_picked_by_hand_stays(self):
        assert fit_filament_map(H2D_04, [1, 1], 2, LEFT_02_RIGHT_04, locked={0}) == [1, 2]

    def test_an_unused_slot_stays(self):
        assert fit_filament_map(H2D_04, None, 2, LEFT_02_RIGHT_04, used_slots={2}) == [1, 2]

    def test_the_left_fitting_is_sent_although_nothing_moves(self):
        # #4054: 0.6 left, 0.4 right, a 0.6 profile. Without a map OrcaSlicer
        # spread the filaments over both nozzles, so the left is named.
        assert fit_filament_map(X2D_06, None, 3, LEFT_06_RIGHT_04) == [1, 1, 1]

    def test_a_map_that_already_fits_is_returned_as_it_is(self):
        planned = [1, 1, 1]
        assert fit_filament_map(X2D_06, planned, 3, LEFT_06_RIGHT_04) is planned

    def test_neither_side_fits_moves_nothing(self):
        nozzles = [FittedNozzle(0, "0.6", None), FittedNozzle(1, "0.2", None)]
        assert fit_filament_map(H2D_04, None, 1, nozzles) is None

    def test_an_unknown_size_moves_nothing(self):
        nozzles = [FittedNozzle(0, "0.4", None), FittedNozzle(1, None, None)]
        assert fit_filament_map(H2D_04, None, 1, nozzles) is None
        assert side_fits(H2D_04, nozzles, None) == {1: None, 2: True}

    def test_a_single_nozzle_profile_is_left_alone(self):
        p2s = json.dumps({"name": "Bambu Lab P2S 0.4 nozzle", "nozzle_diameter": ["0.4"]})
        assert fit_filament_map(p2s, None, 1, [FittedNozzle(0, "0.2", None)]) is None

    def test_used_extruders(self):
        assert used_extruders(None, 2, None) == {1}
        assert used_extruders([1, 2], 2, {2}) == {2}
        assert used_extruders([2, 2], 2, None) == {2}


class TestFittedNozzlesFor:
    @pytest.fixture
    def printers(self, monkeypatch):
        rows: list[Printer] = []
        statuses: dict[int, object] = {}
        monkeypatch.setattr(nozzle_fit.printer_manager, "get_status", lambda pid: statuses.get(pid))
        db = MagicMock()

        async def execute(query):
            assert "ORDER BY printers.name" in str(query)
            return MagicMock(scalars=lambda: MagicMock(all=lambda: sorted(rows, key=lambda p: p.name)))

        db.execute = execute

        def add(pid, name, left, right, *, connected=True, model="H2D"):
            rows.append(Printer(id=pid, name=name, model=model, nozzle_count=2, is_active=True))
            statuses[pid] = SimpleNamespace(
                connected=connected,
                nozzles=[
                    SimpleNamespace(nozzle_type="HS01", nozzle_diameter=right),
                    SimpleNamespace(nozzle_type="HS01", nozzle_diameter=left),
                ],
            )

        return SimpleNamespace(db=db, add=add)

    async def test_every_connected_printer_by_name_that_reports_sizes(self, printers):
        printers.add(1, "Workshop", "0.4", "0.4")
        printers.add(2, "Basement", "0.2", "0.4", connected=False)
        printers.add(3, "Attic", "", "0.4")
        printers.add(4, "Cellar", "0.2", "0.4")
        found = await fitted_nozzles_for(printers.db, target_model="H2D", allows=lambda _p: True)
        assert [name for name, _ in found] == ["Cellar", "Workshop"]
        assert {n.extruder_id: n.diameter for n in found[0][1]} == {0: "0.4", 1: "0.2"}

    async def test_only_printers_the_caller_may_use(self, printers):
        printers.add(1, "Attic", "0.2", "0.4")
        printers.add(2, "Workshop", "0.4", "0.4")
        found = await fitted_nozzles_for(printers.db, target_model="H2D", allows=lambda pid: pid == 2)
        assert [name for name, _ in found] == ["Workshop"]

    @pytest.mark.parametrize("model", ["H2C", "P2S", None])
    async def test_a_rack_or_a_single_nozzle_is_not_fitted(self, printers, model):
        printers.add(1, "Attic", "0.2", "0.4", model=model or "P2S")
        assert await fitted_nozzles_for(printers.db, target_model=model, allows=lambda _p: True) == []

    async def test_a_failing_lookup_is_nothing(self):
        db = MagicMock(execute=AsyncMock(side_effect=RuntimeError("db gone")))
        assert await fitted_nozzles_for(db, target_model="H2D", allows=lambda _p: True) == []


class TestSliceRoute:
    """``_run_slicer_with_fallback`` fits the map to the printer's nozzles."""

    wiring = FilamentMapRouteWiring()

    def _request(self, filaments: int = 1, **kwargs) -> SliceRequest:
        return SliceRequest(
            printer_preset=PresetRef(source="local", id="printer"),
            process_preset=PresetRef(source="local", id="process"),
            filament_presets=[PresetRef(source="local", id=f"f{i}") for i in range(filaments)],
            export_3mf=True,
            **kwargs,
        )

    async def _run(
        self,
        request,
        *,
        fitted=LEFT_02_RIGHT_04,
        flows=None,
        slice_effect=None,
        spools=None,
        printer_json=H2D_04,
        **kwargs,
    ):
        if fitted is None:
            printers = []
        elif fitted and isinstance(fitted[0], tuple):
            printers = fitted  # several printers, as (name, nozzles)
        else:
            printers = [("H2D-1", fitted)]
        lookup = AsyncMock(return_value=printers)
        flow = flows if flows is not None else AsyncMock(return_value=["High Flow", "Standard"])
        patches = (
            patch("backend.app.services.nozzle_fit.fitted_nozzles_for", new=lookup),
            patch("backend.app.services.nozzle_volume_type.auto_nozzle_volume_type", new=flow),
        )
        service, _ = await self.wiring._run(
            request,
            printer_json=printer_json,
            lookup=spools if spools is not None else AsyncMock(return_value=[]),
            slice_effect=slice_effect,
            extra_patches=patches,
            **kwargs,
        )
        return service, lookup, flow

    async def test_the_report_slices_on_the_right_nozzle(self):
        service, lookup, flow = await self._run(self._request(), target_printer_id=7)
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [2]
        assert lookup.await_args.kwargs["target_model"] == "H2D"
        assert lookup.await_args.kwargs["allows"](7) is True
        assert lookup.await_args.kwargs["allows"](8) is False
        # The flow is read for the side the slice prints from.
        assert flow.await_args.kwargs["used_extruders"] == {2}

    async def test_both_nozzles_fitting_sends_no_map(self):
        service, _, flow = await self._run(self._request(), fitted=BOTH_04)
        assert service.slice_with_profiles.await_args.kwargs.get("filament_map") is None
        assert flow.await_args.kwargs["used_extruders"] == {1}

    async def test_no_printer_to_read_sends_no_map(self):
        service, _, _ = await self._run(self._request(), fitted=None)
        assert service.slice_with_profiles.await_args.kwargs.get("filament_map") is None

    async def test_a_side_picked_by_hand_is_sent_as_given(self):
        service, lookup, _ = await self._run(self._request(filament_map=[1]))
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [1]
        lookup.assert_not_awaited()

    async def test_auto_entries_are_fitted_and_picked_ones_kept(self):
        service, _, _ = await self._run(self._request(2, filament_map=[1, 0]))
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [1, 2]

    async def test_an_auto_entry_takes_the_spool_plan(self):
        from backend.tests.unit.test_slice_filament_map import GREEN_ON_EXTERNAL

        # White and green, green loaded on the second nozzle: the spool plan
        # puts green there, and the white one stays where it was picked.
        service, _, _ = await self._run(
            self.wiring._request(filament_map=[1, 0]),
            fitted=BOTH_04,
            spools=AsyncMock(return_value=GREEN_ON_EXTERNAL),
        )
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [1, 2]

    async def test_printers_that_disagree_leave_the_map_alone(self):
        # A class pipeline or a dialog slice may print on either: no one side
        # suits both, so the queue sends the file to the one it fits.
        service, _, flow = await self._run(
            self._request(), fitted=[("H2D-A", LEFT_02_RIGHT_04), ("H2D-B", LEFT_04_RIGHT_02)]
        )
        assert service.slice_with_profiles.await_args.kwargs.get("filament_map") is None

    async def test_printers_that_agree_are_fitted(self):
        service, _, _ = await self._run(
            self._request(), fitted=[("H2D-A", LEFT_02_RIGHT_04), ("H2D-B", LEFT_02_RIGHT_04)]
        )
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [2]

    async def test_the_report_auto_left_slices_every_filament_on_the_left(self):
        # #4054: no map left OrcaSlicer to put filament 3 on the 0.4 right nozzle.
        service, _, _ = await self._run(self._request(3), fitted=LEFT_06_RIGHT_04, printer_json=X2D_06)
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [1, 1, 1]

    async def test_a_size_decided_map_is_not_retried_without_it(self):
        with pytest.raises(HTTPException):
            await self._run(
                self._request(3),
                fitted=LEFT_06_RIGHT_04,
                printer_json=X2D_06,
                slice_effect=SlicerApiServerError("unprintable area"),
            )
        calls = self.wiring.service.slice_with_profiles.await_args_list
        assert [call.kwargs.get("filament_map") for call in calls] == [[1, 1, 1]]

    async def test_a_printer_with_both_sizes_fitting_has_no_say(self):
        # One X2D decides the left; another, 0.6 on both sides, suits any map.
        service, _, _ = await self._run(
            self._request(3),
            fitted=[("X2D-A", LEFT_06_RIGHT_04), ("X2D-B", BOTH_06)],
            printer_json=X2D_06,
        )
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [1, 1, 1]

    async def test_a_manual_plate_map_onto_the_wrong_nozzle_is_fitted(self):
        from backend.tests.unit.test_slice_filament_map import _project_3mf

        service, _, flow = await self._run(
            self._request(plate=1), model_bytes=_project_3mf(mode="Manual", maps="1"), model_filename="project.3mf"
        )
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [2]
        assert flow.await_args.kwargs["used_extruders"] == {2}

    async def test_a_manual_plate_map_that_fits_is_kept_untouched(self):
        from backend.tests.unit.test_slice_filament_map import _project_3mf

        source = _project_3mf(mode="Manual", maps="2")
        service, _, flow = await self._run(self._request(plate=1), model_bytes=source, model_filename="project.3mf")
        assert "filament_map" not in service.slice_with_profiles.await_args.kwargs
        assert service.slice_with_profiles.await_args.kwargs["model_bytes"] == source
        assert flow.await_args.kwargs["used_extruders"] == {2}

    async def test_a_manual_map_on_another_plate_does_not_stop_the_fit(self):
        source = _two_plate_project(plate1=("Auto For Flush", "1"), plate2=("Manual", "1"))
        service, _, _ = await self._run(self._request(plate=1), model_bytes=source, model_filename="project.3mf")
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [2]

    async def test_all_auto_is_like_no_map(self):
        service, _, _ = await self._run(self._request(2, filament_map=[0, 0]))
        assert service.slice_with_profiles.await_args.kwargs["filament_map"] == [2, 2]

    async def test_a_refused_slice_on_the_fitted_side_is_not_retried_on_the_other(self):
        # A spool-planned map is retried without it; this one would come back
        # as the 0.2 mm nozzle the report printed through.
        with pytest.raises(HTTPException):
            await self._run(self._request(), slice_effect=SlicerApiServerError("unprintable area"))
        calls = self.wiring.service.slice_with_profiles.await_args_list
        assert [call.kwargs.get("filament_map") for call in calls] == [[2]]


def _two_plate_project(*, plate1, plate2) -> bytes:
    """A Bambu Studio 2.x project with two plates, each (mode, maps)."""
    plates = "".join(
        "<plate>"
        f'<metadata key="plater_id" value="{n}"/>'
        f'<metadata key="filament_map_mode" value="{mode}"/>'
        f'<metadata key="filament_maps" value="{maps}"/>'
        "</plate>"
        for n, (mode, maps) in ((1, plate1), (2, plate2))
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/model_settings.config", f"<config>{plates}</config>")
    return buf.getvalue()


def _h2d_3mf(
    *,
    filaments,
    nozzle_diameter=("0.4", "0.4"),
    physical=("1", "0"),
    plate=1,
    preference=None,
    stats=("Standard#1", "Standard#1"),
) -> bytes:
    """A sliced H2D 3MF: ``filaments`` are (slot, group_id, nozzle_diameter attr or None)."""
    elems = "".join(
        f'<filament id="{slot}" type="PLA" color="#FFFFFF"'
        + (f' group_id="{group}"' if group is not None else "")
        + (f' nozzle_diameter="{size}"' if size is not None else "")
        + "/>"
        for slot, group, size in filaments
    )
    slice_info = f'<config><plate><metadata key="index" value="{plate}"/>{elems}</plate></config>'
    project = {
        "nozzle_diameter": list(nozzle_diameter),
        "physical_extruder_map": list(physical),
        "extruder_nozzle_stats": list(stats),
    }
    if preference is not None:
        project["filament_nozzle_map"] = list(preference)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/slice_info.config", slice_info)
        zf.writestr("Metadata/project_settings.config", json.dumps(project))
        zf.writestr(f"Metadata/plate_{plate}.gcode", "G28\n")
    return buf.getvalue()


class TestExtruderNozzlesFrom3mf:
    def test_the_left_extruder_at_its_size(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_h2d_3mf(filaments=[(1, 0, "0.4")]))
        assert extract_extruder_nozzles_from_3mf(path, plate_id=1) == {1: 0.4}

    def test_both_extruders(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_h2d_3mf(filaments=[(1, 0, None), (2, 1, None)], nozzle_diameter=("0.4", "0.6")))
        assert extract_extruder_nozzles_from_3mf(path, plate_id=1) == {1: 0.4, 0: 0.6}

    def test_another_models_nozzle_stats_do_not_move_the_plate(self, tmp_path):
        """An H3C project sliced for an H2D keeps the H3C's one-entry stats.

        pegoto's file: filament 3 on the right (group 1), and the stale
        ["Standard#9"] read as "only extruder 0 is fitted" sent it left.
        """
        path = tmp_path / "job.3mf"
        path.write_bytes(_h2d_3mf(filaments=[(3, 1, "0.4")], stats=("Standard#9",)))
        assert extract_extruder_nozzles_from_3mf(path, plate_id=1) == {0: 0.4}
        with zipfile.ZipFile(path) as zf:
            assert extract_nozzle_mapping_from_3mf(zf, plate_id=1) == {3: 0}

    def test_the_printers_own_stats_still_shortcut(self, tmp_path):
        """One fitted extruder, one group: every filament on it, as before."""
        path = tmp_path / "job.3mf"
        path.write_bytes(_h2d_3mf(filaments=[(3, 1, "0.4")], stats=("Standard#1", "Standard#0")))
        with zipfile.ZipFile(path) as zf:
            assert extract_nozzle_mapping_from_3mf(zf, plate_id=1) == {3: 1}

    def test_without_the_slicers_placement_nothing(self, tmp_path):
        path = tmp_path / "job.3mf"
        # Only the project's preference says where it goes, which "Auto For
        # Flush" can override: no reason to hold a print.
        path.write_bytes(_h2d_3mf(filaments=[(1, None, "0.4")], preference=["0"]))
        assert extract_extruder_nozzles_from_3mf(path, plate_id=1) is None

    def test_a_single_nozzle_file_is_nothing(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(_h2d_3mf(filaments=[(1, 0, "0.4")], nozzle_diameter=("0.4",), physical=("0",)))
        assert extract_extruder_nozzles_from_3mf(path, plate_id=1) is None

    def test_an_unreadable_file_is_nothing(self, tmp_path):
        path = tmp_path / "job.3mf"
        path.write_bytes(b"not a zip")
        assert extract_extruder_nozzles_from_3mf(path) is None

    def test_the_queue_reads_it_once_per_file_version(self, tmp_path, monkeypatch):
        from backend.app.services import print_scheduler

        path = tmp_path / "job.3mf"
        path.write_bytes(_h2d_3mf(filaments=[(1, 0, "0.4")]))
        calls = []
        real = print_scheduler.extract_slice_nozzle_requirements_from_3mf
        monkeypatch.setattr(
            print_scheduler,
            "extract_slice_nozzle_requirements_from_3mf",
            lambda p, plate_id=None: calls.append(p) or real(p, plate_id),
        )
        library_file = SimpleNamespace(file_path=str(path))
        expected = SliceNozzleRequirements(extruders={1: NozzleRequirement(0.4, None)})
        assert _file_slice_requirements(None, library_file, None) == expected
        assert _file_slice_requirements(None, library_file, None) == expected
        assert len(calls) == 1
        assert _file_slice_requirements(None, None, None) is None


def _state(left: str, right: str, rack=None):
    return SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter=right), SimpleNamespace(nozzle_diameter=left)],
        nozzle_rack=rack or [],
    )


class TestStartGuardPerSide:
    def test_the_report_is_a_mismatch_on_the_left(self):
        needed = {1: NozzleRequirement(0.4, None)}
        assert _extruder_misses(_state("0.2", "0.4"), needed) == [(1, 0.4, 0.2, None, None)]
        message = _extruder_mismatch_message(_state("0.2", "0.4"), needed)
        assert "the left nozzle for 0.4mm" in message
        assert "0.2mm on the left" in message

    def test_the_side_with_the_size_passes(self):
        assert _extruder_mismatch_message(_state("0.2", "0.4"), {0: NozzleRequirement(0.4, None)}) is None

    @pytest.mark.parametrize(
        ("state", "needed"),
        [
            (None, {1: NozzleRequirement(0.4, None)}),
            (_state("0.2", "0.4"), None),
            (_state("", "0.4"), {1: NozzleRequirement(0.4, None)}),  # the printer does not say
        ],
    )
    def test_unknown_is_never_a_mismatch(self, state, needed):
        assert _extruder_mismatch_message(state, needed) is None

    def test_a_rack_fetches_its_nozzle(self):
        rack = [{"id": 16, "diameter": "0.4", "serial_number": "SN16", "max_temp": 300}]
        assert _extruder_misses(_state("0.2", "0.4", rack), {1: NozzleRequirement(0.4, None)}) == []

    def test_the_any_model_pick_skips_the_printer(self):
        assert (
            _wrong_nozzle_label(
                "H2D-1",
                _state("0.2", "0.4"),
                0.4,
                SliceNozzleRequirements(extruders={1: NozzleRequirement(0.4, None)}),
            )
            == "H2D-1 (left 0.2mm)"
        )
        assert (
            _wrong_nozzle_label(
                "H2D-1",
                _state("0.2", "0.4"),
                0.4,
                SliceNozzleRequirements(extruders={0: NozzleRequirement(0.4, None)}),
            )
            is None
        )
        assert _wrong_nozzle_label("H2D-1", _state("0.2", "0.4"), 0.4) is None
        assert (
            describe_extruder_nozzles({0: NozzleRequirement(0.4, None), 1: NozzleRequirement(0.4, None)})
            == "left 0.4mm, right 0.4mm"
        )


# --- The start guard inside _start_print -------------------------------------

from backend.tests.unit.test_scheduler_nozzle_mismatch import _run_start_print, archive_case  # noqa: E402, F401


async def _start(archive_case, left: str, right: str, slot_group: int):
    from backend.app.models.print_queue import PrintQueueItem

    ctx = await archive_case(sliced_nozzle=0.4)
    # group 0 is slicer extruder 1, the left nozzle; group 1 the right one.
    ctx.archive_abs.write_bytes(_h2d_3mf(filaments=[(1, slot_group, "0.4")]))
    await _run_start_print(ctx, installed_nozzles=[right, left])
    async with ctx.session_maker() as db:
        return ctx, await db.get(PrintQueueItem, ctx.queue_item_id)


async def test_start_print_refuses_the_left_0_2_nozzle_for_a_0_4_file(archive_case):
    ctx, item = await _start(archive_case, "0.2", "0.4", slot_group=0)
    assert item.status == "failed"
    assert "left nozzle for 0.4mm" in item.error_message
    ctx.upload.assert_not_called()
    ctx.start_print.assert_not_called()


async def test_start_print_takes_the_file_that_prints_on_the_right(archive_case):
    ctx, item = await _start(archive_case, "0.2", "0.4", slot_group=1)
    assert item.status != "failed"
    ctx.start_print.assert_called_once()


# --- Pipelines keep the side per filament ------------------------------------


def _pipeline(filament_map_json, filaments=2):
    from backend.app.models.slicer_pipeline import SlicerPipeline

    return SlicerPipeline(
        name="p",
        printer_preset_source="local",
        printer_preset_id="1",
        process_preset_source="local",
        process_preset_id="2",
        filament_presets_json=json.dumps([{"source": "local", "id": str(i)} for i in range(filaments)]),
        filament_map_json=filament_map_json,
        bed_type=None,
    )


class TestPipelineRunsWithItsSides:
    def test_its_run_slices_with_the_saved_sides(self):
        from backend.app.api.routes.pipeline_runs import _slice_request_from_pipeline

        assert _slice_request_from_pipeline(_pipeline("[2, 0]")).filament_map == [2, 0]

    @pytest.mark.parametrize("stored", [None, "[2]", "[3, 1]", "not json", '{"a": 1}', "[true, 1]"])
    def test_nothing_or_a_stale_value_lets_bambuddy_pick(self, stored):
        from backend.app.api.routes.pipeline_runs import _slice_request_from_pipeline

        assert _slice_request_from_pipeline(_pipeline(stored)).filament_map is None


# --- The "Any H2D" pick ------------------------------------------------------


@pytest.fixture
async def h2d_farm():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import backend.app.models  # noqa: F401 - populate Base.metadata
    from backend.app.core.database import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        db.add_all(
            [
                Printer(
                    id=pid,
                    name=f"H2D-{pid}",
                    serial_number=f"H2D000{pid}",
                    ip_address=f"192.0.2.{pid}",
                    access_code="x",
                    model="H2D",
                    nozzle_count=2,
                    is_active=True,
                    runtime_seconds=pid * 3600,
                )
                for pid in (1, 2)
            ]
        )
        await db.commit()
    try:
        yield SimpleNamespace(session_maker=session_maker)
    finally:
        await engine.dispose()


async def _pick(farm, states, **kwargs):
    from backend.app.services.print_scheduler import PrintScheduler

    scheduler = PrintScheduler()
    with (
        patch("backend.app.services.print_scheduler.printer_manager.get_status", lambda pid: states.get(pid)),
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", lambda pid: True),
        patch.object(scheduler, "_is_printer_idle", lambda pid, *_a, **_k: True),
    ):
        async with farm.session_maker() as db:
            return await scheduler._find_idle_printer_for_model(db, "H2D", set(), **kwargs)


class TestAnyH2dPick:
    async def test_the_printer_with_the_size_on_the_files_side_is_picked(self, h2d_farm):
        states = {1: _state("0.2", "0.4"), 2: _state("0.4", "0.2")}
        left = SliceNozzleRequirements(extruders={1: NozzleRequirement(0.4, None)})
        right = SliceNozzleRequirements(extruders={0: NozzleRequirement(0.4, None)})
        assert await _pick(h2d_farm, states, sliced_nozzle=0.4, requirements=left) == (2, None)
        assert await _pick(h2d_farm, states, sliced_nozzle=0.4, requirements=right) == (1, None)

    async def test_none_fits_names_the_side(self, h2d_farm):
        states = {1: _state("0.2", "0.4"), 2: _state("0.2", "0.4")}
        left = SliceNozzleRequirements(extruders={1: NozzleRequirement(0.4, None)})
        assert await _pick(h2d_farm, states, sliced_nozzle=0.4, requirements=left) == (
            None,
            "No H2D has the nozzles the file prints with (left 0.4mm): H2D-1 (left 0.2mm), H2D-2 (left 0.2mm)",
        )

    def test_a_queued_file_carries_its_sides(self, tmp_path):
        from backend.app.services.print_scheduler import _candidates_for

        path = tmp_path / "job.3mf"
        path.write_bytes(_h2d_3mf(filaments=[(1, 0, "0.4")]))
        item = SimpleNamespace(
            variants=[],
            archive=None,
            archive_id=None,
            library_file=SimpleNamespace(file_path=str(path), file_metadata={"nozzle_diameter": 0.4}),
            library_file_id=2,
            target_model="H2D",
            extra_models=[],
            required_filament_types=None,
            filament_overrides=None,
            plate_id=None,
        )
        assert [
            {eid: requirement.diameter for eid, requirement in c.requirements.extruders.items()}
            for c in _candidates_for(item)
        ] == [{1: 0.4}]


class TestPlateFilamentMap:
    def test_reads_the_manual_map_of_the_plate(self):
        from backend.app.services.slicer_3mf_convert import PLATE_NOT_FOUND, plate_filament_map

        source = _two_plate_project(plate1=("Auto For Flush", "1 1"), plate2=("Manual", "2 1"))
        assert plate_filament_map(source, 2) == [2, 1]
        assert plate_filament_map(source, 1) is None
        assert plate_filament_map(source, 3) is PLATE_NOT_FOUND
        assert plate_filament_map(b"not a zip", 1) is PLATE_NOT_FOUND
        bad = _two_plate_project(plate1=("Manual", "1 x"), plate2=("Manual", "3"))
        assert plate_filament_map(bad, 1) is PLATE_NOT_FOUND
        assert plate_filament_map(bad, 2) is PLATE_NOT_FOUND


# --- The H2C: its carriage is read as its rack -------------------------------

H2C_04 = json.dumps({"name": "Bambu Lab H2C 0.4 nozzle", "inherits": "Bambu Lab H2C 0.4 nozzle"})


def _h2c(left=("HH01", "0.4"), carriage=("HH01", "0.4"), docks=(("HH01", "0.4"), ("HH01", "0.4")), connected=True):
    """H2C state: the fixed left hotend (id 1), the carriage (id 0) and docks 16+."""
    rack = [
        {"id": 0, "type": carriage[0], "diameter": carriage[1], "serial_number": "SN0", "max_temp": 320},
        {"id": 1, "type": left[0], "diameter": left[1], "serial_number": "N/A", "max_temp": 0},
    ]
    rack += [
        {"id": 16 + i, "type": t, "diameter": d, "serial_number": f"SN{16 + i}", "max_temp": 320}
        for i, (t, d) in enumerate(docks)
    ]
    return SimpleNamespace(
        connected=connected,
        nozzles=[
            SimpleNamespace(nozzle_type=carriage[0], nozzle_diameter=carriage[1]),
            SimpleNamespace(nozzle_type=left[0], nozzle_diameter=left[1]),
        ],
        nozzle_rack=rack,
    )


class TestH2cFlow:
    def test_all_high_flow_reads_high_flow_on_both(self):
        from backend.app.services.nozzle_volume_type import flow_nozzles

        assert plan_nozzle_volume_type(H2C_04, flow_nozzles(_h2c(), 2, H2C_04, "H2C"), None, "H2C") == [
            "High Flow",
            "High Flow",
        ]

    def test_a_mixed_rack_at_the_size_says_nothing_for_the_carriage(self):
        from backend.app.services.nozzle_volume_type import flow_nozzles

        status = _h2c(docks=(("HH01", "0.4"), ("HS01", "0.4")))
        assert plan_nozzle_volume_type(H2C_04, flow_nozzles(status, 2, H2C_04, "H2C"), None, "H2C") is None

    def test_other_sizes_in_the_rack_do_not_count(self):
        from backend.app.services.nozzle_volume_type import flow_nozzles

        status = _h2c(docks=(("HH01", "0.4"), ("HS01", "0.6")))
        assert plan_nozzle_volume_type(H2C_04, flow_nozzles(status, 2, H2C_04, "H2C"), None, "H2C") == [
            "High Flow",
            "High Flow",
        ]

    def test_a_parked_carriage_is_read_from_the_dock(self):
        from backend.app.services.nozzle_volume_type import rack_flow, rack_nozzles

        status = _h2c(carriage=("HS01", "0.4"))
        status.nozzle_rack[0].update(serial_number="N/A", max_temp=0)  # carriage empty, stale values
        assert rack_flow(rack_nozzles(status), "0.4") == "High Flow"

    def test_a_rack_whose_only_nozzle_is_on_the_carriage(self):
        from backend.app.services.nozzle_volume_type import rack_flow, rack_nozzles

        status = _h2c(docks=())
        assert rack_flow(rack_nozzles(status), "0.4") == "High Flow"

    async def test_the_slice_route_needs_both_h2c_nozzles(self):
        # The dialog asks both; the route must too, or a mixed rack slices High
        # Flow on the left while the dialog showed Standard.
        wiring = TestSliceRoute()
        service, _, flow = await wiring._run(wiring._request(), fitted=None, printer_json=H2C_04)
        assert flow.await_args.kwargs["used_extruders"] is None

    async def test_the_backend_default_reads_the_h2c(self, monkeypatch):
        from backend.app.services import nozzle_volume_type as nvt

        monkeypatch.setattr(nvt.printer_manager, "get_status", lambda pid: _h2c())
        db = MagicMock()
        row = Printer(id=1, name="H2C-1", model="H2C", nozzle_count=2, is_active=True)

        async def execute(query):
            return MagicMock(scalars=lambda: MagicMock(all=lambda: [row]))

        db.execute = execute
        flows = await nvt.auto_nozzle_volume_type(db, target_model="H2C", printer_json=H2C_04, allows=lambda _p: True)
        assert flows == ["High Flow", "High Flow"]
