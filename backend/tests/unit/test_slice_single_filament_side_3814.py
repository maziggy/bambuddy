"""A single filament goes to the nozzle that has it loaded (#3814 follow-up).

With two 0.4 mm nozzles on an H2D the sizes no longer decide the side, and
the spool plan (#3270) only spreads several colours. A one-filament slice
therefore kept the slicer's default, extruder 1, the left nozzle, while the
reporter's AMS feeds the right one, and the job waited for filament on the
left. A MakerWorld plate whose designer mapped it to the left did the same.
Now, when the sizes leave the side open, the side that has the filament
loaded decides.
"""

import io
import json
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.schemas.slicer import PresetRef, SliceRequest
from backend.app.services.filament_map import loaded_side
from backend.app.services.nozzle_fit import side_open
from backend.tests.unit.test_slice_filament_map import DUAL_PRINTER, GREEN, WHITE, _project_3mf
from backend.tests.unit.test_slice_nozzle_side_3814 import (
    BOTH_04,
    H2D_04,
    LEFT_02_RIGHT_04,
    LEFT_04_RIGHT_02,
    TestSliceRoute as NozzleSideRoute,
)

pytestmark = pytest.mark.unit

# MQTT extruder 0 is the right nozzle (slicer extruder 2), 1 the left (extruder 1).
ASA_WHITE = json.dumps({"name": "Generic ASA White", "filament_type": ["ASA"], "filament_colour": ["#FFFFFF"]})
ASA_WHITE_RIGHT = [{"type": "ASA", "color": "#FFFFFFFF", "extruder_id": 0}]
ASA_WHITE_LEFT = [{"type": "ASA", "color": "#FFFFFFFF", "extruder_id": 1}]
WHITE_ON_RIGHT = [{"type": "PLA", "color": "#FFFFFFFF", "extruder_id": 0}]
WHITE_ON_LEFT = [{"type": "PLA", "color": "#FFFFFFFF", "extruder_id": 1}]


class TestLoadedSide:
    def test_the_report_the_filament_is_loaded_on_the_right(self):
        assert loaded_side(DUAL_PRINTER, [ASA_WHITE], ASA_WHITE_RIGHT) == 2

    def test_loaded_on_the_left(self):
        assert loaded_side(DUAL_PRINTER, [ASA_WHITE], ASA_WHITE_LEFT) == 1

    def test_loaded_on_both_sides_decides_nothing(self):
        assert loaded_side(DUAL_PRINTER, [ASA_WHITE], ASA_WHITE_RIGHT + ASA_WHITE_LEFT) is None

    def test_not_loaded_anywhere_decides_nothing(self):
        assert loaded_side(DUAL_PRINTER, [ASA_WHITE], WHITE_ON_RIGHT) is None

    def test_another_colour_of_the_material_does_not_count(self):
        black = [{"type": "ASA", "color": "#000000FF", "extruder_id": 0}]
        assert loaded_side(DUAL_PRINTER, [ASA_WHITE], black) is None

    def test_a_spool_on_an_unknown_extruder_is_a_doubt(self):
        unknown = [*ASA_WHITE_RIGHT, {"type": "ASA", "color": "#FFFFFFFF", "extruder_id": None}]
        assert loaded_side(DUAL_PRINTER, [ASA_WHITE], unknown) is None

    def test_several_filaments_are_left_to_the_spool_plan(self):
        assert loaded_side(DUAL_PRINTER, [WHITE, GREEN], WHITE_ON_RIGHT) is None

    def test_one_used_slot_of_several_is_a_single_filament(self):
        assert loaded_side(DUAL_PRINTER, [GREEN, WHITE], WHITE_ON_RIGHT, used_slots={2}) == 2

    def test_a_single_nozzle_profile_has_no_side(self):
        single = json.dumps({"name": "Bambu Lab X1 Carbon 0.4 nozzle", "nozzle_diameter": ["0.4"]})
        assert loaded_side(single, [ASA_WHITE], ASA_WHITE_RIGHT) is None

    def test_a_filament_without_a_colour_decides_nothing(self):
        plain = json.dumps({"name": "Generic ASA", "filament_type": ["ASA"]})
        assert loaded_side(DUAL_PRINTER, [plain], ASA_WHITE_RIGHT) is None


class TestSideOpen:
    def test_equal_sizes_leave_both_sides_open(self):
        assert side_open(H2D_04, [("H2D", BOTH_04)], 1) is True
        assert side_open(H2D_04, [("H2D", BOTH_04)], 2) is True

    def test_a_side_of_another_size_is_closed(self):
        assert side_open(H2D_04, [("H2D", LEFT_02_RIGHT_04)], 1) is False
        assert side_open(H2D_04, [("H2D", LEFT_02_RIGHT_04)], 2) is True

    def test_one_printer_of_another_size_closes_it(self):
        assert side_open(H2D_04, [("A", BOTH_04), ("B", LEFT_04_RIGHT_02)], 2) is False

    def test_no_sizes_known_leaves_it_open(self):
        assert side_open(H2D_04, [], 1) is True


class TestSliceRoute:
    """``_run_slicer_with_fallback`` sends the side the filament is loaded on."""

    route = NozzleSideRoute()

    def _request(self, **kwargs) -> SliceRequest:
        return SliceRequest(
            printer_preset=PresetRef(source="local", id="printer"),
            process_preset=PresetRef(source="local", id="process"),
            filament_presets=[PresetRef(source="local", id="white")],
            filament_colours=["#FFFFFF"],
            export_3mf=True,
            **kwargs,
        )

    async def _map(self, request, *, spools, fitted=BOTH_04, **kwargs):
        service, _, flow = await self.route._run(
            request, fitted=fitted, spools=AsyncMock(return_value=spools), **kwargs
        )
        return service.slice_with_profiles.await_args.kwargs, flow

    async def test_the_report_auto_goes_to_the_right_nozzle(self):
        sent, flow = await self._map(self._request(), spools=WHITE_ON_RIGHT)
        assert sent["filament_map"] == [2]
        assert flow.await_args.kwargs["used_extruders"] == {2}

    async def test_an_auto_entry_from_the_dialog_too(self):
        sent, _ = await self._map(self._request(filament_map=[0]), spools=WHITE_ON_RIGHT)
        assert sent["filament_map"] == [2]

    async def test_loaded_on_the_left_keeps_the_default(self):
        sent, _ = await self._map(self._request(), spools=WHITE_ON_LEFT)
        assert sent.get("filament_map") is None

    async def test_loaded_on_both_sides_keeps_the_default(self):
        sent, _ = await self._map(self._request(), spools=WHITE_ON_RIGHT + WHITE_ON_LEFT)
        assert sent.get("filament_map") is None

    async def test_not_loaded_keeps_the_default(self):
        sent, _ = await self._map(self._request(), spools=[])
        assert sent.get("filament_map") is None

    async def test_a_side_picked_by_hand_stays(self):
        sent, _ = await self._map(self._request(filament_map=[1]), spools=WHITE_ON_RIGHT)
        assert sent["filament_map"] == [1]

    async def test_the_sizes_come_first(self):
        # 0.4 on the left, 0.2 on the right: the right has the spool, but the
        # wrong nozzle, so the filament stays on the left, sent as such
        # since the slicer left to itself may pick the right (#4054).
        sent, _ = await self._map(self._request(), spools=WHITE_ON_RIGHT, fitted=LEFT_04_RIGHT_02)
        assert sent["filament_map"] == [1]

    async def test_the_report_a_designers_left_map_moves_to_the_loaded_side(self):
        sent, _ = await self._map(
            self._request(plate=1),
            spools=WHITE_ON_RIGHT,
            model_bytes=_project_3mf(mode="Manual", maps="1"),
            model_filename="project.3mf",
        )
        assert sent["filament_map"] == [2]

    async def test_a_designers_map_onto_the_loaded_side_is_kept_untouched(self):
        source = _project_3mf(mode="Manual", maps="2")
        sent, _ = await self._map(
            self._request(plate=1), spools=WHITE_ON_RIGHT, model_bytes=source, model_filename="project.3mf"
        )
        assert "filament_map" not in sent
        assert sent["model_bytes"] == source

    async def test_a_side_picked_by_hand_stays_beside_an_unused_slot(self):
        # The plate prints slot 1 only; its side was picked in the dialog, so
        # the spool on the right does not move it.
        from backend.app.services import slicer_3mf_convert

        source = io.BytesIO()
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("3D/3dmodel.model", "<model/>")
        request = SliceRequest(
            printer_preset=PresetRef(source="local", id="printer"),
            process_preset=PresetRef(source="local", id="process"),
            filament_presets=[PresetRef(source="local", id="white"), PresetRef(source="local", id="green")],
            filament_colours=["#FFFFFF", "#00AE42"],
            export_3mf=True,
            plate=1,
            filament_map=[1, 0],
        )
        with patch.object(slicer_3mf_convert, "plate_used_slots", return_value={1}):
            sent, _ = await self._map(
                request, spools=WHITE_ON_RIGHT, model_bytes=source.getvalue(), model_filename="project.3mf"
            )
        assert sent["filament_map"][0] == 1
