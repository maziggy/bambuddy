"""A slicer's H2C rack pick becomes the queue job's rack choice (#4165).

BambuStudio sends the physical nozzle per filament slot (`nozzle_mapping`).
The print dialog reads and edits the rack position per filament group
(`nozzle_rack_choice`), and the dispatch only checks that one against the
live rack when no `nozzle_mapping` is stored. A virtual-printer job kept the
slicer's mapping only, so the dialog showed the first suitable hotend (R1)
for a job sliced for R3, and a change made there was ignored.
"""

import json
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.bambu_mqtt import rack_choice_from_nozzle_mapping, resolve_rack_plan_mapping
from backend.app.services.virtual_printer.manager import VirtualPrinterInstance
from backend.app.utils.threemf_tools import extract_rack_plan_from_3mf

# Slot 1 -> group 2 (rack), slot 2 -> group 0 (fixed hotend), slot 3 -> group 1 (rack).
FILAMENTS = {1: 2, 2: 0, 3: 1}
NOZZLES = {0: 1, 1: 2, 2: 2}
# Measured on an H2C: this plate picking R1 and R3 sends 16, 1, 18.
WIRE_R1_R3 = [16, 1, 18] + [-1] * 29


def _write_rack_3mf(path, filaments=None):
    """A 3MF in the shape BambuStudio writes for a nozzle-rack machine."""
    filaments = filaments or FILAMENTS
    elems = "".join(
        f'<filament id="{slot}" group_id="{group}" color="#FFFFFF" nozzle_diameter="0.40" volume_type="High Flow"/>'
        for slot, group in filaments.items()
    )
    elems += "".join(f'<nozzle id="{group}" extruder_id="{ext}"/>' for group, ext in NOZZLES.items())
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps(
                {
                    "physical_extruder_map": ["1", "0"],
                    "extruder_max_nozzle_count": ["1", "6"],
                    "extruder_nozzle_stats": ["High Flow#1", "High Flow#6"],
                }
            ),
        )
        zf.writestr(
            "Metadata/slice_info.config",
            f'<config><plate><metadata key="index" value="1"/>{elems}</plate></config>',
        )
    return path


@pytest.fixture
def plan(tmp_path):
    return extract_rack_plan_from_3mf(_write_rack_3mf(tmp_path / "plate.3mf"), plate_id=1)


class TestRackChoiceFromNozzleMapping:
    def test_reads_the_position_of_each_rack_group(self, plan):
        assert rack_choice_from_nozzle_mapping(plan.slot_groups, plan.group_dicts(), WIRE_R1_R3) == {2: 1, 1: 3}

    def test_the_choice_sends_the_slicer_s_wire_again(self, plan):
        choice = rack_choice_from_nozzle_mapping(plan.slot_groups, plan.group_dicts(), WIRE_R1_R3)
        rack = [{"id": 15 + p, "diameter": "0.4", "type": "HH01", "filament_color": ""} for p in range(1, 7)]
        wire, error = resolve_rack_plan_mapping(plan.slot_groups, plan.group_dicts(), choice, rack)
        assert error is None
        assert wire == WIRE_R1_R3

    @pytest.mark.parametrize(
        "wire",
        [
            [16, 1, 1],  # a rack group sent to the fixed hotend
            [16, 1],  # too short to name the last rack group
            [16, 1, 22],  # past the last rack position
            [16, 1, True],
            [16, 1, None],
            "[16, 1, 18]",
        ],
    )
    def test_a_wire_it_cannot_read_gives_no_choice(self, plan, wire):
        assert rack_choice_from_nozzle_mapping(plan.slot_groups, plan.group_dicts(), wire) is None

    def test_one_group_on_two_positions_gives_no_choice(self, tmp_path):
        two_slots = extract_rack_plan_from_3mf(_write_rack_3mf(tmp_path / "two.3mf", {1: 1, 2: 0, 3: 1}), plate_id=1)
        assert rack_choice_from_nozzle_mapping(two_slots.slot_groups, two_slots.group_dicts(), [16, 1, 18]) is None
        assert rack_choice_from_nozzle_mapping(two_slots.slot_groups, two_slots.group_dicts(), [18, 1, 18]) == {1: 3}

    def test_a_rack_group_with_no_slot_gives_no_choice(self, plan):
        groups = {**plan.group_dicts(), 3: {"on_rack": True, "nozzle_diameter": "0.40", "volume_type": "High Flow"}}
        assert rack_choice_from_nozzle_mapping(plan.slot_groups, groups, WIRE_R1_R3) is None

    def test_a_plate_without_rack_groups_gives_no_choice(self):
        groups = {0: {"on_rack": False}}
        assert rack_choice_from_nozzle_mapping([0], groups, [1]) is None


@pytest.fixture(autouse=True)
def _fake_file_manager_store():
    """The File Manager store has its own tests; here it stands in with file id 1."""
    stored = MagicMock(id=1, filename="upload.3mf", folder_id=None)
    with (
        patch(
            "backend.app.services.virtual_printer.library_store.store_upload",
            AsyncMock(return_value=(stored, False)),
        ),
        patch(
            "backend.app.services.virtual_printer.library_store.upload_settings",
            AsyncMock(return_value=(None, False)),
        ),
    ):
        yield


def _vp(tmp_path, session_factory, *, model="O1C2", target_printer_id=7):
    return VirtualPrinterInstance(
        target_printer_id=target_printer_id,
        vp_id=41,
        name="H2CRack4165",
        mode="queue",
        model=model,
        access_code="12345678",
        serial_suffix="391800041",
        base_dir=tmp_path,
        session_factory=session_factory,
    )


def _mock_session():
    added = []
    db = AsyncMock()
    db.add = MagicMock(side_effect=lambda item: (added.append(item), setattr(item, "id", 500 + len(added)))[0])
    db.commit = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx), added


class TestVirtualPrinterIntake:
    async def _queue(self, tmp_path, file_path, wire, **vp_kwargs):
        factory, added = _mock_session()
        inst = _vp(tmp_path, factory, **vp_kwargs)
        await inst.on_print_command(file_path.name, {"command": "project_file", "nozzle_mapping": wire})
        with patch("backend.app.api.routes.settings.get_setting", new_callable=AsyncMock, return_value=None):
            await inst._add_to_print_queue(file_path, "192.168.1.100")
        assert len(added) == 1
        return inst, added[0]

    @pytest.mark.asyncio
    async def test_the_slicer_s_pick_is_stored_as_the_rack_choice(self, tmp_path):
        file_path = _write_rack_3mf(tmp_path / "cube.gcode.3mf")
        inst, item = await self._queue(tmp_path, file_path, WIRE_R1_R3)
        assert json.loads(item.nozzle_rack_choice) == {"2": 1, "1": 3}
        assert item.nozzle_mapping is None
        # Kept for a slicer update that arrives late.
        assert set(inst._recent_queue_item_rack_plans[file_path.name]) == {item.id}

    @pytest.mark.asyncio
    async def test_a_pick_it_cannot_read_is_kept_as_it_came(self, tmp_path):
        file_path = _write_rack_3mf(tmp_path / "cube.gcode.3mf")
        _, item = await self._queue(tmp_path, file_path, [16, 1, 1])
        assert json.loads(item.nozzle_mapping) == [16, 1, 1]
        assert item.nozzle_rack_choice is None

    @pytest.mark.asyncio
    async def test_a_model_without_a_rack_keeps_the_slicer_s_mapping(self, tmp_path):
        file_path = _write_rack_3mf(tmp_path / "cube.gcode.3mf")
        inst, item = await self._queue(tmp_path, file_path, [0, 1, 0], model="O1D")
        assert json.loads(item.nozzle_mapping) == [0, 1, 0]
        assert item.nozzle_rack_choice is None
        assert inst._recent_queue_item_rack_plans[file_path.name] == {}

    @pytest.mark.asyncio
    async def test_a_vp_for_any_h2c_still_leaves_the_pick_to_the_dispatch(self, tmp_path):
        file_path = _write_rack_3mf(tmp_path / "cube.gcode.3mf")
        inst, item = await self._queue(tmp_path, file_path, WIRE_R1_R3, target_printer_id=None)
        assert item.nozzle_mapping is None
        assert item.nozzle_rack_choice is None
        assert inst._recent_queue_item_rack_plans[file_path.name] == {}
