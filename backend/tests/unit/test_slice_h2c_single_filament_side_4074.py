"""An H2C slice of one filament goes to the side that has it loaded (#4074).

Without a map the slicer prints every filament from extruder 1, the H2C's
fixed left nozzle, so PETG loaded only on the rack side (right) was sliced
for the left and printed through the wrong nozzle. The single-filament side
of #3814 now covers the H2C. Several filaments are still not spread there:
each one on the rack side would take its own rack hotend, which the print
command cannot name.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.schemas.slicer import PresetRef, SliceRequest
from backend.app.services.filament_map import auto_filament_map, auto_loaded_side
from backend.tests.unit.test_slice_nozzle_side_3814 import TestSliceRoute as NozzleSideRoute

pytestmark = pytest.mark.unit

H2C_04 = json.dumps(
    {
        "name": "Bambu Lab H2C 0.4 nozzle",
        "printer_model": "Bambu Lab H2C",
        "nozzle_diameter": ["0.4", "0.4"],
        "physical_extruder_map": ["1", "0"],
    }
)
PETG_WHITE = json.dumps({"name": "Bambu PETG Basic", "filament_type": ["PETG"], "filament_colour": ["#FFFFFF"]})
PLA_GREEN = json.dumps({"name": "Bambu PLA Basic", "filament_type": ["PLA"], "filament_colour": ["#00AE42"]})
# MQTT extruder 0 is the right (rack) side, slicer extruder 2; 1 the left, extruder 1.
PETG_ON_RIGHT = [{"type": "PETG", "color": "#FFFFFFFF", "extruder_id": 0}]
PETG_ON_LEFT = [{"type": "PETG", "color": "#FFFFFFFF", "extruder_id": 1}]
GREEN_ON_LEFT = [{"type": "PLA", "color": "#00AE42FF", "extruder_id": 1}]


def _loaded(spools):
    return patch(
        "backend.app.services.loaded_filaments.loaded_filaments",
        new=AsyncMock(return_value=spools),
    )


class TestPlanners:
    async def test_the_report_one_filament_on_the_rack_side_goes_right(self):
        with _loaded(PETG_ON_RIGHT):
            side = await auto_loaded_side(
                None, target_model="H2C", printer_json=H2C_04, filament_jsons=[PETG_WHITE], allows=lambda _p: True
            )
        assert side == 2

    async def test_on_the_fixed_left_nozzle_it_stays_left(self):
        with _loaded(PETG_ON_LEFT):
            side = await auto_loaded_side(
                None, target_model="H2C", printer_json=H2C_04, filament_jsons=[PETG_WHITE], allows=lambda _p: True
            )
        assert side == 1

    async def test_several_filaments_are_still_not_spread_on_the_h2c(self):
        with _loaded(PETG_ON_RIGHT + GREEN_ON_LEFT):
            planned = await auto_filament_map(
                None,
                target_model="H2C",
                printer_json=H2C_04,
                filament_jsons=[PETG_WHITE, PLA_GREEN],
                allows=lambda _p: True,
            )
        assert planned is None


# The route harness names its filament profiles "Test PLA <id>", coloured by the request.
WHITE_PLA_ON_RIGHT = [{"type": "PLA", "color": "#FFFFFFFF", "extruder_id": 0}]
WHITE_PLA_ON_LEFT = [{"type": "PLA", "color": "#FFFFFFFF", "extruder_id": 1}]


class TestSliceRoute:
    """The slice route sends the H2C's one filament to its loaded side."""

    route = NozzleSideRoute()

    def _request(self, presets: int = 1, **kwargs) -> SliceRequest:
        return SliceRequest(
            printer_preset=PresetRef(source="local", id="printer"),
            process_preset=PresetRef(source="local", id="process"),
            filament_presets=[PresetRef(source="local", id=f"f{i}") for i in range(presets)],
            filament_colours=["#FFFFFF", "#00AE42"][:presets],
            export_3mf=True,
            **kwargs,
        )

    async def _sent(self, request, spools):
        # A rack machine reports no fitted sizes (fitted_nozzles_for gives []).
        service, _, _ = await self.route._run(
            request, fitted=None, printer_json=H2C_04, spools=AsyncMock(return_value=spools)
        )
        return service.slice_with_profiles.await_args.kwargs

    async def test_the_report_one_filament_on_the_right_is_sliced_for_the_right(self):
        sent = await self._sent(self._request(), WHITE_PLA_ON_RIGHT)
        assert sent["filament_map"] == [2]

    async def test_on_the_left_the_slice_keeps_the_default(self):
        sent = await self._sent(self._request(), WHITE_PLA_ON_LEFT)
        assert sent.get("filament_map") is None

    async def test_loaded_on_both_sides_keeps_the_default(self):
        sent = await self._sent(self._request(), WHITE_PLA_ON_RIGHT + WHITE_PLA_ON_LEFT)
        assert sent.get("filament_map") is None
