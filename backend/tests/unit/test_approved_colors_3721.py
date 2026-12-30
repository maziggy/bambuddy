"""A forced filament slot can accept more than one colour (#3721).

"Force color match" named one colour, so a job that would be fine in white or
grey waited for the one that was picked. The override can now list further
approved colours. Every place that reads the forced colour has to know the
whole list: if one of them knew only the first colour, a job would print while
the queue says it waits, or wait with a good spool loaded. So each of them is
tested here with only the second colour loaded.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from backend.app.core.filament_scope import FilamentScope, judged_requirements
from backend.app.schemas.print_queue import (
    MAX_ALT_COLORS,
    PrintQueueItemCreate,
    PrintQueueItemUpdate,
    QueueVariantCreate,
)
from backend.app.services.external_spool import ON_EXTERNAL_SPOOL
from backend.app.services.filament_deficit import FilamentDeficit
from backend.app.services.inventory_stock import StockEntry
from backend.app.services.print_scheduler import (
    PrintScheduler,
    _describe_filament,
    _forced_override_requirements,
    _override_filaments,
    _wait_asks,
)
from backend.app.services.queue_todo import TodoFilament, _fil_key, todo_filament_from_requirement
from backend.app.services.spool_identity import forced_trays
from backend.app.utils.approved_colors import accepted_colors, accepted_label
from backend.tests.unit.test_force_color_pinned_3280 import _item, _scheduler, _tray
from backend.tests.unit.test_scheduler_external_spool_only_4128 import _Case, _status, _vt

WHITE, GREY, BLACK, RED = "FFFFFFFF", "8E9089FF", "000000FF", "FF0000FF"
GREY_ALT = {"color": "#8E9089", "color_name": "Grey", "tray_info_idx": ""}
STATUS = "backend.app.services.print_scheduler.printer_manager.get_status"


def _forced(slot_id=1, color="#FFFFFF", name="White", idx="", alts=(GREY_ALT,)):
    override = {
        "slot_id": slot_id,
        "type": "PLA",
        "color": color,
        "color_name": name,
        "tray_info_idx": idx,
        "force_color_match": True,
    }
    return {**override, "alt_colors": list(alts)} if alts else override


WHITE_OR_GREY = _forced()
ONLY_WHITE = _forced(slot_id=2, alts=())
ONLY_GREY = _forced(slot_id=2, color="#8E9089", name="Grey", alts=())


def _raw(*colors, idx=""):
    trays = [{"id": i, "tray_type": "PLA", "tray_color": c, "tray_info_idx": idx} for i, c in enumerate(colors)]
    return {"ams": [{"id": 0, "tray": trays}]}


def _missing(overrides, *colors, **kwargs):
    return PrintScheduler()._get_missing_force_color_slots(1, overrides, _raw(*colors, **kwargs))


def _match(required, *colors, **kwargs):
    return PrintScheduler()._match_filaments_to_slots(
        required, [_tray(i, c, "") for i, c in enumerate(colors)], **kwargs
    )


class TestTheList:
    def test_the_own_colour_comes_first(self):
        assert [c["color"] for c in accepted_colors(WHITE_OR_GREY)] == ["#FFFFFF", "#8E9089"]

    def test_without_the_flag_the_list_does_not_count(self):
        assert len(accepted_colors({**WHITE_OR_GREY, "force_color_match": False})) == 1

    @pytest.mark.parametrize("junk", ["x", 5, {"color": "#8E9089"}, None])
    def test_a_malformed_list_is_no_list(self, junk):
        assert len(accepted_colors({**WHITE_OR_GREY, "alt_colors": junk})) == 1

    def test_malformed_colours_and_repeats_are_left_out(self):
        alts = ["x", {}, {"color": None}, {"color": ""}, {"color": "grey"}, {"color": "ffffff"}, GREY_ALT, GREY_ALT]
        assert [c["color"] for c in accepted_colors(_forced(alts=alts))] == ["#FFFFFF", "#8E9089"]

    def test_the_label_names_each(self):
        assert accepted_label(WHITE_OR_GREY) == "White or Grey"
        assert accepted_label(WHITE_OR_GREY, names=False) == "#FFFFFF or #8E9089"
        assert accepted_label(ONLY_WHITE) == "White"
        assert accepted_label({}) == ""

    def test_each_colour_is_held_to_its_own_variant(self):
        """White in Basic or Grey in Matte: Grey in Basic is neither."""
        entry = _forced(idx="GFA00", alts=[{**GREY_ALT, "tray_info_idx": "GFA01"}])
        assert forced_trays(entry, [_tray(0, GREY, "GFA00"), _tray(1, WHITE, "GFA01")]) == []
        assert len(forced_trays(entry, [_tray(0, GREY, "GFA01"), _tray(1, WHITE, "GFA00")])) == 2
        assert len(forced_trays(entry, [_tray(0, GREY, "")])) == 1

    def test_the_order_of_the_list_is_the_preference(self):
        assert [
            t["global_tray_id"] for t in forced_trays(WHITE_OR_GREY, [_tray(0, GREY, ""), _tray(1, WHITE, "")])
        ] == [
            1,
            0,
        ]


class TestTheLoadedTrayCheck:
    def test_the_second_colour_satisfies_the_slot(self):
        assert _missing([WHITE_OR_GREY], GREY) == []

    def test_a_colour_off_the_list_does_not_and_the_text_names_the_list(self):
        assert _missing([WHITE_OR_GREY], BLACK) == ["PLA (White or Grey)"]

    def test_a_printer_without_a_status_names_the_list(self):
        with patch(STATUS, return_value=None):
            assert PrintScheduler()._get_missing_force_color_slots(1, [WHITE_OR_GREY]) == ["PLA (White or Grey)"]

    @pytest.mark.parametrize(
        ("on_holder", "missing"), [(GREY, []), (BLACK, [f"PLA (White or Grey){ON_EXTERNAL_SPOOL}"])]
    )
    def test_an_external_spool_only_job_is_judged_by_that_spool(self, on_holder, missing):
        """White in the AMS is no help to it (#4128)."""
        raw = {**_raw(WHITE), "vt_tray": [{"id": 254, "tray_type": "PLA", "tray_color": on_holder}]}
        pairs = PrintScheduler()._missing_force_color_pairs(1, [WHITE_OR_GREY], raw, external_only=True)
        assert [text for text, _ in pairs] == missing

    def test_the_external_spool_counts(self):
        raw = {"ams": [], "vt_tray": [{"id": 254, "tray_type": "PLA", "tray_color": GREY}]}
        assert PrintScheduler()._get_missing_force_color_slots(1, [WHITE_OR_GREY], raw) == []

    @pytest.mark.parametrize("colors", [(WHITE, GREY), (GREY, WHITE)])
    @pytest.mark.parametrize("strict", [ONLY_WHITE, ONLY_GREY])
    def test_a_stricter_slot_gets_the_tray_it_needs(self, colors, strict):
        assert _missing([WHITE_OR_GREY, strict], *colors) == []

    @pytest.mark.parametrize("slots", [[_forced(), ONLY_WHITE], [ONLY_WHITE, _forced()]])
    def test_the_slot_with_a_choice_is_the_one_that_waits(self, slots):
        """One white spool for two slots: a grey one would start the job too."""
        assert _missing(slots, WHITE) == ["PLA (White or Grey)"]

    def test_without_a_list_the_first_fitting_tray_is_counted(self):
        """Two shades no eye tells apart, each on its own nozzle: the matcher can map both."""
        slots = [_forced(1, "#101010", "", alts=()), _forced(2, "#131313", "", alts=())]
        assert _missing(slots, "0D0D0DFF", "101010FF") == []

    def test_two_slots_still_need_two_spools(self):
        assert len(_missing([WHITE_OR_GREY, ONLY_GREY], GREY)) == 1

    def test_a_loaded_second_colour_counts_for_the_ranking(self):
        scheduler = PrintScheduler()
        assert scheduler._count_override_color_matches(1, [WHITE_OR_GREY], _raw(GREY)) == 1
        assert scheduler._count_override_color_matches(1, [WHITE_OR_GREY], _raw(WHITE, GREY)) == 1
        assert scheduler._count_override_color_matches(1, [WHITE_OR_GREY], _raw(BLACK)) == 0

    def test_a_printer_that_is_off_is_judged_by_the_list(self):
        """Waking a printer asks what its trays held last."""
        scheduler = PrintScheduler()
        for color, short in ((GREY, False), (BLACK, True)):
            with patch(STATUS, return_value=MagicMock(raw_data=_raw(color))):
                texts = scheduler._cached_filament_shortfall(1, ["PLA"], [WHITE_OR_GREY])
            assert bool(texts) is short
        assert texts == ["PLA (White or Grey)"]


class TestTheMatcher:
    def test_the_second_colour_is_mapped(self):
        assert _match([WHITE_OR_GREY], BLACK, GREY) == [1]

    def test_the_first_colour_wins_when_both_are_loaded(self):
        assert _match([WHITE_OR_GREY], GREY, WHITE) == [1]
        assert _match([WHITE_OR_GREY], GREY, WHITE, prefer_lowest=True) == [1]

    def test_neither_a_near_colour_nor_the_nearest_is_taken(self):
        """#8A8C85 is close to the grey; an unforced slot would take it."""
        assert _match([WHITE_OR_GREY], "8A8C85FF", BLACK) == [-1]

    @pytest.mark.parametrize("colors", [(WHITE, GREY), (GREY, WHITE)])
    @pytest.mark.parametrize("strict", [ONLY_WHITE, ONLY_GREY])
    def test_a_stricter_slot_gets_the_tray_it_needs(self, colors, strict):
        mapping = _match([WHITE_OR_GREY, strict], *colors)
        wanted = colors.index(WHITE if strict is ONLY_WHITE else GREY)
        assert mapping == [1 - wanted, wanted]

    def test_a_chain_of_moves(self):
        slots = [
            _forced(1, alts=[GREY_ALT]),
            _forced(2, color="#8E9089", name="Grey", alts=[{"color": "#000000"}]),
            _forced(3, alts=()),
        ]
        assert _match(slots, WHITE, GREY, BLACK) == [1, 2, 0]

    def test_an_unforced_slot_does_not_get_a_tray_a_moved_slot_took(self):
        unforced = {"slot_id": 3, "type": "PLA", "color": "#8E9089", "tray_info_idx": ""}
        assert _match([WHITE_OR_GREY, ONLY_WHITE, unforced], WHITE, GREY, BLACK) == [1, 0, 2]

    def test_a_slot_keeps_to_its_nozzle_when_it_is_moved(self):
        trays = [{**_tray(0, WHITE, ""), "extruder_id": 1}, {**_tray(1, GREY, ""), "extruder_id": 0}]
        slots = [{**WHITE_OR_GREY, "nozzle_id": 1}, {**ONLY_WHITE, "nozzle_id": 1}]
        assert PrintScheduler()._match_filaments_to_slots(slots, trays) == [-1, 0]

    def test_a_job_without_a_readable_file(self):
        scheduler = _scheduler([_tray(0, BLACK, ""), _tray(1, GREY, "")])
        assert scheduler._build_override_direct_mapping([WHITE_OR_GREY], MagicMock()) == [1]


def _held(trays, overrides=(WHITE_OR_GREY,), slots=1, **fields):
    requirements = [{"slot_id": i + 1, "type": "PLA", "color": "#FF0000", "tray_info_idx": ""} for i in range(slots)]
    scheduler = _scheduler([{**t, "ams_id": 0, "tray_id": t["global_tray_id"]} for t in trays], requirements)
    return scheduler, _item(filament_overrides=json.dumps(list(overrides)), **fields)


class TestAJobForOnePrinter:
    @pytest.mark.asyncio
    async def test_it_starts_with_the_second_colour(self):
        scheduler, item = _held([_tray(0, BLACK, ""), _tray(1, GREY, "")])
        db = AsyncMock()
        with patch(STATUS, return_value=MagicMock()):
            await scheduler._ensure_ams_mapping(db, 4, item)
            assert await scheduler.missing_filament_for_start(db, item) is None
            assert await scheduler._block_on_unmatched_filament(db, item) is False
        assert json.loads(item.ams_mapping) == [1]

    @pytest.mark.asyncio
    async def test_it_waits_for_a_colour_on_the_list_and_names_all(self):
        scheduler, item = _held([_tray(0, BLACK, "")], ams_mapping="[-1]")
        db = AsyncMock()
        with patch(STATUS, return_value=MagicMock()):
            missing = await scheduler.missing_filament_for_start(db, item)
            assert await scheduler._block_on_unmatched_filament(db, item) is True
        assert "White or Grey" in str(missing)
        assert "PLA White or Grey" in item.waiting_reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("color", "fits"), [(WHITE, True), (GREY, True), (BLACK, False)])
    async def test_a_stored_mapping_is_kept_on_any_approved_colour(self, color, fits):
        scheduler, item = _held([_tray(0, color, "")])
        with patch(STATUS, return_value=MagicMock()):
            conflict = await scheduler._stored_mapping_conflict(AsyncMock(), 4, item, [0])
        assert (conflict is None) is fits
        if not fits:
            assert "#FFFFFF or #8E9089" in conflict

    @pytest.mark.asyncio
    async def test_a_gap_is_filled_with_the_second_colour(self):
        scheduler, item = _held([_tray(0, RED, ""), _tray(1, GREY, "")], [_forced(2)], slots=2)
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._fill_unresolved_slots(AsyncMock(), 4, item, [0, -1]) == [0, 1]

    @pytest.mark.asyncio
    async def test_a_gap_only_another_slots_tray_can_fill(self):
        """White went to the slot that also takes grey; grey was loaded since."""
        trays = [_tray(0, WHITE, ""), _tray(1, GREY, "")]
        scheduler, item = _held(trays, [WHITE_OR_GREY, ONLY_WHITE], slots=2)
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._fill_unresolved_slots(AsyncMock(), 4, item, [0, -1]) == [1, 0]

    @pytest.mark.asyncio
    async def test_print_anyway_takes_the_nearest_to_any_approved_colour(self):
        scheduler, item = _held([_tray(0, BLACK, ""), _tray(1, "808080FF", "")], skip_filament_check=True)
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._compute_ams_mapping_for_printer(AsyncMock(), 4, item) == [1]

    @pytest.mark.asyncio
    async def test_a_tray_picked_by_hand_stays_when_a_gap_stays_open(self):
        """Slot 3 was put on the black spool by hand; the slot with the list is not in the way."""
        trays = [_tray(0, WHITE, ""), _tray(1, BLACK, ""), _tray(2, RED, "")]
        only_black = _forced(2, "#000000", "Black", alts=())
        scheduler, item = _held(trays, [WHITE_OR_GREY, only_black], slots=3)
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._fill_unresolved_slots(AsyncMock(), 4, item, [0, -1, 1]) is None

    @pytest.mark.asyncio
    async def test_moving_a_slot_keeps_a_tray_picked_by_hand(self):
        trays = [_tray(0, WHITE, ""), _tray(1, GREY, ""), _tray(2, BLACK, ""), _tray(3, RED, "")]
        scheduler, item = _held(trays, [WHITE_OR_GREY, ONLY_WHITE], slots=3)
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._fill_unresolved_slots(AsyncMock(), 4, item, [0, -1, 2]) == [1, 0, 2]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("others", [[], [_tray(1, RED, "")]])
    async def test_two_slots_never_share_the_only_white_spool(self, others):
        scheduler, item = _held([_tray(0, WHITE, ""), *others], [WHITE_OR_GREY, ONLY_WHITE], slots=2)
        item.ams_mapping = "[0, -1]"
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._fill_unresolved_slots(AsyncMock(), 4, item, [0, -1]) is None
            assert await scheduler.missing_filament_for_start(AsyncMock(), item) is not None

    @pytest.mark.asyncio
    async def test_only_the_slot_in_the_way_moves(self):
        """Slot 1 was put on grey by hand. Black is free once slot 2 goes to red, so slot 1 stays."""
        trays = [_tray(0, WHITE, ""), _tray(1, BLACK, ""), _tray(2, GREY, ""), _tray(3, RED, "")]
        black_or_red = _forced(2, "#000000", "Black", alts=[{"color": "#FF0000", "color_name": "Red"}])
        only_black = _forced(3, "#000000", "Black", alts=())
        scheduler, item = _held(trays, [WHITE_OR_GREY, black_or_red, only_black], slots=3)
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._fill_unresolved_slots(AsyncMock(), 4, item, [2, 1, -1]) == [2, 3, 1]

    def test_print_anyway_goes_by_colour_not_by_variant(self):
        """Cream is nearest to white; navy only shares white's preset."""
        trays = [_tray(0, "F0E0B0FF", "GFA05"), _tray(1, "00305AFF", "GFA00")]
        slot = _forced(alts=[{"color": "#000000", "color_name": "Black", "tray_info_idx": "GFA01"}], idx="GFA00")
        assert PrintScheduler()._print_anyway_unforced(_item(), [-1], [slot], trays, False, None, False) == [0]

    def test_print_anyway_measures_the_second_slot_against_what_is_left(self):
        trays = [_tray(0, "F0E0B0FF", ""), _tray(1, "00305AFF", ""), _tray(2, "FF8000FF", "")]
        slots = [_forced(n, alts=[{"color": "#000000", "color_name": "Black"}]) for n in (1, 2)]
        assert PrintScheduler()._print_anyway_unforced(_item(), [-1, -1], slots, trays, False, None, False) == [0, 1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("override", "expected"), [(WHITE_OR_GREY, [2, 1]), (_forced(alts=()), [-1, 1])])
    async def test_print_anyway_fills_the_slot_the_dialog_left_open(self, override, expected):
        """Neither colour is loaded; the dialog sends -1 only for a slot with a list."""
        trays = [_tray(0, "00FF00FF", "", type_="PETG"), _tray(1, RED, ""), _tray(2, BLACK, "")]
        scheduler, item = _held(trays, [override], slots=2, ams_mapping="[-1, 1]", skip_filament_check=True)
        with patch(STATUS, return_value=MagicMock()):
            await scheduler._ensure_ams_mapping(AsyncMock(), 4, item)
        assert json.loads(item.ams_mapping) == expected

    @pytest.mark.parametrize("fts", [False, True])
    def test_print_anyway_measures_only_trays_the_slot_can_use(self, fts):
        """The off-white spool on the other nozzle does not make white the nearest colour."""
        trays = [
            {**_tray(0, "F8F8F0FF", ""), "extruder_id": 0},
            {**_tray(1, "FFFF66FF", ""), "extruder_id": 1},
            {**_tray(2, "101820FF", ""), "extruder_id": 1},
        ]
        slot = {**_forced(alts=[{"color": "#000000", "color_name": "Black"}]), "nozzle_id": 1}
        filled = PrintScheduler()._print_anyway_unforced(_item(), [-1], [slot], trays, False, None, fts)
        assert filled == ([0] if fts else [2])

    @pytest.mark.asyncio
    async def test_a_file_that_names_no_type_keeps_its_mapping(self):
        """Without a list, as before."""
        scheduler, item = _held([_tray(0, WHITE, "")], [{**_forced(alts=()), "type": ""}])
        with patch(STATUS, return_value=MagicMock()):
            assert await scheduler._stored_mapping_conflict(AsyncMock(), 4, item, [0]) is None

    def test_a_shade_of_the_second_colour_is_no_substitution(self):
        find = PrintScheduler()._find_color_substitutions
        slot = _forced(alts=[{"color": "#000000", "color_name": "Black"}])
        assert find([slot], [0], [_tray(0, "101820FF", "")]) == []
        assert [s["wanted"] for s in find([slot], [0], [_tray(0, "00305AFF", "")])] == ["#000000"]

    def test_the_second_colour_is_no_substitution(self):
        find = PrintScheduler()._find_color_substitutions
        trays = [_tray(0, GREY, ""), _tray(1, BLACK, "")]
        assert find([WHITE_OR_GREY], [0], trays) == []
        assert [s["got"] for s in find([WHITE_OR_GREY], [1], trays)] == ["#000000"]

    @pytest.mark.asyncio
    async def test_a_short_spool_is_named_by_its_own_colour(self):
        scheduler, item = _held([_tray(0, GREY, "")])
        deficit = [FilamentDeficit(1, 0, 0, "PLA", 100.0, 20.0)]
        with patch(STATUS, return_value=MagicMock()):
            (short,) = await scheduler._deficit_todo_filaments(AsyncMock(), item, deficit)
        assert (short.color, short.color_name, short.alt_colors) == ("#8E9089", "Grey", ())

    @pytest.mark.asyncio
    async def test_a_short_spool_goes_by_its_inventory_name(self):
        """The name the user gave the spool (#4178), with the colour it has and no other to choose."""
        scheduler, item = _held([_tray(0, GREY, "")])
        deficit = [FilamentDeficit(1, 0, 0, "PLA", 100.0, 20.0, color_name="Workshop Grey")]
        with patch(STATUS, return_value=MagicMock()):
            (short,) = await scheduler._deficit_todo_filaments(AsyncMock(), item, deficit)
        assert (short.color, short.color_name, short.alt_colors) == ("#8E9089", "Workshop Grey", ())
        assert await scheduler._deficit_color_names(AsyncMock(), item, deficit) == {1: "Workshop Grey"}

    @pytest.mark.asyncio
    async def test_the_waiting_reason_names_no_colour_the_short_spool_may_not_have(self):
        """The reason's colour is the job's (#4033), which with a list is not known to be the spool's."""
        deficit = [FilamentDeficit(1, 0, 0, "PLA", 100.0, 20.0)]
        for override, names in ((WHITE_OR_GREY, {}), (_forced(alts=()), {1: "White"})):
            scheduler, item = _held([_tray(0, GREY, "")], overrides=(override,))
            assert await scheduler._deficit_color_names(AsyncMock(), item, deficit) == names

    @pytest.mark.asyncio
    async def test_a_short_external_spool_of_an_unassigned_job(self):
        """The deficit names the external spool as unit 255; the printer is the one it was judged on."""
        scheduler, item = _held([{**_tray(254, GREY, ""), "is_external": True}], printer_id=None)
        deficit = [FilamentDeficit(1, 255, 0, "PLA", 100.0, 20.0)]
        with patch(STATUS, return_value=MagicMock()):
            (short,) = await scheduler._deficit_todo_filaments(AsyncMock(), item, deficit, 4)
        assert (short.color, short.alt_colors) == ("#8E9089", ())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("on_holder", "skip", "mapping"), [(GREY, False, [254]), (BLACK, False, None), (BLACK, True, [254])]
    )
    async def test_an_external_spool_only_job(self, on_holder, skip, mapping):
        """It takes the approved colour from the holder, never white from the AMS, also with "Print anyway" (#4128)."""
        ams = [{"id": "0", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": WHITE, "tray_info_idx": ""}]}]
        case = _Case(
            _status(ams, [_vt("PLA", color=on_holder)]),
            [{"slot_id": 1, "type": "PLA", "color": "#FF0000", "tray_info_idx": "", "used_grams": 10.0}],
            filament_overrides=json.dumps([WHITE_OR_GREY]),
            ams_mapping="[0]",
            skip_filament_check=skip,
        )
        stored, _, missing = await case.ensure()
        assert stored == mapping
        assert missing == ([] if mapping else ["PLA"])
        if not mapping:
            assert await case._call("_unmatched_on", case.item, 1) == [f"PLA White or Grey{ON_EXTERNAL_SPOOL}"]

    def test_the_same_wait_is_told_once_however_it_is_worded(self):
        """The matcher writes the colours in brackets, a live printer's mapping does not (#3967)."""
        any_printer = _wait_asks("Waiting for filament: P1S-1 (needs PLA (White or Grey))")
        assert any_printer == _wait_asks("Waiting for filament: PLA White or Grey")
        assert len(any_printer) == 1

    def test_requirements_from_overrides_keep_the_list(self):
        (req,) = _forced_override_requirements(_item(filament_overrides=json.dumps([WHITE_OR_GREY])))
        assert req["alt_colors"] == [GREY_ALT]
        assert _describe_filament(req, "nozzle_id") == "PLA White or Grey"


class TestStock:
    @staticmethod
    def _entry(color, count):
        return StockEntry("PLA", color, "", "", "", None, None, None, count, count * 1000.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("white", "grey", "out"), [(0, 0, True), (0, 1, False), (1, 0, False), (0, None, False), (None, 0, False)]
    )
    async def test_none_left_only_when_every_colour_is_out(self, white, grey, out):
        """``None``: the inventory never had that colour, which is not the same as none left."""
        scheduler = PrintScheduler()
        scheduler._inventory_hints = True
        entries = [self._entry(c, n) for c, n in (("#FFFFFF", white), ("#8E9089", grey)) if n is not None]
        scheduler._stock_entries = AsyncMock(return_value=entries)
        assert await scheduler._forced_and_out_of_stock(AsyncMock(), WHITE_OR_GREY) is out
        text = "PLA (White or Grey)"
        marked = await scheduler._mark_out_of_stock(AsyncMock(), [text], {text: [WHITE_OR_GREY]})
        assert (marked != [text]) is out


class TestTheTodoList:
    def test_it_lists_every_colour(self):
        todo = todo_filament_from_requirement(WHITE_OR_GREY)
        assert (todo.color_name, todo.alt_colors) == ("White", (("#8E9089", "Grey"),))

    def test_the_order_of_the_colours_makes_no_second_entry(self):
        other = _forced(color="#8E9089", name="Grey", alts=[{"color": "#FFFFFF", "color_name": "White"}])
        keys = [_fil_key([todo_filament_from_requirement(o)]) for o in (WHITE_OR_GREY, other, _forced(alts=()))]
        assert keys[0] == keys[1] != keys[2]


class TestFilamentPermissions:
    REQ = {"slot_id": 1, "type": "PLA", "tray_info_idx": "GFA05"}

    def _blocked(self, override, *allowed):
        policy = MagicMock()
        policy.allows = lambda _type, ident: ident in allowed
        scope = FilamentScope(policies=(policy,))
        return [r["tray_info_idx"] for r in scope.blocked_requirements(judged_requirements([self.REQ], [override]))]

    def test_one_allowed_filament_is_enough(self):
        override = _forced(idx="GFA00", alts=[{**GREY_ALT, "tray_info_idx": "GFA01"}])
        assert self._blocked(override, "GFA01") == []
        assert self._blocked(override, "GFA00") == []
        assert self._blocked(override, "GFA05") == ["GFA00", "GFA01"]

    def test_a_colour_naming_no_filament_leaves_it_to_the_matcher(self):
        assert judged_requirements([self.REQ], [_forced(idx="GFA00")]) == []


class TestTheRequest:
    @pytest.mark.parametrize(
        ("model", "extra"),
        [(PrintQueueItemCreate, {}), (PrintQueueItemUpdate, {}), (QueueVariantCreate, {"library_file_id": 1})],
    )
    def test_the_list_is_kept(self, model, extra):
        assert model(filament_overrides=[WHITE_OR_GREY], **extra).filament_overrides == [WHITE_OR_GREY]

    def test_a_colour_with_spaces_around_it_is_cleaned(self):
        sent = [_forced(alts=[{**GREY_ALT, "color": " #8E9089 "}])]
        (stored,) = PrintQueueItemUpdate(filament_overrides=sent).filament_overrides
        assert stored["alt_colors"][0]["color"] == "#8E9089"
        assert _missing([stored], GREY) == []

    def test_other_overrides_stay_as_sent(self):
        plain = {"slot_id": 1, "type": "PLA", "color": "red", "extra": 1}
        assert PrintQueueItemCreate(filament_overrides=[plain]).filament_overrides == [plain]
        assert PrintQueueItemCreate(filament_overrides=[]).filament_overrides == []
        assert PrintQueueItemUpdate().filament_overrides is None

    @pytest.mark.parametrize("change", [{"force_color_match": False}, {"alt_colors": []}, {"alt_colors": None}])
    def test_a_list_that_means_nothing_is_not_stored(self, change):
        (override,) = PrintQueueItemCreate(filament_overrides=[{**WHITE_OR_GREY, **change}]).filament_overrides
        assert "alt_colors" not in override

    @pytest.mark.parametrize(
        "alts",
        [
            "grey",
            ["#8E9089"],
            [{"color": "grey"}],
            [{}],
            [{**GREY_ALT, "color_name": 5}],
            [GREY_ALT] * (MAX_ALT_COLORS + 1),
        ],
    )
    def test_a_malformed_list_is_refused(self, alts):
        with pytest.raises(ValidationError):
            PrintQueueItemCreate(filament_overrides=[{**WHITE_OR_GREY, "alt_colors": alts}])


def test_a_waiting_notification_names_every_approved_colour():
    """Its text and fields are made from these, not from the waiting reason (#3641)."""
    lines = [f.line for f in _override_filaments([ONLY_GREY, WHITE_OR_GREY])]
    assert [line.split(" ", 1)[1] for line in lines] == ["PLA White or Grey (#FFFFFF)", "PLA Grey (#8E9089)"]

    short = [
        TodoFilament("PLA", "#FFFFFF", "White", alt_colors=(("#8E9089", "Grey"),)),
        TodoFilament("PLA", "#8E9089", "Grey"),
    ]
    assert [f.color_name for f in PrintScheduler()._short_notice_filaments(1, short)] == ["White or Grey", "Grey"]
