"""Auto AMS mapping on a printer with a hotend rack (#3883).

On an H3C every AMS 3H slot is extruder 0, but slot k feeds hotend k of the
rack and no other, and the rack holds hotends of different sizes and flows. The
matcher only filtered by extruder, so a file sliced for the 0.6 High Flow
hotend at position 4 went to slot 1, a 0.4, once slot 4's colour no longer
matched the file: same type, first tray. The printer failed the job.

The file names the hotend each filament was sliced for as its ``group_id``,
the 0-based rack position. The printer only accepts the filament from that
position's slot: another slot is refused (HMS 0502-4014, #3886) or stalls at
the purge chute (#3898), even when its hotend is the same size and flow. So the
matcher keeps only that slot, while its hotend is still the size and flow the
file names, with no fallback, and the job is held naming the hotend. A file
that names no hotend and a hotend the printer has not reported are matched as
before, and so is every printer without a rack.
"""

from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.filament_requirements import extract_filament_requirements
from backend.app.services.print_scheduler import PrintScheduler, _describe_filament
from backend.app.services.queue_todo import todo_filament_from_requirement
from backend.app.services.slot_nozzle import (
    RackHotend,
    rack_hotend_fits,
    rack_hotend_nozzle,
    volume_type_flow,
)
from backend.app.utils.threemf_tools import SlicedHotend, extract_rack_nozzles_from_3mf

# The AMS 3H is unit 32; its slots 1-9 are global trays 28-36.
SLOT_1 = 28
SLOT_3 = 30
SLOT_4 = 31
SLOT_9 = 36

# The report's archive: Polymaker PETG, sliced for hotend 4 (position 3), the
# 0.6 High Flow.
PETG_06_HF = {
    "slot_id": 1,
    "type": "PETG",
    "color": "#61C680",
    "tray_info_idx": "Pb452a8e",
    "rack_position": 3,
    "nozzle_diameter": "0.60",
    "volume_type": "High Flow",
}


def _hotend(nozzle_id, diameter, flow, addr_id=None):
    return {"id": nozzle_id, "diameter": diameter, "type": flow, "addr_id": addr_id}


# Hotend 1 (0.4) is on the toolhead: id 0, its position in addr_id. Hotend 4
# (rack id 19) is the 0.6 High Flow.
H3C_RACK = [
    _hotend(0, "0.4", "HS01", addr_id=0),
    _hotend(17, "0.4", "HS01"),
    _hotend(18, "0.2", "HS01"),
    _hotend(19, "0.6", "HH01"),
]


def _tray(tray_id, tray_type, color, idx="Pb452a8e"):
    return {"id": tray_id, "tray_type": tray_type, "tray_color": color, "tray_info_idx": idx}


def _h3c(trays, nozzle_rack=H3C_RACK, vt_tray=()):
    """An H3C's live state: one AMS 3H (unit 32) holding ``trays``."""
    return SimpleNamespace(
        nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01"), SimpleNamespace(nozzle_diameter="")],
        nozzle_rack=list(nozzle_rack),
        ams_extruder_map={},
        ams_switch_inlet=None,
        raw_data={"ams": [{"id": 32, "info": "2006", "tray": list(trays)}], "vt_tray": list(vt_tray)},
    )


# The report: black PETG in slot 1 (0.4), and slot 4 (0.6 HF) re-spooled with
# another colour of the same filament since the file was sliced.
REPORT_TRAYS = [_tray(0, "PETG", "000000FF"), _tray(3, "PETG", "06402BFF")]


def _match(required, state, **kwargs):
    scheduler = PrintScheduler()
    loaded = scheduler._build_loaded_filaments(state)
    return scheduler._match_filaments_to_slots([dict(r) for r in required], loaded, **kwargs)


class TestTheReportedCase:
    def test_the_slot_on_the_sliced_hotend_wins_without_a_colour_match(self):
        assert _match([PETG_06_HF], _h3c(REPORT_TRAYS)) == [SLOT_4]

    def test_a_colour_match_on_another_hotend_does_not_win_either(self):
        # Slot 1 holds the file's very colour, but on a 0.4.
        trays = [_tray(0, "PETG", "61C680FF"), _tray(3, "PETG", "06402BFF")]

        assert _match([PETG_06_HF], _h3c(trays)) == [SLOT_4]

    def test_prefer_lowest_still_stays_on_the_sliced_hotend(self):
        trays = [{**_tray(0, "PETG", "61C680FF"), "remain": 5}, {**_tray(3, "PETG", "06402BFF"), "remain": 90}]

        assert _match([PETG_06_HF], _h3c(trays), prefer_lowest=True) == [SLOT_4]


class TestOnlyTheSlicedPositionsSlot:
    """Every hotend the same size and flow: only the position decides (#3886, #3898)."""

    ALL_04 = [_hotend(16 + position, "0.4", "HS01") for position in range(9)]
    PETG_04 = {"slot_id": 1, "type": "PETG", "color": "#61C680", "nozzle_diameter": "0.40", "volume_type": "Standard"}

    def test_the_slot_of_the_sliced_position_is_picked(self):
        # #3886: the file's groups were the other way round from the colours'
        # slots. Slot 1 holds the colour, but the filament was sliced for hotend 3.
        trays = [_tray(0, "PETG", "61C680FF"), _tray(2, "PETG", "000000FF")]
        req = {**self.PETG_04, "rack_position": 2}

        assert _match([req], _h3c(trays, nozzle_rack=self.ALL_04)) == [SLOT_3]

    def test_no_other_slot_is_taken_instead(self):
        # #3898: sliced for hotend 1, the filament only in slot 9.
        req = {**self.PETG_04, "rack_position": 0}

        assert _match([req], _h3c([_tray(8, "PETG", "61C680FF")], nozzle_rack=self.ALL_04)) == [-1]

    def test_two_filaments_each_get_their_own_position(self):
        trays = [_tray(0, "PETG", "61C680FF"), _tray(8, "PETG", "61C680FF")]
        reqs = [{**self.PETG_04, "rack_position": 8}, {**self.PETG_04, "slot_id": 2, "rack_position": 0}]

        assert _match(reqs, _h3c(trays, nozzle_rack=self.ALL_04)) == [SLOT_9, SLOT_1]

    def test_the_position_holds_while_the_hotend_is_not_reported(self):
        req = {**self.PETG_04, "rack_position": 2}
        trays = [_tray(0, "PETG", "61C680FF"), _tray(2, "PETG", "000000FF")]

        assert _match([req], _h3c(trays, nozzle_rack=[])) == [SLOT_3]

    def test_a_file_without_a_position_is_matched_by_size(self):
        # An older slice with sizes but no groups: any 0.4 slot will do.
        trays = [_tray(0, "PETG", "61C680FF"), _tray(2, "PETG", "000000FF")]

        assert _match([self.PETG_04], _h3c(trays, nozzle_rack=self.ALL_04)) == [SLOT_1]


class TestAnAutoForMatchSlice:
    """Sliced for any hotend of the right size and flow (#3895, P3C)."""

    def test_it_goes_to_any_slot_whose_hotend_fits(self):
        # pcamp96: sliced with the black spool in slot 1, printed from slot 7,
        # another 0.4 Standard. Here the black is only in slot 7.
        all_04 = [_hotend(16 + position, "0.4", "HS01") for position in range(9)]
        req = {"slot_id": 1, "type": "PLA", "color": "#000000", "nozzle_diameter": "0.40", "volume_type": "Standard"}
        trays = [_tray(0, "PLA", "FF0000FF"), _tray(6, "PLA", "000000FF")]

        assert _match([req], _h3c(trays, nozzle_rack=all_04)) == [34]


class TestNoFallback:
    def test_no_slot_on_the_sliced_hotend_leaves_the_slot_unresolved(self):
        # Only slot 1 (0.4) holds PETG: no other nozzle is taken instead.
        assert _match([PETG_06_HF], _h3c([_tray(0, "PETG", "61C680FF")])) == [-1]

    def test_the_right_size_with_another_flow_is_not_taken(self):
        # Hotend 4 is a 0.6 Standard now; the file wants High Flow.
        rack = [*H3C_RACK[:3], _hotend(19, "0.6", "HS01")]

        assert _match([PETG_06_HF], _h3c(REPORT_TRAYS, nozzle_rack=rack)) == [-1]

    def test_a_forced_colour_is_matched_on_the_sliced_hotend_only(self):
        forced = {**PETG_06_HF, "force_color_match": True}
        trays = [_tray(0, "PETG", "61C680FF"), _tray(3, "PETG", "06402BFF")]

        assert _match([forced], _h3c(trays)) == [-1]

    def test_an_external_input_feeds_its_own_hotend(self):
        # Input 255 - k feeds rack position k: 254 the 0.4 at position 1 (in the
        # file's colour), 252 the 0.6 High Flow at position 3.
        state = _h3c(
            [],
            vt_tray=[
                {"id": "254", "tray_type": "PETG", "tray_color": "61C680FF"},
                {"id": "252", "tray_type": "PETG", "tray_color": "06402BFF"},
            ],
        )

        assert _match([PETG_06_HF], state) == [252]


class TestTodaysBehaviourIsKept:
    def test_a_slot_whose_hotend_is_not_reported_is_not_filtered_by_size(self):
        # The printer has not listed hotend 4 yet, nor any other. Slot 1 holds
        # the requirement's exact colour, so it wins when nothing filters it.
        by_size = {k: v for k, v in PETG_06_HF.items() if k != "rack_position"} | {"color": "#000000"}

        assert _match([by_size], _h3c(REPORT_TRAYS, nozzle_rack=[])) == [SLOT_1]

    def test_a_file_that_names_no_hotend_is_not_filtered(self):
        plain = {k: v for k, v in PETG_06_HF.items() if k not in ("rack_position", "nozzle_diameter", "volume_type")}
        plain["color"] = "#000000"  # slot 1's colour, on the 0.4

        assert _match([plain], _h3c(REPORT_TRAYS)) == [SLOT_1]

    def test_a_file_that_names_no_flow_matches_by_size(self):
        no_flow = {**PETG_06_HF, "volume_type": ""}

        assert _match([no_flow], _h3c(REPORT_TRAYS)) == [SLOT_4]

    def test_a_printer_without_a_rack_is_not_filtered(self):
        # A P1S: regular AMS 0, one nozzle. A requirement that names a nozzle
        # (as an H3C file would) changes nothing there.
        state = SimpleNamespace(
            nozzles=[SimpleNamespace(nozzle_diameter="0.4", nozzle_type="HS01")],
            nozzle_rack=[],
            ams_extruder_map={},
            ams_switch_inlet=None,
            raw_data={"ams": [{"id": 0, "tray": [_tray(0, "PETG", "000000FF")]}], "vt_tray": []},
        )
        loaded = PrintScheduler()._build_loaded_filaments(state)

        assert loaded[0]["rack_hotend"] is None
        assert loaded[0]["rack_position"] is None
        assert PrintScheduler()._match_filaments_to_slots([dict(PETG_06_HF)], loaded) == [0]


class TestTheRackHelpers:
    def test_a_slot_reads_its_own_hotend(self):
        state = _h3c(REPORT_TRAYS)

        assert rack_hotend_nozzle(state, 32, 3) == RackHotend(diameter=0.6, flow="HH")
        assert rack_hotend_nozzle(state, 32, 0) == RackHotend(diameter=0.4, flow="HS")
        assert rack_hotend_nozzle(state, 32, 5) is None

    def test_a_hotend_without_a_size_is_unknown(self):
        assert rack_hotend_nozzle(_h3c(REPORT_TRAYS, nozzle_rack=[_hotend(19, "", "")]), 32, 3) is None

    @pytest.mark.parametrize(
        ("hotend", "diameter", "volume_type", "fits"),
        [
            (RackHotend(0.6, "HH"), "0.60", "High Flow", True),
            (RackHotend(0.6, "HH"), "0.6", "Standard", False),
            (RackHotend(0.4, "HS"), "0.60", "High Flow", False),
            (RackHotend(0.4, "HS"), "0.4", "Standard", True),
            (RackHotend(0.4, "HT"), "0.4", "Standard", False),  # the 2.85 mm TPU hotend
            (RackHotend(0.6, None), "0.6", "High Flow", True),  # flow not reported
            (RackHotend(0.6, "HH"), "0.6", "Hybrid", True),  # a flow name not known
            (None, "0.6", "High Flow", True),  # hotend not reported
            (RackHotend(0.4, "HS"), "", "", True),  # file names no nozzle
            (RackHotend(0.4, "HS"), "abc", "", True),
        ],
    )
    def test_fits(self, hotend, diameter, volume_type, fits):
        assert rack_hotend_fits(hotend, diameter, volume_type) is fits

    def test_volume_type_names(self):
        assert volume_type_flow("High Flow") == "HH"
        assert volume_type_flow(" standard ") == "HS"
        assert volume_type_flow("TPU High Flow") == "HU"
        assert volume_type_flow("Hybrid") is None
        assert volume_type_flow(None) is None


def _3mf(project: dict, filaments: list[str], plate: int = 1, plate_map_mode: str | None = None) -> bytes:
    """A sliced 3MF with ``project`` as its project settings and these ``<filament>`` elements.

    ``plate_map_mode`` is the plate's own ``filament_map_mode`` in model_settings.config.
    """
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?><config><plate>'
        f'<metadata key="index" value="{plate}"/>' + "".join(filaments) + "</plate></config>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("Metadata/project_settings.config", json.dumps(project))
        zf.writestr("Metadata/slice_info.config", slice_info)
        if plate_map_mode is not None:
            zf.writestr(
                "Metadata/model_settings.config",
                '<?xml version="1.0" encoding="UTF-8"?><config><plate>'
                f'<metadata key="plater_id" value="{plate}"/>'
                f'<metadata key="filament_map_mode" value="{plate_map_mode}"/></plate></config>',
            )
    return buffer.getvalue()


# As Bambu Studio writes an H3C slice: one extruder, nine nozzles on it, the
# filaments placed on hotends ("Nozzle Manual", as Bambuddy slices them).
H3C_PROJECT = {
    "physical_extruder_map": ["0"],
    "extruder_max_nozzle_count": ["9"],
    "nozzle_diameter": ["0.4"],
    "filament_map_mode": "Nozzle Manual",
}
# Sliced for any hotend of the right size and flow (#3895).
H3C_AUTO_FOR_MATCH = {**H3C_PROJECT, "filament_map_mode": "Auto For Match"}
H3C_FILAMENTS = [
    '<filament id="1" tray_info_idx="Pb452a8e" type="PETG" color="#61C680" used_g="12.5" group_id="3" '
    'nozzle_diameter="0.60" volume_type="High Flow"/>',
    '<filament id="2" tray_info_idx="GFG99" type="PETG" color="#7A0A0A" used_g="3.1" group_id="1" '
    'nozzle_diameter="0.20" volume_type="Standard"/>',
]


class TestReadingTheFile:
    def test_an_h3c_slice_names_each_filaments_hotend(self, tmp_path):
        path = tmp_path / "h3c.3mf"
        path.write_bytes(_3mf(H3C_PROJECT, H3C_FILAMENTS))

        assert extract_rack_nozzles_from_3mf(path, plate_id=1) == {
            1: SlicedHotend(3, "0.60", "High Flow"),
            2: SlicedHotend(1, "0.20", "Standard"),
        }

    def test_the_requirements_carry_it(self, tmp_path):
        path = tmp_path / "h3c.3mf"
        path.write_bytes(_3mf(H3C_PROJECT, H3C_FILAMENTS))

        reqs = extract_filament_requirements(path, plate_id=1)

        assert [(r["slot_id"], r["rack_position"], r["nozzle_diameter"], r["volume_type"]) for r in reqs] == [
            (1, 3, "0.60", "High Flow"),
            (2, 1, "0.20", "Standard"),
        ]

    @pytest.mark.parametrize(
        "project",
        [
            # H2D: two extruders, the nozzle is picked with nozzle_id.
            {"physical_extruder_map": ["1", "0"], "extruder_max_nozzle_count": ["1", "1"]},
            # H2C: the rack is resolved per group.
            {"physical_extruder_map": ["1", "0"], "extruder_max_nozzle_count": ["1", "6"]},
            # Single nozzle.
            {"physical_extruder_map": ["0"], "extruder_max_nozzle_count": ["1"]},
            # Older file without the count.
            {"physical_extruder_map": ["0"]},
        ],
    )
    def test_no_other_printer_gets_it(self, tmp_path, project):
        path = tmp_path / "other.3mf"
        path.write_bytes(_3mf(project, H3C_FILAMENTS))

        assert extract_rack_nozzles_from_3mf(path, plate_id=1) is None
        assert all(
            "nozzle_diameter" not in r and "rack_position" not in r
            for r in extract_filament_requirements(path, plate_id=1)
        )

    def test_a_filament_naming_no_hotend_is_left_out(self, tmp_path):
        path = tmp_path / "h3c.3mf"
        path.write_bytes(_3mf(H3C_PROJECT, ['<filament id="1" type="PETG" used_g="1"/>', H3C_FILAMENTS[1]]))

        assert extract_rack_nozzles_from_3mf(path, plate_id=1) == {2: SlicedHotend(1, "0.20", "Standard")}

    def test_a_group_without_a_size_still_names_the_position(self, tmp_path):
        path = tmp_path / "h3c.3mf"
        path.write_bytes(_3mf(H3C_PROJECT, ['<filament id="1" type="PETG" used_g="1" group_id="5"/>']))

        assert extract_rack_nozzles_from_3mf(path, plate_id=1) == {1: SlicedHotend(5)}

    def test_an_auto_for_match_slice_names_no_position(self, tmp_path):
        # pcamp96 on a P3C: the printer prints such a file from any slot whose
        # hotend has the size and flow, so only those are required.
        path = tmp_path / "match.3mf"
        path.write_bytes(_3mf(H3C_AUTO_FOR_MATCH, H3C_FILAMENTS))

        assert extract_rack_nozzles_from_3mf(path, plate_id=1) == {
            1: SlicedHotend(None, "0.60", "High Flow"),
            2: SlicedHotend(None, "0.20", "Standard"),
        }
        assert all("rack_position" not in r for r in extract_filament_requirements(path, plate_id=1))

    @pytest.mark.parametrize(
        ("project", "plate_mode", "position"),
        [
            (H3C_PROJECT, "Auto For Match", None),  # the plate's own mode wins
            (H3C_AUTO_FOR_MATCH, "Auto For Flush", 3),
            (H3C_AUTO_FOR_MATCH, "", None),  # an empty plate value falls back to the project
            ({k: v for k, v in H3C_PROJECT.items() if k != "filament_map_mode"}, None, None),  # no mode at all
        ],
    )
    def test_the_plates_map_mode_decides(self, tmp_path, project, plate_mode, position):
        path = tmp_path / "plate.3mf"
        path.write_bytes(_3mf(project, H3C_FILAMENTS[:1], plate_map_mode=plate_mode))

        assert extract_rack_nozzles_from_3mf(path, plate_id=1)[1].position == position

    def test_an_unreadable_file_is_none(self, tmp_path):
        path = tmp_path / "broken.3mf"
        path.write_bytes(b"not a zip")

        assert extract_rack_nozzles_from_3mf(path) is None


def _item(**overrides):
    item = MagicMock()
    item.id = 3883
    item.printer_id = 1
    item.created_by_id = None
    item.ams_mapping = None
    item.skip_filament_check = False
    item.filament_overrides = None
    item.manual_start = False
    item.filament_short = False
    item.target_model = None
    item.waiting_reason = None
    for key, value in overrides.items():
        setattr(item, key, value)
    return item


def _scheduler(state):
    scheduler = PrintScheduler()
    scheduler._get_filament_requirements = AsyncMock(return_value=[dict(PETG_06_HF)])
    scheduler._get_bool_setting = AsyncMock(return_value=False)
    scheduler._get_job_name = AsyncMock(return_value="bracket")
    printer = MagicMock(model="H3C")
    printer.name = "H3C"
    scheduler._get_printer = AsyncMock(return_value=printer)
    return scheduler


class TestTheHold:
    @pytest.mark.asyncio
    async def test_no_slot_on_the_sliced_hotend_holds_naming_it(self):
        state = _h3c([_tray(0, "PETG", "61C680FF")])
        scheduler = _scheduler(state)
        scheduler._pass_holds = {}  # as during a queue pass
        item = _item()

        with (
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
            patch("backend.app.services.print_scheduler.notification_service") as ns,
        ):
            pm.get_status.return_value = state
            ns.on_queue_job_waiting = AsyncMock()
            item.ams_mapping = json.dumps(await scheduler._compute_ams_mapping_for_printer(AsyncMock(), 1, item))
            blocked = await scheduler._block_on_unmatched_filament(AsyncMock(), item)

        assert json.loads(item.ams_mapping) == [-1]
        assert blocked is True
        assert item.manual_start is True
        assert item.waiting_reason == "H3C needs PETG #61C680 (hotend 4, 0.6mm High Flow)"
        todo = scheduler._pass_holds[item.id][0].filaments[0]
        assert (todo.hotend_number, todo.hotend_diameter, todo.hotend_volume_type) == (4, "0.6", "High Flow")

    @pytest.mark.asyncio
    async def test_an_explicit_mapping_still_wins(self):
        # The user sent it to slot 1 on purpose: not second-guessed.
        state = _h3c(REPORT_TRAYS)
        scheduler = _scheduler(state)
        item = _item(ams_mapping=json.dumps([SLOT_1]))

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = state
            blocked = await scheduler._block_on_unmatched_filament(AsyncMock(), item)

        assert blocked is False
        assert json.loads(item.ams_mapping) == [SLOT_1]


class TestTheText:
    def test_a_requirement_names_its_hotend(self):
        assert _describe_filament(PETG_06_HF, "nozzle_id") == "PETG #61C680 (hotend 4, 0.6mm High Flow)"
        assert _describe_filament({**PETG_06_HF, "volume_type": ""}, "nozzle_id") == "PETG #61C680 (hotend 4, 0.6mm)"
        no_size = {"type": "PETG", "color": "#61C680", "rack_position": 0}
        assert _describe_filament(no_size, "nozzle_id") == "PETG #61C680 (hotend 1)"
        no_position = {k: v for k, v in PETG_06_HF.items() if k != "rack_position"}
        assert _describe_filament(no_position, "nozzle_id") == "PETG #61C680 (0.6mm High Flow hotend)"

    def test_others_are_unchanged(self):
        assert _describe_filament({"type": "PLA", "color": "#FFFFFF", "nozzle_id": 1}, "nozzle_id") == (
            "PLA #FFFFFF (left nozzle)"
        )

    def test_the_todo_entry_carries_the_hotend(self):
        todo = todo_filament_from_requirement(PETG_06_HF)

        assert (todo.hotend_number, todo.hotend_diameter, todo.hotend_volume_type) == (4, "0.6", "High Flow")
        plain = todo_filament_from_requirement({"type": "PLA", "color": "#FFFFFF"})
        assert (plain.hotend_number, plain.hotend_diameter, plain.hotend_volume_type) == (None, "", "")


class TestAStoredMappingIsCheckedAgainstTheRack:
    """A mapping stored when the job was queued, then the rack changed (#3883 review)."""

    @pytest.mark.asyncio
    async def test_a_tray_whose_hotend_was_swapped_is_a_conflict(self):
        # Mapped to slot 4 while it fed the 0.6 HF; hotend 4 is now a 0.4.
        rack = [*H3C_RACK[:3], _hotend(19, "0.4", "HS01")]
        state = _h3c(REPORT_TRAYS, nozzle_rack=rack)
        scheduler = _scheduler(state)

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = state
            conflict = await scheduler._stored_mapping_conflict(AsyncMock(), 1, _item(), [SLOT_4])

        assert conflict == "slot 1 was sliced for hotend 4, 0.6mm High Flow but tray 31 feeds hotend 4, 0.4mm HS"

    @pytest.mark.asyncio
    async def test_a_tray_of_another_position_is_a_conflict(self):
        # Mapped to slot 1, whose hotend is not the one the file was sliced for.
        state = _h3c(REPORT_TRAYS, nozzle_rack=[])
        scheduler = _scheduler(state)

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = state
            conflict = await scheduler._stored_mapping_conflict(AsyncMock(), 1, _item(), [SLOT_1])

        assert conflict == "slot 1 was sliced for hotend 4, 0.6mm High Flow but tray 28 feeds hotend 1"

    @pytest.mark.asyncio
    async def test_the_job_is_matched_again_and_held(self):
        rack = [*H3C_RACK[:3], _hotend(19, "0.4", "HS01")]
        state = _h3c(REPORT_TRAYS, nozzle_rack=rack)
        scheduler = _scheduler(state)
        scheduler._unmappable_without_ams_message = AsyncMock(return_value=None)
        item = _item(ams_mapping=json.dumps([SLOT_4]))

        with (
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
            patch("backend.app.services.print_scheduler.notification_service") as ns,
        ):
            pm.get_status.return_value = state
            ns.on_queue_job_waiting = AsyncMock()
            await scheduler._ensure_ams_mapping(AsyncMock(), 1, item)
            # No slot feeds a 0.6 HF any more: the rejected mapping is gone
            # and nothing replaces it, so the job is held, not sent to a 0.4.
            assert item.ams_mapping is None
            assert await scheduler._block_on_unmatched_filament(AsyncMock(), item) is True

        assert item.waiting_reason == "H3C needs PETG #61C680 (hotend 4, 0.6mm High Flow)"

    @pytest.mark.asyncio
    async def test_a_tray_on_the_right_hotend_fits(self):
        state = _h3c(REPORT_TRAYS)
        scheduler = _scheduler(state)

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = state
            assert await scheduler._stored_mapping_conflict(AsyncMock(), 1, _item(), [SLOT_4]) is None
            # An unreported hotend is no evidence against the right position.
            state.nozzle_rack = []
            assert await scheduler._stored_mapping_conflict(AsyncMock(), 1, _item(), [SLOT_4]) is None

    @pytest.mark.asyncio
    async def test_print_anyway_keeps_the_mapping(self):
        state = _h3c(REPORT_TRAYS)
        scheduler = _scheduler(state)
        item = _item(ams_mapping=json.dumps([SLOT_1]), skip_filament_check=True)

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = state
            await scheduler._ensure_ams_mapping(AsyncMock(), 1, item)

        assert json.loads(item.ams_mapping) == [SLOT_1]


class TestTheMountedHotend:
    def test_the_mounted_hotend_is_read_from_the_toolhead_entry(self):
        # Mounted: the firmware lists no dock entry for it.
        rack = [_hotend(0, "0.6", "HH01", addr_id=3), _hotend(17, "0.4", "HS01")]

        assert rack_hotend_nozzle(_h3c(REPORT_TRAYS, nozzle_rack=rack), 32, 3) == RackHotend(0.6, "HH")


class TestTheModelPathAsksTheMatcher:
    @pytest.mark.asyncio
    async def test_a_printer_with_the_filament_only_on_another_hotend_is_not_chosen(self):
        # "Any H3C": the type checks see PETG loaded, the matcher has the last
        # word and names the hotend, as the hold does.
        state = _h3c([_tray(0, "PETG", "61C680FF")])
        scheduler = _scheduler(state)

        with patch("backend.app.services.print_scheduler.printer_manager") as pm:
            pm.get_status.return_value = state
            unmatched = await scheduler._unmatched_on(AsyncMock(), _item(printer_id=None), 1)

        assert unmatched == ["PETG #61C680 (hotend 4, 0.6mm High Flow)"]


def test_one_read_gives_the_nozzles_and_the_plan(tmp_path):
    from backend.app.utils.threemf_tools import extract_rack_requirements_from_3mf

    path = tmp_path / "h3c.3mf"
    path.write_bytes(_3mf(H3C_PROJECT, H3C_FILAMENTS))

    nozzles, plan = extract_rack_requirements_from_3mf(path, plate_id=1)

    assert nozzles == {1: SlicedHotend(3, "0.60", "High Flow"), 2: SlicedHotend(1, "0.20", "Standard")}
    assert plan is None  # a one-extruder rack has no H2C group plan
    assert extract_rack_requirements_from_3mf(tmp_path / "missing.3mf") == (None, None)
